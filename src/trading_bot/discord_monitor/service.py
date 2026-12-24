"""The Discord service without Discord: polling, routing, pacing, delivery and commands.

``DiscordService`` talks to Discord only through a ``Transport`` (``gateway`` adapts
discord.py; tests use a fake). Two loops run independently:

* ``poll_once`` reads the local store in a worker thread (``EventFeed``), throttles
  repeated warnings and routes each notification to its configured channels.
* ``deliver_once`` sends at most one message (up to ten embeds) at a time, at most one
  per channel per ``channel_interval`` seconds. A rate limit delays only its channel
  until ``retry_after``. An unreachable Discord backs off exponentially (saturating at
  ``max_backoff``) while notifications wait in the bounded ``Outbox``; the entries of
  the message being sent are reserved, so concurrent polls never evict them, and a
  notification is removed only after Discord accepted or refused it. A message
  Discord refuses (missing access, unknown or unverified channel) is dropped, never
  retried.

Failure isolation: the service is a separate process that reads the store (read-only
SQLite connections) and holds no broker credentials. Nothing here can block or slow the
trading process, and nothing can submit an order. Only a confirmed control command
(``control``, opt-in) asks a DEMO process to pause, resume or stop. Discord downtime,
rate limits and reconnections only delay or summarize notifications.

No replay floods: event cursors live in memory across Discord reconnections and start
at the newest event when the service starts. Non-critical notifications that waited
longer than ``stale_after`` seconds, or were dropped because the outbox was full, are
collapsed into one summary per channel; order, halt and abnormal-stop notifications
are delivered individually.
"""

import asyncio
import logging
import time

from trading_bot.discord_monitor import access, render
from trading_bot.discord_monitor.commands import Commands
from trading_bot.discord_monitor.control import Controls
from trading_bot.discord_monitor.notifications import (
    DEFAULT_OUTBOX_CAPACITY, DEFAULT_THROTTLE_WINDOW, EventFeed, Outbox, Pending, Throttle)
from trading_bot.management import schema

_LOGGER = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_CHANNEL_INTERVAL = 1.0  # Discord allows about five messages per five seconds.
DEFAULT_STALE_AFTER = 300.0
DEFAULT_MAX_BACKOFF = 60.0
DEFAULT_SEND_TIMEOUT = 60.0
MAX_BACKOFF_EXPONENT = 32
IDLE_DELIVERY_WAIT = 0.5


class TransportError(Exception):
    """Base of delivery failures; ``reason`` is a fixed code."""

    def __init__(self, reason="transport_error"):
        self.reason = schema.code(reason)
        super().__init__(self.reason)


class TransportUnavailable(TransportError):
    """Discord is unreachable or failing (network, 5xx, timeout): retry later."""


class RateLimited(TransportError):
    def __init__(self, retry_after):
        super().__init__("rate_limited")
        self.retry_after = float(retry_after) if isinstance(retry_after, (int, float)) else 5.0


class DeliveryRejected(TransportError):
    """Discord refused the message (missing access, unknown channel): never retried."""


