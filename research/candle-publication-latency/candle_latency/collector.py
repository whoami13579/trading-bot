"""Bounded, resumable, read-only collection of candle snapshots from Capital.com DEMO."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import threading
import time
from types import SimpleNamespace

from trading_bot.api.network_errors import TradingUnavailable
from trading_bot.config.paths import ROOT

from candle_latency import candles, guard as guards
from candle_latency.plan import horizon, plan

DATA = ROOT / ".cache" / "candle-latency"  # Git-ignored: raw broker data stays local.
CLOCK_CHECK_SECONDS = 600
CLOCK_STEP_SECONDS = 0.5
QUIET_PHASE = 30  # Context reads start at least this many seconds into a minute.
# Waits before a login. They lengthen with every recovery of the last five minutes, so a
# persistent failure stays far below the broker's 20 logins per 5 minutes.
RECOVERY_DELAYS = (3, 5, 10, 20, 40, 60)
FATAL = ("authentication_failed_http_401", "permission_denied_http_403", "session_identity_changed")


def utc_now() -> float:
    return datetime.now(timezone.utc).timestamp()


class AlreadyRunning(RuntimeError):
    pass


@contextmanager
def single_instance(directory=DATA):
    """One collector per checkout, enforced by the kernel: the lock dies with the process."""
    directory.mkdir(parents=True, exist_ok=True)
    handle = open(directory / "collector.lock", "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning("another_collector_holds_the_lock") from None
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        yield
        handle.seek(0)
        handle.truncate()
    finally:
        handle.close()


class RunStore:
    """Append-only ``observations.jsonl`` and an atomically replaced ``state.json``."""

    def __init__(self, run_id, directory=DATA):
        self.path = directory / run_id
        self.state_path = self.path / "state.json"
        self._lock = threading.Lock()
        self._stream = None
        self.counts = {}

    @property
    def exists(self):
        return self.state_path.is_file()

    def load(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def save(self, state) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=1), encoding="utf-8")
        os.replace(temporary, self.state_path)

    def write(self, record) -> None:
        line = json.dumps(record, separators=(",", ":")) + "\n"
        with self._lock:
            if self._stream is None:
                self.path.mkdir(parents=True, exist_ok=True)
                self._stream = open(self.path / "observations.jsonl", "a", encoding="utf-8")
            self._stream.write(line)
            self._stream.flush()
            kind = record["k"] if not record.get("err") else record["k"] + "_error"
            self.counts[kind] = self.counts.get(kind, 0) + 1

    def close(self):
        with self._lock:
            if self._stream is not None:
                self._stream.close()
                self._stream = None


class RateGate:
    """Even spacing below the broker limit, on top of the client's own throttle."""

    def __init__(self, per_second, wait):
        self.interval = 1 / per_second
        self._wait = wait
        self._next = 0.0
        self._lock = threading.Lock()

    def pass_(self):
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self.interval
        return not self._wait(max(0.0, slot - now))  # False when stopping.


class Session:
    """One authenticated client shared by the workers, replaced at most once per failure.

    The client latches closed on any failure (existing behavior). Recovery reuses
    ``recovered_client()``: same host, one login, the original account, read-only.
    """

    def __init__(self, connect, log, wait):
        self._connect, self._log, self._wait = connect, log, wait
        self._lock = threading.Lock()
        self.client = None
        self.generation = 0
        self._logins = deque()

    def start(self):
        self.client = self._connect()
        self.client.forbid_mutations()
        self.client.configure_read_retries(None)  # A failed observation is data, not retried.

    def current(self):
        with self._lock:
            return self.client, self.generation

    def recover(self, generation, reason) -> bool:
        """Replace the client that failed. False when the run must stop."""
        with self._lock:
            if generation != self.generation:
                return True  # Another worker has already recovered this failure.
            attempt = 0
            while True:  # Bounded by the run's end and by a stop request (``_wait``).
                while self._logins and time.monotonic() - self._logins[0] > 300:
                    self._logins.popleft()
                if self._wait(RECOVERY_DELAYS[min(len(self._logins), len(RECOVERY_DELAYS) - 1)]):
                    return False
                self._logins.append(time.monotonic())
                attempt += 1
                try:
                    self.client = self.client.recovered_client()
                except TradingUnavailable as error:
                    self._log({"k": "event", "type": "recovery_failed", "at": utc_now(),
                               "attempt": attempt, "reason": error.reason})
                    if error.reason in FATAL:
                        return False
                    continue
                self.generation += 1
                self._log({"k": "event", "type": "recovered", "at": utc_now(), "cause": reason,
                           "attempts": attempt})
                return True


