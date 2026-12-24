"""Private per-instance SQLite storage of management status and event history.

Layout under the runtime directory (default ``$XDG_STATE_HOME/trading-bot/management``,
else ``~/.local/state/trading-bot/management``; outside any checkout)::

    <runtime>/<environment>/<instance_id>.sqlite3   status row + bounded events
    <runtime>/<environment>/<instance_id>.lock      held by the writing process
    <runtime>/demo/<instance_id>.sock, .paused      process control (``control_socket``)

Isolation: one database per environment and instance ID. A writer holds an exclusive
``flock`` on the instance lock for its whole run, so a second process with the same
instance ID and environment cannot write (its publishing is disabled; trading is not
affected). Every database records its schema version, instance ID and environment,
and neither the writer nor a reader uses a database whose record differs from its
path. Every event and the status row carry the writing run's ID.

Privacy: directories are created ``0700`` and an existing runtime directory with
group or other permissions is refused; databases, SQLite sidecars and lock files are
``0600`` regular files owned by the user (symbolic links are refused). Only
sanitized schema values (``schema``) are stored.

Readers open the database read-only (``mode=ro``) with a bounded busy timeout and
never create files. The writer uses WAL so that reads do not block it, and returns
the database to a self-contained rollback journal when it closes.
"""

from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3
import stat
from time import sleep as _sleep  # Bound at import: unaffected by test clocks.
from urllib.parse import quote

from trading_bot.management import schema

try:
    import fcntl
except ImportError:  # Not available on native Windows.
    fcntl = None

DEFAULT_MAX_EVENTS = 2000  # Events kept per instance and environment.
DEFAULT_MAX_EVENT_AGE_DAYS = 30  # Older events are removed on the next write.
SQLITE_TIMEOUT = 1.0  # Seconds a write or read waits for a database lock.
DATABASE_SUFFIX = ".sqlite3"
LOCK_SUFFIX = ".lock"
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
INIT_SUFFIX = ".init"  # Temporary name of a database being created; never read.
# Evaluated without assuming POSIX: importing this module (and so the execution engine)
# must work where these facilities are missing, such as native Windows.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", None)
_FLAGS = (_NOFOLLOW or 0) | getattr(os, "O_CLOEXEC", 0)


def platform_supported() -> bool:
    """Whether the writer's protections exist: ``flock``, ``O_NOFOLLOW``, owner checks.

    Supported: Linux (including WSL) and other POSIX systems with these facilities.
    Elsewhere, such as native Windows, the writer refuses to open
    (``management_platform_unsupported``) instead of weakening them; trading is not
    affected.
    """
    return (fcntl is not None and _NOFOLLOW is not None
            and all(hasattr(os, name) for name in ("getuid", "fchmod")))


class StoreUnavailable(Exception):
    """The store cannot be used. ``reason`` is a fixed code without paths or values."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def default_runtime_dir() -> Path:
    state = os.environ.get("XDG_STATE_HOME")
    base = Path(state) if state and os.path.isabs(state) else Path.home() / ".local" / "state"
    return base / "trading-bot" / "management"


def _check_identity(environment, instance_id):
    if environment not in schema.ENVIRONMENTS:
        raise StoreUnavailable("invalid_environment")
    if not schema.valid_instance_id(instance_id):
        raise StoreUnavailable("invalid_instance_id")


def runtime_path(runtime_dir, environment, instance_id, suffix) -> Path:
    """A runtime file of one instance; only validated names reach the file system."""
    _check_identity(environment, instance_id)
    return Path(runtime_dir) / environment / f"{instance_id}{suffix}"


def database_path(runtime_dir, environment, instance_id) -> Path:
    return runtime_path(runtime_dir, environment, instance_id, DATABASE_SUFFIX)


def lock_path(runtime_dir, environment, instance_id) -> Path:
    return runtime_path(runtime_dir, environment, instance_id, LOCK_SUFFIX)


def _private_directory(path: Path):
    """Create an owner-only directory, or verify an existing one; never loosen or adopt."""
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(path)
    except OSError:
        raise StoreUnavailable("runtime_directory_unavailable") from None
    if not stat.S_ISDIR(info.st_mode):
        raise StoreUnavailable("runtime_directory_not_a_directory")
    if info.st_uid != os.getuid():
        raise StoreUnavailable("runtime_directory_owned_by_another_user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise StoreUnavailable("runtime_directory_not_private")


def _private_file(path: Path) -> int:
    """Open or create an owner-only regular file (never through a link); return its fd."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | _FLAGS, 0o600)
    except OSError:
        raise StoreUnavailable("runtime_file_unavailable") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(fd)
        raise StoreUnavailable("runtime_file_not_private")
    if stat.S_IMODE(info.st_mode) != 0o600:
        os.fchmod(fd, 0o600)
    return fd


