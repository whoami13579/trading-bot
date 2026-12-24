"""Run only tests/ with HTTP and network connections blocked; never load .env.

The run gets one new private directory. It is the default temporary directory of the tests,
and XDG_STATE_HOME, so that strategies under test never write to the user's own management
store, which they publish to by default.

The only sockets that may connect are control sockets inside that directory (Unix domain,
``.../demo/<instance>.sock``). A running bot or another test run is never reachable, also
not one with a management directory elsewhere under the system's temporary directory.
"""

import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

from trading_bot.config.paths import ROOT


def forbidden(*args, **kwargs):
    raise RuntimeError("Network and credential loading are forbidden in offline tests")


_run_directory = None  # The private directory of the current run; without one, no socket.


def local_control_socket(args) -> bool:
    connection, address = args
    if _run_directory is None:
        return False
    if getattr(connection, "family", None) != getattr(socket, "AF_UNIX", object()) \
            or not isinstance(address, str):
        return False
    path = Path(address).resolve()
    return (path.suffix == ".sock" and path.parent.name == "demo"
            and path.is_relative_to(_run_directory))


def audit(event, args):
    if event == "socket.connect" and local_control_socket(args):
        return
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname"}:
        forbidden()
    if event == "open" and isinstance(args[0], (str, bytes)):
        path = Path(args[0].decode() if isinstance(args[0], bytes) else args[0]).resolve()
        if path.parent == ROOT and (path.name == ".env" or path.name.startswith(".env.")) and not path.name.endswith(".example"):
            forbidden()


def main(argv=None):
    import argparse
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    sys.path.insert(0, str(ROOT))
    sys.addaudithook(audit)
    import dotenv
    import requests

    with tempfile.TemporaryDirectory(prefix="trading-bot-offline-") as state, \
         patch.dict(globals(), {"_run_directory": Path(state).resolve()}), \
         patch.object(tempfile, "tempdir", state), \
         patch.dict(os.environ, {"XDG_STATE_HOME": state}), \
         patch.object(requests.sessions.Session, "send", forbidden), \
         patch.object(dotenv, "load_dotenv", forbidden), \
         patch.object(dotenv, "dotenv_values", forbidden):
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern="test_*.py")
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