class Collector:
    def __init__(self, config, store, guard, connect, *, end, segment=1):
        self.config, self.store, self.guard = config, store, guard
        self.end, self.segment = end, segment
        self.stop = threading.Event()
        self.reason = "completed"
        self.fatal = None
        self.session = Session(connect, store.write, self.stop.wait)
        self.gate = RateGate(config.max_rate, self.stop.wait)
        self._points_lock = threading.Lock()
        self._last_boundary = None

    def request_stop(self, reason):
        if not self.stop.is_set():
            self.reason = reason
            self.stop.set()

    # --- requests ----------------------------------------------------------

    def _read(self, call):
        """(value, error, exchange); a failed read starts recovery and is never replayed."""
        client, generation = self.session.current()
        self.guard.clear()
        try:
            value = call(client)
            return value, None, self.guard.exchange()
        except TradingUnavailable as error:
            exchange = self.guard.exchange()
            if not self.session.recover(generation, error.reason):
                self.request_stop(f"unrecoverable_{error.reason}")
            return None, error.reason if exchange else "session_unavailable", exchange

    @staticmethod
    def _times(exchange):
        if exchange is None:
            return {"sent": None, "done": None, "rtt": None, "status": None}
        return {"sent": round(exchange["sent_utc"].timestamp(), 3),
                "done": round(exchange["done_utc"].timestamp(), 3),
                "rtt": round(exchange["done_mono"] - exchange["sent_mono"], 3),
                "status": exchange["status"]}

    def _observe(self, point):
        record = {"k": "obs", "seg": self.segment, "epic": point.epic, "tf": point.timeframe,
                  "b": point.boundary, "off": point.offset}
        late = utc_now() - point.due
        if late > point.tolerance:
            self.store.write({**record, "k": "miss", "late": round(late, 3)})
            return
        if point.epic == "*quotes":
            value, error, exchange = self._read(
                lambda client: client.getMarketsDetails(self.config.quotes))
            record["k"] = "quote"
        else:
            value, error, exchange = self._read(lambda client: client.getHistoricalPrices(
                point.epic, point.timeframe, self.config.count(point.epic, point.timeframe)))
        record.update(self._times(exchange))
        try:
            if error is None and point.epic == "*quotes":
                record["q"] = [
                    [m["instrument"]["epic"], m["snapshot"]["marketStatus"], m["snapshot"].get("bid"),
                     m["snapshot"].get("offer"), m["snapshot"].get("updateTime")]
                    for m in value["marketDetails"]]
            elif error is None:
                record["rows"] = candles.parse(value[0])
        except candles.MalformedCandles as malformed:
            error = str(malformed)
        except (KeyError, TypeError):
            error = "malformed_quotes"
        if error is not None:
            record["err"] = error
        self.store.write(record)

    def context(self, label):
        """Full histories: replay context and a much later reading of every candle."""
        for epic, timeframe in self.config.series:
            # Never right after a boundary, when the broker can answer with mixed views.
            if not self._wait_until(utc_now() + max(0.0, QUIET_PHASE - utc_now() % 60)):
                return
            if not self.gate.pass_():
                return
            value, error, exchange = self._read(
                lambda client: client.getHistoricalPrices(epic, timeframe, 1000))
            record = {"k": "context", "seg": self.segment, "label": label, "epic": epic,
                      "tf": timeframe, **self._times(exchange)}
            try:
                if error is None:
                    record["rows"] = candles.parse(value[0])
            except candles.MalformedCandles as malformed:
                error = str(malformed)
            if error is not None:
                record["err"] = error
            self.store.write(record)

    def clock(self):
        """Bounds of (local clock - server clock): the server stamps within the exchange."""
        value, error, exchange = self._read(lambda client: client.getServerTime())
        server = value["serverTime"] / 1000 if error is None and value else None
        self.store.write({"k": "clock", "seg": self.segment, "server": server,
                          **self._times(exchange), **({"err": error} if error else {})})

    # --- scheduling --------------------------------------------------------

    def _wait_until(self, due) -> bool:
        """Wait on the monotonic clock, re-deriving the target from UTC after each sleep."""
        while not self.stop.is_set():
            remaining = due - utc_now()
            if remaining <= 0:
                return True
            self.stop.wait(min(remaining, 5.0))  # Event.wait is monotonic.
        return False

    def _worker(self, points):
        try:
            while not self.stop.is_set():
                with self._points_lock:
                    point = next(points, None)
                    if point is None:
                        return
                    self._last_boundary = point.boundary
                if self._wait_until(point.due) and self.gate.pass_():
                    self._observe(point)
        except BaseException as error:  # noqa: BLE001 - a blocked request must stop every worker.
            self.fatal = self.fatal or error
            self.request_stop(type(error).__name__)

    def _housekeeping(self):
        """Clock checks, checkpoints and context reads outside the busy part of a minute."""
        anchor = (utc_now(), time.monotonic())
        next_clock = 0.0
        next_context = time.monotonic() + self.config.context_hours * 3600
        while not self.stop.wait(1.0):
            wall, mono = utc_now(), time.monotonic()
            drift = (wall - anchor[0]) - (mono - anchor[1])
            if abs(drift) > CLOCK_STEP_SECONDS:
                self.store.write({"k": "event", "type": "clock_step", "at": wall,
                                  "seconds": round(drift, 3)})
                anchor = (wall, mono)
            if wall > self.end + 120:
                self.request_stop("past_planned_end")  # E.g. an outage that outlives the run.
                return
            if not 40 <= wall % 60 < 45:
                continue
            if mono >= next_clock:
                next_clock = mono + CLOCK_CHECK_SECONDS
                self.clock()
            self.checkpoint("running")
            # The quietest minutes: after the +120 s reads, before the next five-minute boundary.
            if mono >= next_context and wall % 300 // 60 == 3 and wall % 3600 // 60 not in (58, 59):
                next_context = mono + self.config.context_hours * 3600
                self.context("periodic")

    def checkpoint(self, status):
        state = self.store.load() if self.store.exists else {}
        state.update(status=status, updated=candles.iso(utc_now()), segment=self.segment,
                     last_boundary=candles.iso(self._last_boundary) if self._last_boundary else None,
                     segment_requests=self.guard.sent, segment_endpoints=dict(self.guard.by_endpoint),
                     segment_records=dict(self.store.counts))
        self.store.save(state)

    def run(self):
        self.session.start()
        self.store.write({"k": "event", "type": "segment_start", "seg": self.segment,
                          "at": utc_now(), "pid": os.getpid()})
        self.clock()
        self.context("start")
        points = plan(self.config, utc_now(), self.end)
        keeper = threading.Thread(target=self._guarded_housekeeping, daemon=True)
        keeper.start()
        with ThreadPoolExecutor(self.config.workers) as pool:
            workers = [pool.submit(self._worker, points) for _ in range(self.config.workers)]
            for worker in workers:
                worker.result()
        completed = not self.stop.is_set()
        if completed:
            self.context("end")
            self.clock()
        self.stop.set()
        keeper.join(timeout=60)
        self.store.write({"k": "event", "type": "segment_end", "seg": self.segment, "at": utc_now(),
                          "reason": self.reason, "requests": self.guard.sent,
                          "endpoints": dict(self.guard.by_endpoint)})
        self.checkpoint("completed" if completed else f"stopped_{self.reason}")
        if self.fatal is not None:
            raise self.fatal
        return completed

    def _guarded_housekeeping(self):
        try:
            self._housekeeping()
        except BaseException as error:  # noqa: BLE001
            self.fatal = self.fatal or error
            self.request_stop(type(error).__name__)


