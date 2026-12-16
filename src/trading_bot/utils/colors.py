"""ANSI colors for terminal output.

Colors are applied only while writing to a terminal. Signals, execution state, log
records and exceptions always hold plain text.
"""

import os
import re


class colors:
    HEADER = '\033[95m'
    OKBLUE = '\033[94m'
    OKCYAN = '\033[96m'
    OKGREEN = '\033[92m'
    WARNING = '\033[93m'
    FAIL = '\033[91m'
    ENDC = '\033[0m'
    BOLD = '\033[1m'
    UNDERLINE = '\033[4m'
    BLACK = '\033[30m'
    RED = '\033[31m'
    GREEN = '\033[32m'
    YELLOW = '\033[33m' # orange on some systems
    BLUE = '\033[34m'
    MAGENTA = '\033[35m'
    CYAN = '\033[36m'
    LIGHT_GRAY = '\033[37m'
    DARK_GRAY = '\033[90m'
    BRIGHT_RED = '\033[91m'
    BRIGHT_GREEN = '\033[92m'
    BRIGHT_YELLOW = '\033[93m'
    BRIGHT_BLUE = '\033[94m'
    BRIGHT_MAGENTA = '\033[95m'
    BRIGHT_CYAN = '\033[96m'
    WHITE = '\033[97m'


_SIGNAL_COLORS = {
    "BUY": colors.BLUE, "LONG": colors.BLUE,
    "SELL": colors.RED, "SHORT": colors.RED,
    "HOLD": colors.DARK_GRAY, "NEUTRAL": colors.DARK_GRAY, "FLAT": colors.DARK_GRAY,
}
# The exact spellings signals use: the multiple-hma vote returns "Neutral".
_SIGNAL_WORD = re.compile(r"\b(?:BUY|LONG|SELL|SHORT|HOLD|NEUTRAL|Neutral|FLAT)\b")


def supports_color(stream) -> bool:
    """Whether ``stream`` is an interactive terminal and the environment allows color.

    Decided per stream, as stdout and stderr can be redirected separately. NO_COLOR
    disables color when set to any non-empty value (https://no-color.org).
    """
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    try:
        return stream.isatty() is True
    except (AttributeError, OSError, ValueError):  # No stream, or a closed one.
        return False


def paint(text: str, color: str | None, stream, *, allowed: bool = True) -> str:
    """``text`` in ``color``, reset at its end, or unchanged when ``stream`` takes no color.

    ``allowed=False`` is ``--no-color``.
    """
    if not (allowed and color and text and supports_color(stream)):
        return text
    return f"{color}{text}{colors.ENDC}"


def paint_signal(text: str, stream, *, allowed: bool = True) -> str:
    """Color each directional word of a formatted strategy signal on its own.

    For signal text only: never pass log messages or broker-provided content.
    """
    return _SIGNAL_WORD.sub(
        lambda word: paint(word[0], _SIGNAL_COLORS[word[0].upper()], stream, allowed=allowed), text)
