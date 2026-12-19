"""Optional, read-only Discord monitoring of trading bot instances (issue #38).

``tb-discord`` is an independent process and a frontend of the management interface
(``trading_bot.management``). It reads the private local store, answers guild-scoped
slash commands and posts notifications. It never loads Capital.com credentials, never
contacts a broker, never connects to the trading process and has no command that
changes anything.

Modules:

``config``         the private ``.env.discord`` file, separate from the Capital.com ``.env``
``access``         deny-by-default authorization of every command (user, guild, channel)
``render``         embeds (plain dicts) for command replies and notifications
``commands``       the seven read-only slash commands, answered from the store
``notifications``  events to notifications, throttling and the bounded outbox
``service``        polling, delivery, pacing and backoff against a ``Transport``
``gateway``        the only module that imports ``discord.py`` (the ``discord`` extra)

Everything except ``gateway`` is plain Python and is tested with a fake transport.
See docs/discord.md.
"""