def connect_demo():
    from trading_bot.config.trading_config import create_trading_api

    return create_trading_api(SimpleNamespace(real=False, account=None), order_execution=False)


def collect(config, run_id, *, hours=None, directory=DATA, connect=connect_demo):
    """Start a run (``hours``) or resume it until its original end (``hours`` None)."""
    store = RunStore(run_id, directory)
    with single_instance(directory):
        now = utc_now()
        if hours is not None:
            if store.exists:
                raise FileExistsError("run_exists_use_resume")
            state = {"run": run_id, "config": config.name, "config_digest": config.digest,
                     "started": candles.iso(now), "end_epoch": int(now + hours * 3600), "segment": 0}
        else:
            state = store.load()
            if state["config_digest"] != config.digest:
                raise ValueError("config_changed_since_the_run_started")
            if now + horizon(config) >= state["end_epoch"]:
                raise ValueError("run_already_past_its_end")
        state.update(segment=state["segment"] + 1, pid=os.getpid(), status="starting",
                     end=candles.iso(state["end_epoch"]))
        store.save(state)
        remaining = state["end_epoch"] - now
        # Hard ceiling: never more than the configured rate allows over the whole run.
        with guards.ReadOnlyDemoGuard(int(remaining * config.max_rate) + 500) as guard:
            collector = Collector(config, store, guard, connect, end=state["end_epoch"],
                                  segment=state["segment"])
            previous = {}
            for number in (signal.SIGINT, signal.SIGTERM):
                previous[number] = signal.signal(
                    number, lambda received, _: collector.request_stop(
                        signal.Signals(received).name))
            try:
                return collector.run()
            finally:
                for number, handler in previous.items():
                    signal.signal(number, handler)
                store.close()
