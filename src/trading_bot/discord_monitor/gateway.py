"""discord.py adapter: the only module that imports ``discord`` (the ``discord`` extra).

The client asks for no gateway intents at all (``Intents.none()``): slash-command
interactions arrive without any, and notifications are sent over REST to configured
channel IDs. No privileged intent, no Message Content intent and no Administrator
permission are needed. Commands are registered for the configured guild only and are
marked guild-only. ``GuardedTree.interaction_check`` authorizes every interaction
(``access``) before any command runs; ``DiscordService.command`` checks again.

Control commands (issue #39) are registered only with a control-user allowlist. They
answer with two buttons in an ephemeral message; ``ConfirmView`` authorizes every press
with the stricter control check, and ``DiscordService.control`` checks once more.

Replies are ephemeral (visible only to the caller) and never mention anyone.
Notifications go only to channels that ``DiscordTransport.verify`` confirmed to belong
to the configured guild.
"""

import asyncio
import logging
import time

from trading_bot.discord_monitor import access, render
from trading_bot.discord_monitor.commands import COMMANDS, LOG_DEFAULT, LOG_MAX
from trading_bot.discord_monitor.control import CONFIRM_TTL, CONTROL_COMMANDS
from trading_bot.discord_monitor.service import (
    DeliveryRejected, RateLimited, TransportError, TransportUnavailable)

_LOGGER = logging.getLogger(__name__)

MAX_RATELIMIT_TIMEOUT = 30.0  # Longer rate limits raise instead of blocking delivery.
REVALIDATE_AFTER = 3600.0  # Seconds a verified notification channel is trusted.
MAX_VERIFIED_CHANNELS = 64
SHUTDOWN_TIMEOUT = 5.0
EXTRA_MISSING = "discord_extra_not_installed"


class DiscordUnavailable(RuntimeError):
    """discord.py is not installed; install the ``discord`` extra."""


def require_discord():
    try:
        import discord  # noqa: F401
        from discord import app_commands  # noqa: F401
    except ImportError:
        raise DiscordUnavailable(EXTRA_MISSING) from None
    return discord


def caller_of(interaction) -> access.Caller:
    user = getattr(interaction, "user", None)
    return access.Caller(getattr(user, "id", None), getattr(interaction, "guild_id", None),
                         getattr(interaction, "channel_id", None))


