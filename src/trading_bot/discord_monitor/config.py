"""Private Discord service configuration, separate from the Capital.com credentials.

The service reads exactly one file, ``.env.discord`` in this checkout by default
(``tb-discord --config PATH`` selects another). It never reads ``.env``, the process
environment or any broker credential: a file that names a Capital.com variable is
refused. The file must be a private regular file (no group or other permissions,
owned by the user, not a link). It is parsed without interpolation.

Variables (case-sensitive):

``DISCORD_BOT_TOKEN``            required; the bot token, never logged or displayed
``DISCORD_GUILD_ID``             required; the one guild (server) commands are accepted in
``DISCORD_ALLOWED_USER_IDS``     required; comma-separated user IDs allowed to use commands
``DISCORD_COMMAND_CHANNEL_IDS``  channels commands are accepted in; default: the
                                 bot-control channel. One of the two is required.
``DISCORD_CHANNEL_<NAME>``       optional notification channels, see ``CHANNELS``
``DISCORD_ENVIRONMENTS``         optional ``demo``, ``live`` or ``demo,live`` (default)
``DISCORD_CONTROL_USER_IDS``     optional; users (of the allowed ones) who may pause, resume
                                 and stop DEMO instances, only in the bot-control channel.
                                 Unset: control commands do not exist

Errors are fixed codes (``DiscordConfigError``) and never contain values.
"""

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
import unicodedata

from dotenv.parser import parse_stream

from trading_bot.config.paths import ROOT

DEFAULT_PATH = ROOT / ".env.discord"

# Notification categories, in display order. Each may name its own channel.
CHANNELS = ("bot_status", "trade_signals", "orders", "positions", "market_status", "errors",
            "system_logs", "bot_control")
CHANNEL_KEYS = {name: f"DISCORD_CHANNEL_{name.upper()}" for name in CHANNELS}
# Categories without their own channel are posted to the bot-status channel, except
# these, which are only posted when configured.
NO_FALLBACK = frozenset(("system_logs",))

TOKEN_KEY = "DISCORD_BOT_TOKEN"
GUILD_KEY = "DISCORD_GUILD_ID"
USERS_KEY = "DISCORD_ALLOWED_USER_IDS"
COMMAND_CHANNELS_KEY = "DISCORD_COMMAND_CHANNEL_IDS"
ENVIRONMENTS_KEY = "DISCORD_ENVIRONMENTS"
CONTROL_USERS_KEY = "DISCORD_CONTROL_USER_IDS"
ALLOWED_KEYS = frozenset((TOKEN_KEY, GUILD_KEY, USERS_KEY, COMMAND_CHANNELS_KEY,
                          ENVIRONMENTS_KEY, CONTROL_USERS_KEY, *CHANNEL_KEYS.values()))
# Capital.com variables (trading_config.ALLOWED_KEYS), named here without importing
# the credential module: they must never appear in the Discord configuration.
BROKER_KEYS = frozenset(("X-CAP-API-KEY", "identifier", "password", "CST", "X_SECURITY_TOKEN"))

_SNOWFLAKE = re.compile(r"[1-9][0-9]{16,19}")
_TOKEN = re.compile(r"[A-Za-z0-9_.\-]{50,200}")
_PLACEHOLDER_PREFIXES = ("your_", "enter_", "replace_", "example", "changeme", "placeholder")


class DiscordConfigError(ValueError):
    """A fixed code; never contains a configuration value or path."""


