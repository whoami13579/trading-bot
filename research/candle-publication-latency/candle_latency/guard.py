"""Transport guard: Capital.com DEMO, login and allowlisted reads only. Fails closed.

Every HTTP exchange of the process passes through ``requests.Session.send``. While the
guard is installed, a request that is not on the allowlist is refused before any
transport, and the guard latches: nothing more is sent in this process. This is
independent of the client's own ``forbid_mutations()``, which is also enabled.
"""

from datetime import datetime, timezone
import re
import threading
import time
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

from trading_bot.config.trading_config import DEMO_URL

DEMO_HOST = urlsplit(DEMO_URL).hostname
EPIC = r"[A-Za-z0-9_.\-]{1,40}"
READS = tuple(re.compile(pattern) for pattern in (
    r"/api/v1/time", r"/api/v1/ping", r"/api/v1/session", r"/api/v1/accounts",
    r"/api/v1/markets", rf"/api/v1/markets/{EPIC}", rf"/api/v1/prices/{EPIC}",
))
LOGIN = ("POST", "/api/v1/session")


class BlockedRequest(BaseException):
    """A forbidden request was attempted. Never caught by ``except Exception``."""


def check(method, url):
    """The path of an allowed request; raises BlockedRequest for anything else."""
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.hostname != DEMO_HOST or parts.port not in (None, 443)
            or parts.username or parts.password or parts.fragment):
        raise BlockedRequest("non_demo_endpoint_blocked")
    if method == "GET" and any(pattern.fullmatch(parts.path) for pattern in READS):
        return parts.path
    if (method, parts.path) == LOGIN and not parts.query:
        return parts.path
    raise BlockedRequest("unlisted_operation_blocked")


class ReadOnlyDemoGuard:
    """Context manager around the whole collection process.

    ``max_requests`` bounds the process. ``exchange()`` returns the transport times of
    the calling thread's latest request: wall-clock (UTC) and monotonic, measured
    around the send itself, so local rate limiting is not counted as latency.
    """

    def __init__(self, max_requests):
        self.max_requests = max_requests
        self.sent = 0
        self.logins = 0
        self.by_endpoint = {}
        self.tripped = None
        self._lock = threading.Lock()
        self._local = threading.local()
        self._original = requests.sessions.Session.send
        self._patch = None

    def _admit(self, request):
        with self._lock:
            if self.tripped is not None:
                raise BlockedRequest(self.tripped)
            try:
                path = check(request.method, request.url)
                if self.sent >= self.max_requests:
                    raise BlockedRequest("request_budget_exceeded")
            except BlockedRequest as blocked:
                self.tripped = str(blocked)
                raise
            self.sent += 1
            self.logins += request.method == "POST"
            label = f"{request.method} /" + path.split("/")[3]
            self.by_endpoint[label] = self.by_endpoint.get(label, 0) + 1

    def send(self, session, request, **kwargs):
        self._admit(request)
        kwargs.update(verify=True, allow_redirects=False)
        exchange = {"sent_utc": datetime.now(timezone.utc), "sent_mono": time.monotonic(),
                    "status": None}
        self._local.exchange = exchange
        try:
            response = self._original(session, request, **kwargs)
            exchange["status"] = response.status_code
            return response
        finally:
            exchange["done_mono"] = time.monotonic()
            exchange["done_utc"] = datetime.now(timezone.utc)

    def exchange(self):
        return getattr(self._local, "exchange", None)

    def clear(self):
        self._local.exchange = None

    def __enter__(self):
        guard = self

        def send(session, request, **kwargs):
            return guard.send(session, request, **kwargs)

        self._patch = patch.object(requests.sessions.Session, "send", send)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