class DiscordTransport:
    """Sends embeds to a channel ID over REST and maps failures to transport errors.

    Before any embed goes to a channel, the channel is fetched (REST, no intents) and
    must be a messageable channel or thread of the configured guild. A DM, a group DM,
    a channel of another guild, an unsupported type or a channel that cannot be fetched
    is refused (``DeliveryRejected``) with nothing sent; a network failure while
    verifying is retried later like any other. A verification is reused for
    ``revalidate_after`` seconds and dropped when Discord refuses a send.
    """

    def __init__(self, client, guild_id, *, revalidate_after=REVALIDATE_AFTER,
                 monotonic=time.monotonic):
        self.client = client
        self.guild_id = guild_id
        self.revalidate_after = revalidate_after
        self._monotonic = monotonic
        self._verified = {}  # channel ID -> monotonic time of its verification.

    async def verify(self, channel_id):
        """Raise unless ``channel_id`` is a messageable channel of the configured guild."""
        discord = require_discord()
        import aiohttp

        verified_at = self._verified.get(channel_id)
        if verified_at is not None and self._monotonic() - verified_at < self.revalidate_after:
            return
        self._verified.pop(channel_id, None)
        try:
            channel = await self.client.fetch_channel(channel_id)
        except discord.RateLimited as error:
            raise RateLimited(error.retry_after) from None
        except discord.NotFound:
            raise DeliveryRejected("unknown_channel") from None
        except discord.InvalidData:
            raise DeliveryRejected("unsupported_channel") from None
        except discord.HTTPException as error:
            status = getattr(error, "status", None)
            if status == 429:
                raise RateLimited(5.0) from None
            if isinstance(status, int) and 400 <= status < 500:
                raise DeliveryRejected("channel_not_verifiable") from None
            raise TransportUnavailable("discord_server_error") from None
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            raise TransportUnavailable("network_error") from None
        if not isinstance(channel, (discord.abc.GuildChannel, discord.Thread)):
            raise DeliveryRejected("channel_not_in_guild")  # DM, group DM or unknown.
        if getattr(getattr(channel, "guild", None), "id", None) != self.guild_id:
            raise DeliveryRejected("channel_not_in_guild")
        if not isinstance(channel, discord.abc.Messageable):
            raise DeliveryRejected("unsupported_channel")
        if len(self._verified) >= MAX_VERIFIED_CHANNELS:
            self._verified.clear()
        self._verified[channel_id] = self._monotonic()

    async def send(self, channel_id, embeds):
        discord = require_discord()
        import aiohttp

        await self.verify(channel_id)  # Raises before any embed is sent.
        channel = self.client.get_partial_messageable(channel_id, guild_id=self.guild_id)
        try:
            await channel.send(embeds=[discord.Embed.from_dict(body) for body in embeds],
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.RateLimited as error:
            raise RateLimited(error.retry_after) from None
        except discord.Forbidden:
            self._verified.pop(channel_id, None)
            raise DeliveryRejected("missing_access") from None
        except discord.NotFound:
            self._verified.pop(channel_id, None)
            raise DeliveryRejected("unknown_channel") from None
        except discord.HTTPException as error:
            status = getattr(error, "status", None)
            if status == 429:
                raise RateLimited(5.0) from None
            if isinstance(status, int) and 400 <= status < 500:
                raise DeliveryRejected("message_refused") from None
            raise TransportUnavailable("discord_server_error") from None
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            raise TransportUnavailable("network_error") from None


async def _send_reply(interaction, reply, **options):
    discord = require_discord()
    for batch in render.messages(reply.embeds) or [[]]:
        await interaction.followup.send(
            content=None if batch else "Nothing to show.",
            embeds=[discord.Embed.from_dict(body) for body in batch], ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(), **options)


def confirm_view(config, service, token, action):
    """Confirm and Cancel buttons for one confirmation ``token`` (needs a running loop)."""
    discord = require_discord()

    class ConfirmView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=CONFIRM_TTL)
            for step, label, style in (
                    ("confirm", f"Confirm {action} (DEMO)", discord.ButtonStyle.danger),
                    ("cancel", "Cancel", discord.ButtonStyle.secondary)):
                button = discord.ui.Button(label=label, style=style)
                button.callback = self._pressed(step)
                self.add_item(button)

        async def interaction_check(self, interaction) -> bool:
            if access.authorized(config, caller_of(interaction), "confirmation", control=True):
                return True
            await interaction.response.send_message(access.DENIED_TEXT, ephemeral=True)
            return False

        def _pressed(self, step):
            async def callback(interaction):
                self.stop()  # One press only; the token is also single-use.
                text = (f"{action.capitalize()} REQUESTED: waiting for the trading process…"
                        if step == "confirm" else "Cancelling…")
                await interaction.response.edit_message(content=text, embeds=[], view=None)
                reply = await service.control(step, caller_of(interaction), token)
                if reply is None:
                    await interaction.followup.send(access.DENIED_TEXT, ephemeral=True)
                    return
                await _send_reply(interaction, reply)
            return callback

        async def on_error(self, interaction, error, item):
            _LOGGER.warning("Discord control failed error=%s", type(error).__name__)
            try:
                text = ("The request failed and its effect is UNKNOWN: check /status before "
                        "relying on any state.")
                if interaction.response.is_done():
                    await interaction.followup.send(text, ephemeral=True)
                else:
                    await interaction.response.send_message(text, ephemeral=True)
            except discord.DiscordException:
                pass

    return ConfirmView()