class DiscordService:
    def __init__(self, config, interface, transport, *, poll_interval=DEFAULT_POLL_INTERVAL,
                 throttle_window=DEFAULT_THROTTLE_WINDOW, stale_after=DEFAULT_STALE_AFTER,
                 channel_interval=DEFAULT_CHANNEL_INTERVAL, max_backoff=DEFAULT_MAX_BACKOFF,
                 outbox_capacity=DEFAULT_OUTBOX_CAPACITY, send_timeout=DEFAULT_SEND_TIMEOUT,
                 clock=schema.utc_now, monotonic=time.monotonic, sleep=asyncio.sleep):
        self.config = config
        self.transport = transport
        self.poll_interval = poll_interval
        self.stale_after = stale_after
        self.channel_interval = channel_interval
        self.max_backoff = max_backoff
        self.send_timeout = send_timeout
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self.commands = Commands(interface, environments=config.environments, clock=clock)
        self.controls = Controls(interface, clock=clock, monotonic=monotonic) \
            if config.control_enabled else None
        self.feed = EventFeed(interface, environments=config.environments, clock=clock,
                              control=config.control_enabled)
        self.throttle = Throttle(throttle_window)
        self.outbox = Outbox(outbox_capacity)
        self._next_send = {}  # channel -> monotonic time of its next allowed send.
        self._backoff_until = 0.0
        self._failures = 0
        self._rejected_logged = set()
        self.delivered = 0
        self.rejected = 0
        self.unrouted = 0
        self.poll_errors = 0

    # --- commands ---------------------------------------------------------------

    async def command(self, name, caller, **options):
        """The reply to an authorized command, or None when ``caller`` is denied."""
        if not access.authorized(self.config, caller, name):
            return None
        return await asyncio.to_thread(self.commands.run, name, **options)

    async def control(self, step, caller, *args, **options):
        """One control step (``prompt``, ``confirm`` or ``cancel``) of an authorized
        control user, or None when ``caller`` is denied. Every step is checked again."""
        if self.controls is None or not access.authorized(self.config, caller, step, control=True):
            return None
        run = {"prompt": lambda: self.controls.prompt(args[0], caller, **options),
               "confirm": lambda: self.controls.confirm(args[0], caller),
               "cancel": lambda: self.controls.cancel(args[0], caller)}[step]
        return await asyncio.to_thread(run)

    # --- polling and routing ----------------------------------------------------

    async def poll_once(self):
        try:
            notes = await asyncio.to_thread(self.feed.poll)
        except Exception as error:  # Never stop monitoring on a read problem.
            self.poll_errors += 1
            _LOGGER.warning("Discord monitor poll failed error=%s; retrying",
                            type(error).__name__)
            notes = []
        self.enqueue(notes)

    def enqueue(self, notes):
        now = self._monotonic()
        for note in [*self.throttle.summaries(now), *notes]:
            if not self.throttle.admit(note, now):
                continue
            channels = []
            for category in note.categories:
                channel = self.config.channel_for(category)
                if channel is not None and channel not in channels:
                    channels.append(channel)
            if not channels:
                self.unrouted += 1
            for channel in channels:
                self.outbox.put(Pending(channel, note.embed, note.severity, note.critical, now))

    # --- delivery ---------------------------------------------------------------

    def _summary_embed(self, count):
        return render.embed(
            "Notifications not delivered in time",
            f"{count} notification{'s' if count != 1 else ''} could not be delivered while "
            "Discord was unavailable or busy and were summarized here. Use /logs or "
            "/status for the recorded history and the current state.",
            severity="warning", timestamp=self._clock())

    async def deliver_once(self) -> bool:
        """Send one message if one is due; True when the outbox changed.

        The message's entries are reserved while Discord is awaited, so a concurrent
        poll can neither evict nor duplicate them. Every outcome either completes them
        (accepted, refused) or releases them for a retry (rate limited, unavailable,
        cancelled)."""
        now = self._monotonic()
        if now < self._backoff_until:
            return False
        self.outbox.collapse(now, self.stale_after, self._summary_embed)
        items = self.outbox.reserve(lambda channel: self._next_send.get(channel, 0.0) <= now)
        if not items:
            return False
        channel = items[0].channel_id
        try:
            await asyncio.wait_for(self.transport.send(channel, [item.embed for item in items]),
                                   self.send_timeout)
        except RateLimited as error:
            self.outbox.release(items)
            self._next_send[channel] = (self._monotonic()
                                        + max(error.retry_after, self.channel_interval))
            return False
        except DeliveryRejected as error:
            self.outbox.complete(items)
            self.rejected += len(items)
            if (channel, error.reason) not in self._rejected_logged:
                self._rejected_logged.add((channel, error.reason))
                _LOGGER.warning("Discord refused a notification reason=%s; check the channel "
                                "configuration and the bot's channel permissions", error.reason)
            return True
        except (TransportError, asyncio.TimeoutError, OSError) as error:
            self.outbox.release(items)
            self._unavailable(getattr(error, "reason", type(error).__name__))
            return False
        except Exception as error:  # Unexpected: keep the notifications and back off.
            self.outbox.release(items)
            self._unavailable(type(error).__name__)
            return False
        except BaseException:  # Cancelled (shutdown): keep them for a later attempt.
            self.outbox.release(items)
            raise
        self.outbox.complete(items)
        if self._failures:
            _LOGGER.warning("Discord delivery restored after %d failed attempts; %d queued",
                            self._failures, len(self.outbox))
        self._failures = 0
        self.delivered += len(items)
        self._next_send[channel] = self._monotonic() + self.channel_interval
        return True

    def _unavailable(self, reason):
        self._failures += 1
        # Saturating: the exponent is capped before it is evaluated, so any number of
        # consecutive failures gives at most ``max_backoff`` and never overflows.
        delay = min(self.max_backoff, 2.0 ** min(self._failures - 1, MAX_BACKOFF_EXPONENT))
        self._backoff_until = self._monotonic() + delay
        if self._failures == 1:
            _LOGGER.warning("Discord delivery unavailable reason=%s; notifications are queued "
                            "(at most %d) and retried; trading is unaffected",
                            schema.code(str(reason).lower()), self.outbox.capacity)

    # --- loops ------------------------------------------------------------------

    async def run(self, stopping: asyncio.Event):
        """Poll and deliver until ``stopping`` is set."""
        async def poll_loop():
            while not stopping.is_set():
                await self.poll_once()
                await self._wait(stopping, self.poll_interval)

        async def deliver_loop():
            while not stopping.is_set():
                if not await self.deliver_once():
                    await self._wait(stopping, IDLE_DELIVERY_WAIT)

        await asyncio.gather(poll_loop(), deliver_loop())

    async def _wait(self, stopping, seconds):
        try:
            await asyncio.wait_for(stopping.wait(), seconds)
        except asyncio.TimeoutError:
            pass