def _private_sidecars(database: Path):
    for suffix in SIDECAR_SUFFIXES:
        sidecar = database.with_name(database.name + suffix)
        try:
            info = os.lstat(sidecar)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise StoreUnavailable("runtime_file_not_private")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.chmod(sidecar, 0o600)


class InstanceLock:
    """Exclusive per-instance writer lock, held for the life of the writing run."""

    ATTEMPTS = 3  # A reader's momentary shared probe must not look like a second writer.

    def __init__(self, path: Path):
        self.path = Path(path)
        self.fd = None

    def acquire(self):
        if not platform_supported():
            raise StoreUnavailable("management_platform_unsupported")
        fd = _private_file(self.path)
        for attempt in range(self.ATTEMPTS):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fd = fd
                return
            except BlockingIOError:
                if attempt + 1 < self.ATTEMPTS:
                    _sleep(0.05)
        os.close(fd)
        raise StoreUnavailable("instance_in_use")

    def release(self):
        if self.fd is not None:
            os.close(self.fd)  # Closing the descriptor releases the flock.
            self.fd = None


def process_state(path: Path) -> str:
    """``running`` while a writer holds the lock, ``not_running``, or ``unknown``."""
    if not platform_supported():
        return "unknown"
    try:
        fd = os.open(path, os.O_RDONLY | _FLAGS)
    except FileNotFoundError:
        return "not_running"
    except OSError:
        return "unknown"
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return "running"
    except OSError:
        return "unknown"
    finally:
        os.close(fd)  # Also releases a shared lock acquired just above.
    return "not_running"


_TABLES = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS status (id INTEGER PRIMARY KEY CHECK (id = 1), "
    "run_id TEXT NOT NULL, updated_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL, "
    "body TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "run_id TEXT NOT NULL, seq INTEGER NOT NULL, at TEXT NOT NULL, type TEXT NOT NULL, "
    "body TEXT NOT NULL)",
)


def _decode(text):
    """Stored JSON, or ``store_record_invalid`` without the content or decoder message."""
    try:
        return json.loads(text)
    except (ValueError, TypeError, RecursionError):
        raise StoreUnavailable("store_record_invalid") from None


def _identity(environment, instance_id):
    return {"schema_version": str(schema.SCHEMA_VERSION), "instance_id": instance_id,
            "environment": environment}


def _check_meta(connection, environment, instance_id):
    recorded = dict(connection.execute("SELECT key, value FROM meta").fetchall())
    if recorded != _identity(environment, instance_id):
        raise StoreUnavailable("store_identity_mismatch")


