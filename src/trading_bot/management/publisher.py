"""Bounded, non-blocking publication of management events and status.

The trading thread only appends to memory: ``event`` and ``status`` take a short lock,
never wait for I/O and never raise for storage reasons. One daemon writer thread opens
the store and performs every SQLite write. Guarantees:

* Bounded memory: at most ``capacity`` queued events (later ones are dropped and
  counted; event ``seq`` numbers leave a visible gap) and one latest status.
* No retry growth: a failed write is discarded, never retried. After
  ``max_failures`` consecutive failures, or when the store cannot be opened (for
  example ``instance_in_use``), publishing is disabled for the rest of the run with
  one warning. Trading continues either way.
* Bounded shutdown: ``close`` waits at most ``close_timeout`` seconds for the writer;
  the writer is a daemon thread and never keeps the process alive.
* Heartbeat: the writer refreshes ``heartbeat_at`` every ``heartbeat_interval``
  seconds while the process runs, independently of the trading thread's waits.
"""

from collections import deque
import logging
import threading
from time import monotonic as _monotonic  # Bound at import: unaffected by test clocks.

from trading_bot.management import schema
from trading_bot.management.store import StoreUnavailable

_LOGGER = logging.getLogger(__name__)

DEFAULT_CAPACITY = 256
DEFAULT_HEARTBEAT_INTERVAL = 30.0
DEFAULT_CLOSE_TIMEOUT = 2.0
DEFAULT_MAX_FAILURES = 3


class ManagementPublisher:
    def __init__(self, store_factory, *, run_id, capacity=DEFAULT_CAPACITY,
                 heartbeat_interval=DEFAULT_HEARTBEAT_INTERVAL,
                 close_timeout=DEFAULT_CLOSE_TIMEOUT, max_failures=DEFAULT_MAX_FAILURES,
                 clock=schema.utc_now):
        self._store_factory = store_factory  # () -> unopened ManagementStore.
        self.run_id = run_id
        self.capacity = capacity
        self.heartbeat_interval = heartbeat_interval
        self.close_timeout = close_timeout
        self.max_failures = max_failures
        self._clock = clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._events = deque()
        self._status = None
        self._status_dirty = False
        self._seq = 0
        self._closing = False
        self._thread = None
        self.disabled = None  # Fixed reason code once publishing is disabled.
        self.dropped_events = 0
        self.write_failures = 0

    # --- trading thread: memory only --------------------------------------------

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._write_loop, name="trading-bot-management",
                                         daemon=True)
        self._thread.start()

    def event(self, event_type, fields) -> bool:
        """Queue one sanitized event; False when it was dropped or publishing is off."""
        record = {"type": event_type, "fields": schema.event_fields(event_type, fields),
                  "at": schema.iso(self._clock())}
        with self._lock:
            if self._closing or self.disabled:
                return False
            self._seq += 1  # Assigned before the capacity check: drops leave a gap.
            if len(self._events) >= self.capacity:
                self.dropped_events += 1
                return False
            self._events.append({**record, "seq": self._seq})
        self._wake.set()
        return True

    def status(self, snapshot):
        """Replace the pending status snapshot (only the latest one is ever written)."""
        with self._lock:
            if self._closing or self.disabled:
                return
            self._status = snapshot
            self._status_dirty = True
        self._wake.set()

    def close(self):
        """Flush what is queued, within ``close_timeout``; never longer."""
        with self._lock:
            self._closing = True
        self._wake.set()
        thread = self._thread
        if thread is None or thread is threading.current_thread():
            return
        thread.join(self.close_timeout)
        if thread.is_alive():
            _LOGGER.warning("Management publishing did not finish within %.1f seconds; the "
                            "latest status or events may be missing", self.close_timeout)

    # --- writer thread ------------------------------------------------------------

    def _disable(self, reason):
        with self._lock:
            self.disabled = reason
            self._events.clear()
            self._status = None
        _LOGGER.warning("Management publishing disabled reason=%s: trading continues; status "
                        "and events are no longer recorded", reason)

    def _take(self):
        with self._lock:
            events = list(self._events)
            self._events.clear()
            status = self._status if self._status_dirty else None
            self._status_dirty = False
            return events, status, self._closing, self.dropped_events

    def _write_loop(self):
        try:
            store = self._store_factory()
            store.open()
        except StoreUnavailable as error:
            self._disable(error.reason)
            return
        except Exception:
            self._disable("store_open_failed")
            return
        consecutive = 0
        last_write = None
        written_status = False
        try:
            while True:
                self._wake.wait(self.heartbeat_interval)
                self._wake.clear()
                events, status, closing, dropped = self._take()
                due = last_write is None or _monotonic() - last_write >= self.heartbeat_interval
                if events or status is not None or (due and written_status):
                    if status is not None:
                        status = {**status, "publisher": {"dropped_events": dropped,
                                                          "write_failures": self.write_failures}}
                    try:
                        store.write(run_id=self.run_id, events=events, status=status,
                                    heartbeat_at=schema.iso(self._clock()))
                    except Exception:
                        # Discarded, never retried: memory and retries stay bounded.
                        self.write_failures += 1
                        consecutive += 1
                        if consecutive >= self.max_failures:
                            self._disable("store_write_failed")
                            return
                    else:
                        consecutive = 0
                        last_write = _monotonic()
                        written_status = written_status or status is not None
                if closing:
                    return
        finally:
            try:
                store.close()
            except Exception:
                pass