def build_client(config, service_factory):
    """A discord.py client for ``config``; ``service_factory(transport)`` builds the
    ``DiscordService`` that the client runs once it has logged in."""
    discord = require_discord()
    from discord import app_commands

    guild = discord.Object(id=config.guild_id)
    environment_choices = [app_commands.Choice(name="DEMO", value="demo"),
                           app_commands.Choice(name="LIVE", value="live")]

    class GuardedTree(app_commands.CommandTree):
        async def interaction_check(self, interaction) -> bool:
            name = getattr(getattr(interaction, "command", None), "name", "interaction")
            if access.authorized(config, caller_of(interaction), name,
                                 control=name in CONTROL_COMMANDS):
                return True
            try:
                if (interaction.type == discord.InteractionType.application_command
                        and not interaction.response.is_done()):
                    await interaction.response.send_message(access.DENIED_TEXT, ephemeral=True)
            except discord.DiscordException:
                pass
            return False

        async def on_error(self, interaction, error):
            if isinstance(error, app_commands.CheckFailure):
                return  # Denied and answered in interaction_check.
            _LOGGER.warning("Discord command failed error=%s",
                            type(getattr(error, "original", error)).__name__)
            try:
                # A slash command alone never changes anything (control needs a button).
                text = "The command failed; nothing was changed. Try again shortly."
                if interaction.response.is_done():
                    await interaction.followup.send(text, ephemeral=True)
                else:
                    await interaction.response.send_message(text, ephemeral=True)
            except discord.DiscordException:
                pass

    class MonitorClient(discord.Client):
        def __init__(self):
            super().__init__(intents=discord.Intents.none(),
                             max_ratelimit_timeout=MAX_RATELIMIT_TIMEOUT,
                             allowed_mentions=discord.AllowedMentions.none())
            self.tree = GuardedTree(self)
            self.transport = DiscordTransport(self, config.guild_id)
            self.service = service_factory(self.transport)
            self._stopping = asyncio.Event()
            self._monitor = None
            for command in _commands():
                self.tree.add_command(command, guild=guild)

        async def setup_hook(self):
            try:
                await self.tree.sync(guild=guild)
            except discord.Forbidden:
                _LOGGER.error("Discord refused the guild commands reason=missing_access: invite "
                              "the bot to the configured guild with the applications.commands "
                              "scope")
                raise
            await self._check_channels()
            self._monitor = asyncio.create_task(self.service.run(self._stopping))

        async def _check_channels(self):
            """Report misconfigured notification channels at start (category names
            only); delivery verifies each channel again before sending."""
            for category, channel_id in sorted(config.channels.items()):
                try:
                    await self.transport.verify(channel_id)
                except DeliveryRejected as error:
                    _LOGGER.warning("Discord notification channel %s refused reason=%s; "
                                    "nothing is sent there", category, error.reason)
                except TransportError as error:
                    _LOGGER.warning("Discord notification channel %s not verified yet "
                                    "reason=%s", category, error.reason)

        async def on_ready(self):
            _LOGGER.info("Discord connected; %s", "monitoring and DEMO process control active"
                         if config.control_enabled else "read-only monitoring active")

        async def on_resumed(self):
            _LOGGER.info("Discord session resumed; events are not replayed")

        async def close(self):
            self._stopping.set()
            if self._monitor is not None:
                try:
                    await asyncio.wait_for(self._monitor, SHUTDOWN_TIMEOUT)
                except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                    pass
            await super().close()

    def _commands():
        made = []

        async def answer(interaction, name, **options):
            caller = caller_of(interaction)
            if not access.authorized(config, caller, name):
                await interaction.response.send_message(access.DENIED_TEXT, ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            reply = await interaction.client.service.command(name, caller, **options)
            if reply is None:
                await interaction.followup.send(access.DENIED_TEXT, ephemeral=True)
                return
            await _send_reply(interaction, reply)

        def instance_command(name):
            @app_commands.describe(instance="Instance ID, as /status lists it (default: all)",
                                   environment="DEMO or LIVE (default: all monitored)")
            @app_commands.choices(environment=environment_choices)
            async def callback(interaction: discord.Interaction, instance: str | None = None,
                               environment: app_commands.Choice[str] | None = None):
                await answer(interaction, name, instance=instance,
                             environment=environment.value if environment else None)
            return callback

        @app_commands.describe(instance="Instance ID (required when several are recorded)",
                               environment="DEMO or LIVE", limit="Number of events")
        @app_commands.choices(environment=environment_choices)
        async def logs(interaction: discord.Interaction, instance: str | None = None,
                       environment: app_commands.Choice[str] | None = None,
                       limit: app_commands.Range[int, 1, LOG_MAX] = LOG_DEFAULT):
            await answer(interaction, "logs", instance=instance,
                         environment=environment.value if environment else None, limit=limit)

        def control_command(action):
            @app_commands.describe(instance="DEMO instance ID, as /status lists it (required "
                                            "when several are running)")
            async def callback(interaction: discord.Interaction, instance: str | None = None):
                caller = caller_of(interaction)
                if not access.authorized(config, caller, action, control=True):
                    await interaction.response.send_message(access.DENIED_TEXT, ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=True, thinking=True)
                service = interaction.client.service
                reply = await service.control("prompt", caller, action, instance=instance)
                if reply is None:
                    await interaction.followup.send(access.DENIED_TEXT, ephemeral=True)
                    return
                await _send_reply(interaction, reply, **(
                    {"view": confirm_view(config, service, reply.token, action)}
                    if reply.token else {}))
            return callback

        offered = {**COMMANDS, **(CONTROL_COMMANDS if config.control_enabled else {})}
        for name, description in offered.items():
            callback = (logs if name == "logs" else control_command(name)
                        if name in CONTROL_COMMANDS else instance_command(name))
            command = app_commands.Command(name=name, description=description, callback=callback)
            command = app_commands.guild_only()(command)
            command = app_commands.allowed_contexts(guilds=True, dms=False,
                                                    private_channels=False)(command)
            command = app_commands.allowed_installs(guilds=True, users=False)(command)
            made.append(command)
        return made

    return MonitorClient()


def run(config, service_factory):
    """Connect and serve until interrupted; the token is passed only to discord.py."""
    discord = require_discord()
    import aiohttp

    logging.getLogger("discord").setLevel(logging.WARNING)
    client = build_client(config, service_factory)
    # Fixed codes only: discord.py and aiohttp messages are never shown.
    try:
        client.run(config.token.reveal(), log_handler=None)
    except discord.LoginFailure:
        raise RuntimeError("discord_login_failed") from None
    except discord.Forbidden:
        raise RuntimeError("discord_guild_access_refused") from None
    except discord.DiscordException:
        raise RuntimeError("discord_client_failed") from None
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
        raise RuntimeError("discord_unreachable") from None
