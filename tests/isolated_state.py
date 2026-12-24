"""Import before running strategies in tests: a temporary default management store.

Strategies publish to $XDG_STATE_HOME/trading-bot/management by default (issue #43).
tb-check-offline already redirects it for the whole suite; this also protects the user's
own store when one test module runs directly. Child processes inherit the variable.
"""

import atexit
import os
import tempfile

_STATE = tempfile.TemporaryDirectory(prefix="trading-bot-tests-")
atexit.register(_STATE.cleanup)
os.environ["XDG_STATE_HOME"] = _STATE.name
