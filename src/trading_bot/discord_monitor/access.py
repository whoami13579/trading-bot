"""Deny-by-default authorization of every Discord command and interaction.

An interaction is allowed only when all of these hold: it comes from a guild (never a
direct message or a group DM), that guild is the configured one, the channel is in the
command-channel allowlist (a thread counts as its own channel and must be listed), and
the user ID is in the user allowlist. Anything missing or of the wrong type is denied.

Control commands and their confirmation buttons (``/pause``, ``/resume``, ``/stop``) use a
stricter check (``control_denial``): the configured guild, the bot-control channel only and
the separate control-user allowlist. Without that allowlist they are always denied.

Denials share one generic reply (``DENIED_TEXT``) that names no instance, status, rule
or ID; the reason code is only logged locally.
"""

from dataclasses import dataclass
import logging

_LOGGER = logging.getLogger(__name__)

DENIED_TEXT = "This command is not available here."

# Reason codes, in the order they are checked.
DIRECT_MESSAGE = "direct_message"
GUILD_NOT_ALLOWED = "guild_not_allowed"
CHANNEL_NOT_ALLOWED = "channel_not_allowed"
USER_NOT_ALLOWED = "user_not_allowed"
CALLER_UNKNOWN = "caller_unknown"
CONTROL_DISABLED = "control_disabled"


@dataclass(frozen=True)
class Caller:
    """Who sent an interaction and where; IDs as Discord reports them."""

    user_id: int | None
    guild_id: int | None
    channel_id: int | None


def _id(value) -> bool:
    return type(value) is int and value > 0


def _denial(config, caller, channel_ids, user_ids) -> str | None:
    if not isinstance(caller, Caller) or not _id(caller.user_id):
        return CALLER_UNKNOWN
    if caller.guild_id is None:
        return DIRECT_MESSAGE
    if not _id(caller.guild_id) or caller.guild_id != config.guild_id:
        return GUILD_NOT_ALLOWED
    if not _id(caller.channel_id) or caller.channel_id not in channel_ids:
        return CHANNEL_NOT_ALLOWED
    if caller.user_id not in user_ids:
        return USER_NOT_ALLOWED
    return None


def denial(config, caller) -> str | None:
    """None when ``caller`` may use the read-only commands, otherwise the reason code."""
    return _denial(config, caller, config.command_channel_ids, config.allowed_user_ids)


def control_denial(config, caller) -> str | None:
    """None when ``caller`` may use control commands and buttons, otherwise the reason."""
    if not config.control_enabled or config.control_channel_id is None:
        return CONTROL_DISABLED
    return _denial(config, caller, (config.control_channel_id,),
                   config.control_user_ids & config.allowed_user_ids)


def authorized(config, caller, command="interaction", *, control=False) -> bool:
    reason = control_denial(config, caller) if control else denial(config, caller)
    if reason is not None:
        # No IDs or names in the log: the reason code says which check failed.
        _LOGGER.warning("Discord %s denied reason=%s", command if isinstance(command, str)
                        and command.isidentifier() else "interaction", reason)
        return False
    return True
