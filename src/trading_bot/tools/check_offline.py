"""Run only tests/ with HTTP and socket connections blocked; never load .env.

XDG_STATE_HOME is a temporary directory for the run, so that strategies under test never
write to the user's own management store, which they publish to by default.
"""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from trading_bot.config.paths import ROOT


def forbidden(*args, **kwargs):
    raise RuntimeError("Network and credential loading are forbidden in offline tests")


def audit(event, args):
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