class ManagementStore:
    """The writing side; used only by the publisher's writer thread."""

    def __init__(self, runtime_dir, environment, instance_id, *, max_events=DEFAULT_MAX_EVENTS,
                 max_event_age_days=DEFAULT_MAX_EVENT_AGE_DAYS, timeout=SQLITE_TIMEOUT):
        _check_identity(environment, instance_id)
        if type(max_events) is not int or max_events < 1:
            raise StoreUnavailable("invalid_event_limit")
        self.runtime_dir = Path(runtime_dir)
        self.environment = environment
        self.instance_id = instance_id
        self.max_events = max_events
        self.max_event_age_days = max_event_age_days
        self.timeout = timeout
        self.path = database_path(runtime_dir, environment, instance_id)
        self._lock = InstanceLock(lock_path(runtime_dir, environment, instance_id))
        self._connection = None

    def open(self):
        if not platform_supported():
            raise StoreUnavailable("management_platform_unsupported")
        _private_directory(self.runtime_dir)
        _private_directory(self.path.parent)
        self._lock.acquire()
        try:
            self._create_atomically()
            os.close(_private_file(self.path))
            connection = sqlite3.connect(self.path, timeout=self.timeout, isolation_level=None,
                                         check_same_thread=False)
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=NORMAL")
                connection.execute("BEGIN IMMEDIATE")
                for statement in _TABLES:
                    connection.execute(statement)
                if connection.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 0:
                    connection.executemany("INSERT INTO meta (key, value) VALUES (?, ?)",
                                           _identity(self.environment, self.instance_id).items())
                _check_meta(connection, self.environment, self.instance_id)
                connection.execute("COMMIT")
                _private_sidecars(self.path)
            except BaseException:
                connection.close()
                raise
        except sqlite3.Error:
            self._lock.release()
            raise StoreUnavailable("store_open_failed") from None
        except BaseException:
            self._lock.release()
            raise
        self._connection = connection
        return self

    def _create_atomically(self):
        """Create a missing database complete, under the instance lock.

        The schema and identity are committed in a private temporary file that readers
        never list (``<instance>.sqlite3.init``), which then replaces the final path in
        one rename. A reader therefore finds either no database or an initialized one,
        never a file without its tables. Leftovers of an interrupted creation are
        removed first; only the lock holder creates or removes them.
        """
        try:
            os.lstat(self.path)
            return  # Existing (or not a regular file: refused by _private_file next).
        except FileNotFoundError:
            pass
        except OSError:
            raise StoreUnavailable("runtime_file_unavailable") from None
        temporary = self.path.with_name(self.path.name + INIT_SUFFIX)
        for leftover in (temporary, temporary.with_name(temporary.name + "-journal")):
            try:
                os.unlink(leftover)
            except FileNotFoundError:
                pass
            except OSError:
                raise StoreUnavailable("runtime_file_unavailable") from None
        os.close(_private_file(temporary))
        connection = sqlite3.connect(temporary, timeout=self.timeout, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            for statement in _TABLES:
                connection.execute(statement)
            connection.executemany("INSERT INTO meta (key, value) VALUES (?, ?)",
                                   _identity(self.environment, self.instance_id).items())
            connection.execute("COMMIT")
        finally:
            connection.close()  # Rollback journal: no sidecar remains after the commit.
        os.replace(temporary, self.path)

    def write(self, *, run_id, events=(), status=None, heartbeat_at=None):
        """One transaction: append events, replace the status or refresh the heartbeat,
        then apply retention."""
        connection = self._connection
        if connection is None:
            raise StoreUnavailable("store_closed")
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.executemany(
                "INSERT INTO events (run_id, seq, at, type, body) VALUES (?, ?, ?, ?, ?)",
                [(run_id, event["seq"], event["at"], event["type"],
                  json.dumps(event["fields"], sort_keys=True)) for event in events])
            if status is not None:
                heartbeat_at = heartbeat_at or status["updated_at"]
                connection.execute(
                    "INSERT INTO status (id, run_id, updated_at, heartbeat_at, body) "
                    "VALUES (1, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET run_id = excluded.run_id, "
                    "updated_at = excluded.updated_at, heartbeat_at = excluded.heartbeat_at, "
                    "body = excluded.body",
                    (run_id, status["updated_at"], heartbeat_at, json.dumps(status, sort_keys=True)))
            elif heartbeat_at is not None:
                connection.execute("UPDATE status SET heartbeat_at = ? WHERE run_id = ?",
                                   (heartbeat_at, run_id))
            # Every write, also status- or heartbeat-only ones (at least once per
            # heartbeat interval while a writer runs): old events age out without new ones.
            self._retain(connection)
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        _private_sidecars(self.path)

    def _retain(self, connection):
        cutoff = schema.iso(schema.utc_now() - timedelta(days=self.max_event_age_days))
        connection.execute("DELETE FROM events WHERE at < ?", (cutoff,))
        connection.execute(
            "DELETE FROM events WHERE id < (SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET ?)",
            (self.max_events - 1,))

    def close(self):
        connection, self._connection = self._connection, None
        try:
            if connection is not None:
                try:
                    connection.execute("PRAGMA journal_mode=DELETE")
                finally:
                    connection.close()
        finally:
            self._lock.release()


class ManagementReader:
    """Read-only access for separate local processes. No credentials, no broker.

    Stored records are validated against the schema when read. A malformed one raises
    ``store_record_invalid``: it is neither returned, repaired nor skipped.
    """

    def __init__(self, runtime_dir=None, *, timeout=SQLITE_TIMEOUT):
        self.runtime_dir = Path(runtime_dir) if runtime_dir is not None else default_runtime_dir()
        self.timeout = timeout

    def instances(self) -> list:
        """Recorded instances: environment, instance ID and writer process state."""
        found = []
        for environment in schema.ENVIRONMENTS:
            directory = self.runtime_dir / environment
            try:
                names = sorted(os.listdir(directory))
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:  # Unreadable is not the same as empty.
                raise StoreUnavailable("store_read_failed") from None
            for name in names:
                if not name.endswith(DATABASE_SUFFIX):
                    continue
                instance_id = name[:-len(DATABASE_SUFFIX)]
                if schema.valid_instance_id(instance_id):
                    found.append({"environment": environment, "instance_id": instance_id,
                                  "process": self.process(environment, instance_id)})
        return found

    def process(self, environment, instance_id) -> str:
        return process_state(lock_path(self.runtime_dir, environment, instance_id))

    def _connect(self, environment, instance_id):
        path = database_path(self.runtime_dir, environment, instance_id)
        try:
            if not path.is_file():
                return None
            connection = sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro", uri=True,
                                         timeout=self.timeout)
        except (OSError, sqlite3.Error):
            raise StoreUnavailable("store_read_failed") from None
        try:
            _check_meta(connection, environment, instance_id)
        except sqlite3.Error:
            connection.close()
            raise StoreUnavailable("store_read_failed") from None
        except BaseException:
            connection.close()
            raise
        return connection

    def status(self, environment, instance_id) -> dict | None:
        """The latest status snapshot with its heartbeat, or None when none is recorded."""
        connection = self._connect(environment, instance_id)
        if connection is None:
            return None
        with closing(connection):
            try:
                row = connection.execute(
                    "SELECT run_id, heartbeat_at, body FROM status WHERE id = 1").fetchone()
            except sqlite3.Error:
                raise StoreUnavailable("store_read_failed") from None
        if row is None:
            return None
        body = _decode(row[2])
        if isinstance(body, dict):
            body["heartbeat_at"] = row[1]
        if not schema.valid_status(body):
            raise StoreUnavailable("store_record_invalid")
        instance = body["instance"]
        if (instance.get("id") != instance_id or instance.get("environment") != environment
                or instance.get("run_id") != row[0]):
            raise StoreUnavailable("store_identity_mismatch")
        return body

    def events(self, environment, instance_id, *, limit=50, after_id=None) -> list:
        """Up to ``limit`` events, oldest first: the most recent ones, or those after
        ``after_id`` (an event ``id`` from an earlier read). A malformed event among them
        fails the whole read; a smaller ``limit`` may still read the others. Only
        allowlisted fields are returned, and none for an unrecognized event type."""
        if type(limit) is not int or not 1 <= limit <= DEFAULT_MAX_EVENTS:
            raise StoreUnavailable("invalid_event_limit")
        if after_id is not None and (type(after_id) is not int or after_id < 0):
            raise StoreUnavailable("invalid_event_cursor")
        connection = self._connect(environment, instance_id)
        if connection is None:
            return []
        with closing(connection):
            try:
                if after_id is None:
                    rows = connection.execute(
                        "SELECT id, run_id, seq, at, type, body FROM events "
                        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()[::-1]
                else:
                    rows = connection.execute(
                        "SELECT id, run_id, seq, at, type, body FROM events WHERE id > ? "
                        "ORDER BY id LIMIT ?", (after_id, limit)).fetchall()
            except sqlite3.Error:
                raise StoreUnavailable("store_read_failed") from None
        events = [{"id": row[0], "run_id": row[1], "seq": row[2], "at": row[3], "type": row[4],
                   "fields": _decode(row[5])} for row in rows]
        if not all(map(schema.valid_event, events)):
            raise StoreUnavailable("store_record_invalid")
        return [{**event, "fields": schema.known_fields(event["type"], event["fields"])}
                for event in events]
