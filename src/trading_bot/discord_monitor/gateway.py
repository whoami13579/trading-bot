"""discord.py adapter: the only module that imports ``discord`` (the ``discord`` extra).

The client asks for no gateway intents at all (``Intents.none()``): slash-command
interactions arrive without any, and notifications are sent over REST to configured
channel IDs. No privileged intent, no Message Content intent and no Administrator
permission are needed. Commands are registered for the configured guild only and are
marked guild-only. ``GuardedTree.interaction_check`` authorizes every interaction
(``access``) before any command runs; ``DiscordService.command`` checks again.

Replies are ephemeral (visible only to the caller) and never mention anyone.
"""

import asyncio
import logging

from trading_bot.discord_monitor import access, render
from trading_bot.discord_monitor.commands import COMMANDS, LOG_DEFAULT, LOG_MAX
from trading_bot.discord_monitor.service import (
    DeliveryRejected, RateLimited, TransportUnavailable)

_LOGGER = logging.getLogger(__name__)

MAX_RATELIMIT_TIMEOUT = 30.0  # Longer rate limits raise instead of blocking delivery.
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
    """Sends embeds to a channel ID over REST and maps failures to transport errors."""

    def __init__(self, client):
        self.client = client

    async def send(self, channel_id, embeds):
        discord = require_discord()
        import aiohttp

        channel = self.client.get_partial_messageable(channel_id)
        try:
            await channel.send(embeds=[discord.Embed.from_dict(body) for body in embeds],
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.RateLimited as error:
            raise RateLimited(error.retry_after) from None
        except discord.Forbidden:
            raise DeliveryRejected("missing_access") from None
        except discord.NotFound:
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


async def _send_reply(interaction, reply):
    discord = require_discord()
    for batch in render.messages(reply.embeds) or [[]]:
        await interaction.followup.send(
            content=None if batch else "Nothing to show.",
            embeds=[discord.Embed.from_dict(body) for body in batch], ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())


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
            if access.authorized(config, caller_of(interaction), name):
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
            self.service = service_factory(DiscordTransport(self))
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
            self._monitor = asyncio.create_task(self.service.run(self._stopping))

        async def on_ready(self):
            _LOGGER.info("Discord connected; read-only monitoring active")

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

        for name, description in COMMANDS.items():
            callback = logs if name == "logs" else instance_command(name)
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