class Secret:
    """A value that is never shown by ``repr``, ``str`` or formatting."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self):
        return "Secret('<redacted>')"

    __str__ = __repr__

    def __format__(self, spec):
        return repr(self)

    def __eq__(self, other):
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self):
        return hash(Secret)

    def __reduce__(self):
        raise TypeError("Secret values cannot be serialized")


@dataclass(frozen=True)
class DiscordConfig:
    token: Secret = field(repr=False)
    guild_id: int
    allowed_user_ids: frozenset
    command_channel_ids: frozenset
    channels: dict = field(default_factory=dict)  # category -> channel ID, configured only
    environments: tuple = ("demo", "live")
    control_user_ids: frozenset = frozenset()  # Empty: no control commands.

    @property
    def control_enabled(self) -> bool:
        return bool(self.control_user_ids)

    @property
    def control_channel_id(self) -> int | None:
        """The only channel in which control commands and buttons are accepted."""
        return self.channels.get("bot_control")

    def channel_for(self, category) -> int | None:
        """The channel of ``category``: its own, else bot-status unless it has no fallback."""
        if category in self.channels:
            return self.channels[category]
        if category in NO_FALLBACK:
            return None
        return self.channels.get("bot_status")

    def summary(self) -> dict:
        """What is configured, without the token or any ID."""
        return {"allowed_users": len(self.allowed_user_ids),
                "control_users": len(self.control_user_ids),
                "command_channels": len(self.command_channel_ids),
                "notification_channels": {name: (name in self.channels) for name in CHANNELS},
                "environments": list(self.environments)}


def _placeholder(value: str) -> bool:
    lowered = value.lower()
    return (lowered.startswith(_PLACEHOLDER_PREFIXES) or (value.startswith("<") and value.endswith(">"))
            or "${" in value or "****" in value)


def _snowflake(value, code) -> int:
    if not isinstance(value, str) or not _SNOWFLAKE.fullmatch(value) or int(value) >= 2**64:
        raise DiscordConfigError(code)
    return int(value)


def _snowflakes(value, code) -> frozenset:
    if not isinstance(value, str) or not value.strip():
        raise DiscordConfigError(code)
    return frozenset(_snowflake(item.strip(), code) for item in value.split(","))


def _private_file(path: Path):
    if not hasattr(os, "getuid"):  # No owner check (native Windows): fail closed.
        raise DiscordConfigError("discord_configuration_platform_unsupported")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise DiscordConfigError("discord_configuration_missing") from None
    except OSError:
        raise DiscordConfigError("discord_configuration_unreadable") from None
    if not stat.S_ISREG(info.st_mode):
        raise DiscordConfigError("discord_configuration_requires_private_regular_file")
    if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.getuid():
        raise DiscordConfigError("discord_configuration_requires_private_regular_file")


def load_config(path=None) -> DiscordConfig:
    """Read and validate the private Discord configuration file."""
    path = Path(path) if path is not None else DEFAULT_PATH
    _private_file(path)
    try:
        with path.open(encoding="utf-8") as stream:
            bindings = list(parse_stream(stream))
    except (OSError, UnicodeDecodeError):
        raise DiscordConfigError("discord_configuration_unreadable") from None
    return parse_bindings(bindings)


def parse_text(text: str) -> DiscordConfig:
    """Validate configuration text (tests and ``load_config``)."""
    import io
    return parse_bindings(list(parse_stream(io.StringIO(text))))


def parse_bindings(bindings) -> DiscordConfig:
    if any(binding.error for binding in bindings):
        raise DiscordConfigError("discord_configuration_parse_error")
    named = [binding for binding in bindings if binding.key is not None]
    if any(binding.key in BROKER_KEYS for binding in named):
        raise DiscordConfigError("broker_credentials_not_allowed_in_discord_configuration")
    if any(binding.key not in ALLOWED_KEYS for binding in named):
        raise DiscordConfigError("unexpected_discord_configuration_variable")
    if len({binding.key for binding in named}) != len(named):
        raise DiscordConfigError("duplicate_discord_configuration_variable")
    values = {binding.key: binding.value for binding in named
              if binding.value is not None and binding.value.strip()}

    token = values.get(TOKEN_KEY)
    if (not isinstance(token, str) or _placeholder(token) or not _TOKEN.fullmatch(token)
            or any(unicodedata.category(ch).startswith("C") for ch in token)):
        raise DiscordConfigError("invalid_or_placeholder_discord_token")
    if any(value == token for key, value in values.items() if key != TOKEN_KEY):
        raise DiscordConfigError("discord_token_repeated_in_configuration")
    for key, value in values.items():
        if key != TOKEN_KEY and _placeholder(value):
            raise DiscordConfigError("placeholder_discord_configuration_value")

    guild_id = _snowflake(values.get(GUILD_KEY), "invalid_discord_guild_id")
    users = _snowflakes(values.get(USERS_KEY), "discord_user_allowlist_required")
    channels = {name: _snowflake(values[key], "invalid_discord_channel_id")
                for name, key in CHANNEL_KEYS.items() if key in values}
    if COMMAND_CHANNELS_KEY in values:
        command_channels = _snowflakes(values[COMMAND_CHANNELS_KEY], "invalid_discord_channel_id")
    elif "bot_control" in channels:
        command_channels = frozenset((channels["bot_control"],))
    else:
        raise DiscordConfigError("discord_command_channel_allowlist_required")

    environments = ("demo", "live")
    if ENVIRONMENTS_KEY in values:
        names = [item.strip() for item in values[ENVIRONMENTS_KEY].split(",")]
        if not names or any(name not in ("demo", "live") for name in names):
            raise DiscordConfigError("invalid_discord_environments")
        environments = tuple(name for name in ("demo", "live") if name in names)
    control_users = frozenset()
    if CONTROL_USERS_KEY in values:
        control_users = _snowflakes(values[CONTROL_USERS_KEY], "invalid_discord_control_user_id")
        if not control_users <= users:
            raise DiscordConfigError("discord_control_users_must_be_allowed_users")
        if "bot_control" not in channels:
            raise DiscordConfigError("discord_control_channel_required")
        if "demo" not in environments:
            raise DiscordConfigError("discord_control_requires_demo_environment")
    return DiscordConfig(token=Secret(token), guild_id=guild_id, allowed_user_ids=users,
                         command_channel_ids=command_channels, channels=channels,
                         environments=environments, control_user_ids=control_users)
