"""Run only tests/ with HTTP and network connections blocked; never load .env.

The only sockets that may connect are the bot's own control sockets (Unix domain,
``<temporary directory>/.../demo/<instance>.sock``): local files that tests create.

XDG_STATE_HOME is a temporary directory for the run, so that strategies under test never
write to the user's own management store, which they publish to by default.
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


def local_control_socket(args) -> bool:
    connection, address = args
    if getattr(connection, "family", None) != getattr(socket, "AF_UNIX", object()) \
            or not isinstance(address, str):
        return False
    path = Path(address).resolve()
    return (path.suffix == ".sock" and path.parent.name == "demo"
            and path.is_relative_to(Path(tempfile.gettempdir()).resolve()))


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
         patch.dict(os.environ, {"XDG_STATE_HOME": state}), \
         patch.object(requests.sessions.Session, "send", forbidden), \
         patch.object(dotenv, "load_dotenv", forbidden), \
         patch.object(dotenv, "dotenv_values", forbidden):
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern="test_*.py")
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
