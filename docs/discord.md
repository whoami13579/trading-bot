# Discord monitoring (`tb-discord`)

Issue #38. `tb-discord` is an optional Discord bot for a private server.
It shows the status of trading bots in slash-command replies and posts notifications
to the channels you choose. It is read-only by default; issue #39 adds opt-in
[process control](#process-control-pause-resume-stop) of DEMO bots. It is a separate process and a frontend of the
[management interface](management.md):

```text
tb-trade --strategy …                 writes   <runtime>/<env>/<instance>.sqlite3
tb-discord                            reads    the same store (read-only SQLite)
                                      talks to Discord (gateway + REST)
                                      control enabled: also the DEMO bot's local socket
```

- **Read-only by default.** Without `DISCORD_CONTROL_USER_IDS` there is no command that
  changes anything. With it, `/pause`, `/resume` and `/stop` exist for DEMO bots. No
  command ever starts a bot, trades or closes a position. WSL service deployment is a
  separate issue.
- **No broker access.** `tb-discord` never loads the Capital.com `.env`, never
  imports the broker client or the execution engine, and never contacts Capital.com.
  Everything it shows comes from the local management store.
- **Independent.** Trading does not need Discord. A trading process runs the same
  whether or not `tb-discord` runs, can reach Discord, or is rate limited, because
  the monitor only reads the store. Discord also needs no configuration for
  trading, backtesting or tests.

## 1. Install the optional extra

discord.py is an optional dependency, so a plain `uv sync --locked` does not install it:

```bash
uv sync --locked --extra discord
uv run --locked tb-check-environment     # reports: optional extra 'discord': installed
```

A later plain `uv sync --locked` removes the extra again. `uv run` keeps it.
Without the extra, `tb-discord --help` and `--check-config` still work, and
starting the bot exits with `discord_extra_not_installed`.

## 2. Create the Discord application (least privilege)

1. In the [Discord Developer Portal](https://discord.com/developers/applications)
   create an application and open **Bot**.
   - Turn **Public Bot** off, so that only you can invite it.
   - Leave every **Privileged Gateway Intent** off (Presence, Server Members,
     Message Content). The bot requests no intents.
   - Reset and copy the token once into `.env.discord` (step 3). Never paste it
     anywhere else.
2. Invite the bot to your private server with only these scopes and permissions
   (OAuth2 → URL Generator, or edit the placeholder below):
   - Scopes: `bot`, `applications.commands`
   - Bot permissions: **View Channels**, **Send Messages**, **Embed Links**
     (permission integer `19456`). Not Administrator, Manage, Mention Everyone or
     anything else.

   ```text
   https://discord.com/oauth2/authorize?client_id=YOUR_APPLICATION_ID&scope=bot%20applications.commands&permissions=19456
   ```

3. Optionally create channels such as `#bot-status`, `#trade-signals`, `#orders`,
   `#positions`, `#market-status`, `#errors`, `#system-logs` and `#bot-control`.
   None are required except one channel for commands. Restrict them to yourself with
   channel permissions. The bot needs View Channels, Send Messages and Embed Links
   in each notification channel. Who can read a channel is decided only by Discord's
   channel permissions: the bot checks that each notification channel belongs to the
   configured server, but it cannot tell who else can see it, so keep these channels
   private.
4. Enable **Developer Mode** (User Settings → Advanced) and use **Copy ID** on the
   server, your user and each channel.

## 3. Configure `.env.discord`

The Discord configuration is a separate private file. It is never the Capital.com
`.env` and has its own loader. A file that names a Capital.com variable is refused.

```bash
cd /path/to/trading-bot
umask 077
cp --no-clobber .env.discord.example .env.discord
chmod 600 .env.discord
git check-ignore -v .env.discord        # must print the .env.* rule
$EDITOR .env.discord
uv run tb-discord --check-config        # validates; prints no token or IDs
```

| Variable | Required | Meaning |
| --- | --- | --- |
| `DISCORD_BOT_TOKEN` | yes | Bot token. Never logged, printed or posted |
| `DISCORD_GUILD_ID` | yes | The one server commands are accepted in |
| `DISCORD_ALLOWED_USER_IDS` | yes | Comma-separated user IDs allowed to use commands. Everyone else is denied |
| `DISCORD_COMMAND_CHANNEL_IDS` | one of the two | Comma-separated channels commands are accepted in |
| `DISCORD_CHANNEL_BOT_CONTROL` | one of the two | Default command channel; also receives the monitor's own "online" notice |
| `DISCORD_CHANNEL_BOT_STATUS` | no | Lifecycle, recovery, cleared conditions; fallback for other unset channels |
| `DISCORD_CHANNEL_TRADE_SIGNALS` | no | Signal changes |
| `DISCORD_CHANNEL_ORDERS` | no | Requested, not sent, submitted, confirmed and uncertain orders |
| `DISCORD_CHANNEL_POSITIONS` | no | Position changes from confirmed orders |
| `DISCORD_CHANNEL_MARKET_STATUS` | no | Market open/closed from the trading schedule |
| `DISCORD_CHANNEL_ERRORS` | no | Halts, abnormal stops, failed cycles, network pauses, a process that stops reporting |
| `DISCORD_CHANNEL_SYSTEM_LOGS` | no | Skipped cycles and unknown event types. Never falls back: unset means not posted |
| `DISCORD_ENVIRONMENTS` | no | `demo`, `live` or `demo,live` (default) |
| `DISCORD_CONTROL_USER_IDS` | no | Users who may pause, resume and stop DEMO bots. Each must also be in `DISCORD_ALLOWED_USER_IDS`. Needs `DISCORD_CHANNEL_BOT_CONTROL` and the `demo` environment. Unset: no control commands |

Rules:

- The file must be a regular file with no group or other permissions
  (`chmod 600`), owned by you, not a link. It is parsed without interpolation,
  and unknown, duplicate or placeholder values are refused with fixed error codes
  that contain no values.
- `.env.discord` and every other `.env.*` are Git-ignored. Only the
  placeholder-only `.env.discord.example` is tracked (`!.env.discord.example`).
- A notification category without its own channel goes to the bot-status channel,
  except system logs. With no bot-status channel either, it is not posted.
- Use `--config FILE` for a configuration elsewhere, with the same permission
  rules.

## 4. Run

```bash
uv run tb-trade --strategy hma                          # any order-capable strategy
uv run tb-discord                                       # in another terminal
uv run tb-discord --runtime-dir .runtime                # a repository-local store
uv run tb-discord --poll-interval 10                    # read the store every 10 s
```

Strategies publish to the local store by default, so no trading option is needed. A
strategy started with `--no-management` is not visible here. If it uses
`--management-dir`, pass the same directory with `--runtime-dir`.

At start the bot registers its commands for the configured guild only and posts
"Discord monitor online (read-only)" with the instances it found. Stop it with
Ctrl+C. Earlier events are not replayed; use `/logs`.

## Commands

All seven read-only commands are guild-only slash commands (no Message Content intent). Replies
are **ephemeral**: only the caller sees them. Every reply names the environment in
its title, `[DEMO]` or `[LIVE]`, and as text, `DEMO (simulated money)` or
`LIVE (real money)`. It shows when the data was recorded (Discord timestamps in your
time zone) and its availability:

| Availability | Meaning |
| --- | --- |
| Current | The trading process is reporting (fresh heartbeat, lock held) |
| STALE | The process stopped reporting (crash, hang, killed) or its heartbeat is older than three intervals. Values are the last recorded ones, and the position is **UNKNOWN** |
| Stopped | The run ended normally; the last recorded state |
| UNKNOWN | Nothing is recorded, or the store could not be read |

| Command | Options | Shows |
| --- | --- | --- |
| `/status` | `instance`, `environment` | Health and reasons, lifecycle (with halt/stop reason), process, assessed position, heartbeat, next boundary |
| `/strategy` | `instance`, `environment` | Strategy key, label, symbol, candle timeframes, schedule interval, max signal delay, read-only flag, start time |
| `/signal` | `instance`, `environment` | Last calculated signal with its boundary and time, last and next boundary |
| `/positions` | `instance`, `environment` | Last broker-verified strategy-owned position (or `UNVERIFIED`, `CHANGING`, `UNCERTAIN`, `UNKNOWN`), verification time, owned and other positions on the instrument |
| `/market` | `instance`, `environment` | Latest `market.status` (open/closed) of the current run, from the trading-week schedule. Only five-day trading-week strategies report it. It is not a broker market status. Without one from the current run: `UNKNOWN`, with an earlier run's status shown only as "Previous run (historical, not current)" |
| `/orders` | `instance`, `environment` | Orders awaiting confirmation, whether an outcome is uncertain, reversal stage and the last five order outcomes |
| `/logs` | `instance`, `environment`, `limit` (1-25, default 10) | The most recent events of one instance |

Without `instance`, a command covers every recorded instance of the monitored
environments (up to ten). `/logs` asks you to choose when several are recorded.
Data comes from the store as the trading process recorded it. Discord never
queries the broker.

## Process control: `/pause`, `/resume`, `/stop`

> **Pausing or stopping does not close positions.** A paused or stopped strategy also sends
> none of its normal exits. Manage open positions on Capital.com.

Control is DEMO only and off by default. To enable it:

1. Set `DISCORD_CONTROL_USER_IDS` and `DISCORD_CHANNEL_BOT_CONTROL` in `.env.discord`,
   check with `uv run tb-discord --check-config`, and restart `tb-discord`.
2. Start the DEMO bot with `uv run tb-trade --strategy hma --remote-control`.

| Command | Effect after confirmation |
| --- | --- |
| `/pause` | No new signals or orders, entries or exits. Orders already sent are still tracked. A restart stays paused |
| `/resume` | Only after `/pause`. The bot verifies its session, pending orders and positions, then uses the next scheduled boundary. Missed signals are not replayed |
| `/stop` | Graceful shutdown. The bot is not restarted, and a later run never adopts its positions |

Each takes an optional `instance`, required when several DEMO bots are running. The
command changes nothing by itself. It shows the instance, its open exposure and the
consequences, with **Confirm** and **Cancel** buttons that only you can see. A
confirmation works once, for 30 seconds, for the same user in the same channel, and only
for the action, instance and run shown. A new command replaces your earlier confirmation.

The reply reports what the engine acknowledged, within about 15 seconds:

| Reply | Meaning |
| --- | --- |
| REQUESTED | Sent, waiting for the trading process |
| COMPLETED | The engine performed it. A stop also shows open positions and unresolved orders |
| ACCEPTED | Received but not performed yet. A pause or stop still takes effect at the next safe point: check `/status` |
| REJECTED | Not performed, with the reason |
| UNCERTAIN | No definite answer. Check `/status` and Capital.com, and stop the bot locally if needed |

LIVE bots are always refused. A bot that halted for safety or lost track of an order cannot
be resumed: it has stopped, and needs manual reconciliation. If Discord disconnects, a
confirmed request still takes effect once, and trading is otherwise unaffected. Outcomes are
also posted to the bot-control channel and appear in `/logs`. `/status` shows
`PAUSED BY USER`. If Discord is unavailable, stop the bot in its terminal with Ctrl+C.
Details: [process control](management.md#process-control).

## Notifications

| Source | Channel | Notes |
| --- | --- | --- |
| `lifecycle.starting`, `lifecycle.running`, `recovery.resumed`, cleared conditions | bot-status | |
| `lifecycle.stopped` | bot-status, and errors when abnormal | Abnormal: a reason other than `cycles_complete`, `shutdown_requested` or `interrupted`, a halt, or an uncertain outcome (also to orders) |
| `signal.changed` | trade-signals | Only when the signal differs from the previous one |
| `order.requested` | orders | `REQUESTED`: about to be sent, outcome not yet known |
| `order.not_sent` | orders | `NOT SENT`: withdrawn before sending (LIVE gate, cycle expired) |
| `order.submitted` | orders | `SUBMITTED`: acknowledged by the broker, awaiting confirmation (DEMO) |
| `order.confirmed` | orders, positions | `CONFIRMED`: confirmation and position list agree; position now open or flat |
| `trading.halted` | errors (and orders if uncertain) | `HALTED`, with `UNCERTAIN` when an order outcome is uncertain: reconcile on Capital.com |
| `cycle.failed`, `recovery.paused` | errors | Throttled |
| `cycle.skipped` | system-logs | Throttled per reason |
| Any other event type | system-logs | "unrecognized event type" only: neither its name nor its fields are shown. Throttled |
| `market.status` | market-status | Trading schedule only |
| `control.accepted`, `control.completed`, `control.rejected`, `control.refused` | bot-control | Audit of process control |
| Status: stopped reporting, boundary overdue, unowned positions, inconsistent position | errors | From the assessment at each poll, once per occurrence |
| Store or instance unreadable | errors | After three consecutive failed polls, once, and "restored" / "readable again" on recovery (bot-status) |
| Delayed start with a full page of new events | errors | "events may be missing": see below |

**Deduplication and throttling.** Each event is read once through an in-memory
cursor. A cursor advances only after a successful read, so events recorded while
reads fail are delivered once reading works again. The first warning of a kind (per instance, type and reason) is posted at
once. Repeats in the next five minutes are counted and posted as one
"(repeated)" summary. Order, halt and lifecycle notifications are never
throttled.

**Rate limits.** Messages are sent one at a time, at most one per channel per
second. Up to ten embeds for the same channel are batched into one message. A
Discord rate limit delays only its channel until `retry_after`. discord.py waits
out short limits itself; limits over 30 s are returned to the monitor.

**Read failures and start.** A single failed read of the store is treated as
transient. Three consecutive failed polls of an instance (or of the store listing)
post "monitoring unavailable", and nothing about it is shown as current; the next
successful poll posts "monitoring restored". An instance recorded when `tb-discord`
starts is read from after its newest event. If the first store listing or the first
read of the instance fails, the later start delivers the events recorded since
`tb-discord` started (at most 100), with an "events may be missing" notice when
there may be more, instead of silently skipping them or replaying the whole history.

**Malformed records.** Stored status and events are validated when read. A damaged
one is reported as `store_record_invalid`, without its content, and affects only its
instance: other instances keep their notifications, and commands show the damaged one
as UNKNOWN. After a malformed status, new events of that instance wait until the
status is readable. The events before a malformed event are delivered, and the
monitor then stays in front of it instead of skipping it, so **later events of that
instance, including orders, are not posted** while "monitoring unavailable" stands.
Check that instance on Capital.com. Reading resumes when the record is gone: the
trading process replaces the status with its next update, and old events leave through
retention. A snapshot with a missing key counts as malformed, so a missing pending
count is never read as "no pending orders". Event fields outside the allowlist are
dropped and never sent, in notifications or in `/logs`.

**Downtime and reconnection.** If Discord cannot be reached, notifications wait in a
bounded queue (500, including the message being sent and the summaries) and delivery
backs off exponentially, up to 60 s, however long the outage lasts. A
notification leaves the queue only after Discord accepted or refused it. While a
message is being sent its notifications are reserved: new notifications can never
evict them, and a failed or cancelled send returns them to the front of the queue.
A full queue evicts the oldest routine notification first, then summaries; order,
halt and abnormal-stop notifications are evicted last, and a new routine
notification is dropped (and counted) rather than evicting them. Notifications that
waited more than five minutes, or were dropped because the queue was full, are
collapsed into one "Notifications not delivered in time" summary per channel.
Order, halt and abnormal-stop notifications are kept and delivered individually,
unless the queue is entirely full of them. A gateway reconnection does not reset the
cursors, and a restart of `tb-discord` starts after the newest recorded event, so
neither replays history. A message whose send timed out may rarely be posted twice.
Nothing the monitor does can submit or repeat an order.

**Refused messages.** If Discord refuses a message (missing access, unknown channel),
it is dropped, not retried, and one warning names the reason code.

**Verified destinations.** Before anything is sent to a notification channel, the bot
fetches the channel (REST, no intents) and sends only to a text-capable channel or
thread of the configured server. A DM, a group DM, a channel of another server, a
category or forum, or a channel the bot cannot fetch is refused with nothing sent
(`channel_not_in_guild`, `unsupported_channel`, `channel_not_verifiable`,
`unknown_channel`). A verification is reused for an hour and repeated after Discord
refuses a send. At start, each configured notification channel is checked and a
misconfigured one is logged by its category name, without IDs.

## Security model

| Control | Implementation |
| --- | --- |
| Deny by default | Every interaction is checked in `CommandTree.interaction_check` and again before the store is read. Allowed only when it comes from the configured guild, from an allowlisted channel (a thread counts as its own channel), from an allowlisted user ID |
| Control commands | A separate allowlist (`DISCORD_CONTROL_USER_IDS`) and only the bot-control channel, checked for the command, for the button and again before anything is sent. Single-use confirmation, 30 s. Denials and unusable confirmations are logged locally with reason codes |
| DMs and other servers | Refused. Commands are registered for the configured guild only and marked guild-only (`contexts=[guild]`, guild install only) |
| No leaks on denial | One generic ephemeral reply, "This command is not available here.", with no data. The reason code is logged locally without IDs |
| Least privilege | `Intents.none()`, no privileged intents, no Message Content, no Administrator; View Channels, Send Messages, Embed Links only |
| No mentions | Every message is sent with `allowed_mentions=none`, and store text is markdown-escaped |
| Credentials | The token sits only in `.env.discord` (mode 600, Git-ignored). It is never logged, printed (`--check-config` shows counts, not IDs) or posted, and its repr is redacted. Broker variables in the file are refused |
| Notification destinations | Each channel is verified to belong to the configured guild before any data is sent; others are refused. Channel visibility itself is controlled by Discord channel permissions |
| No broker or orders | No broker, credential, risk, strategy or execution module is imported (tested in a subprocess), and the store is opened read-only. Control is a typed request to the bot's local socket and has no order command |

If you suspect a token leak, reset it in the Developer Portal at once and update
`.env.discord`.

## Tests

`tests/test_discord_monitor.py` runs offline under `tb-check-offline`. It uses a
fake transport, temporary management stores with synthetic status and events,
synthetic tokens and IDs, and no Discord or broker connection. It covers the
configuration rules and Git ignore rules, authorization (DMs, other guilds,
channels, users, malformed callers), all seven commands in current, stale,
stopped, unknown, uncertain, DEMO and LIVE states, escaping and embed limits, the
event classification for requested, submitted, confirmed and uncertain orders,
throttling, cursors without replay (also after a restart or a recreated store),
crash detection, routing and fallback, pacing, rate limits, downtime, backoff,
refused messages, outage summaries and a full queue. It also covers a send that is
blocked while polls overfill the queue (accepted, refused and failed outcomes), more
than 1024 consecutive delivery failures, persistent status and event read failures,
events recorded during a failed first listing or read, malformed status and events
of one instance beside a healthy one, a previous run's market status, and the
verification of notification channels (other guild, DM, forum, unfetchable). It also checks that a
publishing trading process is unaffected while Discord fails, that the monitor
never writes the store, and import isolation.

`tests/test_remote_control.py` covers the control commands: authorization of commands and
buttons, expired, reused and foreign confirmations, ambiguous and LIVE targets, and the
wording of each outcome.

With the `discord` extra installed, the discord.py adapter tests also run. They
build the client without logging in and check the intents, the guild-only command
registration, `interaction_check`, ephemeral replies without mentions and the
mapping of Discord errors. CI installs all extras so that these tests run there.
