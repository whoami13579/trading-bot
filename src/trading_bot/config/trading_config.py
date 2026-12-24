"""Shared, non-interpolating credential loading. Never load or persist session tokens."""

from pathlib import Path
import sys
import unicodedata

from dotenv.parser import parse_stream
from trading_bot.config import strategy_defaults as defaults

from trading_bot.config.paths import ROOT
from trading_bot.utils.colors import colors, paint
DEMO_URL = "https://demo-api-capital.backend-capital.com"
LIVE_URL = "https://api-capital.backend-capital.com"
CREDENTIAL_KEYS = ("X-CAP-API-KEY", "identifier", "password")
ALLOWED_KEYS = frozenset((*CREDENTIAL_KEYS, "CST", "X_SECURITY_TOKEN"))


class ConfigurationError(ValueError):
    """Messages are fixed codes and never include configuration values."""


def endpoint(environment="demo"):
    if environment not in ("demo", "live"):
        raise ConfigurationError("explicit_demo_or_live_environment_required")
    return LIVE_URL if environment == "live" else DEMO_URL


def load_credentials(path=None):
    """Read exactly this checkout's .env, ignoring process environment and legacy tokens.

    parse_stream preserves literal passwords without shell or dotenv interpolation.
    No search in parent directories, global environment mutation, or token cache writes.
    """
    path = Path(path) if path is not None else ROOT / ".env"
    if not path.is_file():
        raise ConfigurationError("shared_credentials_file_missing")
    if path.is_symlink() or path.stat().st_mode & 0o777 != 0o600:
        raise ConfigurationError("shared_credentials_require_private_regular_file_mode_600")
    with path.open(encoding="utf-8") as stream:
        bindings = list(parse_stream(stream))
    if any(b.error for b in bindings):
        raise ConfigurationError("shared_credentials_parse_error")
    named = [b for b in bindings if b.key is not None]
    if any(b.key not in ALLOWED_KEYS for b in named):
        raise ConfigurationError("unexpected_shared_configuration_variable")
    if len({b.key for b in named}) != len(named):
        raise ConfigurationError("duplicate_shared_configuration_variable")
    for binding in named:
        tail = binding.original.string.split("=", 1)[-1].lstrip()
        if (binding.key in CREDENTIAL_KEYS and not tail.startswith(("'", '"'))
                and any(marker in tail for marker in (" #", "\t#"))):
            raise ConfigurationError("ambiguous_unquoted_credential_comment")
    values = {b.key: b.value for b in named}
    for key in CREDENTIAL_KEYS:
        value = values.get(key)
        if (not isinstance(value, str) or not value or value != value.strip()
                or value.lower().startswith(("your_", "enter_", "replace_"))
                or (value.startswith("<") and value.endswith(">"))
                or "****" in value or "••••" in value or "${" in value
                or any(unicodedata.category(ch).startswith("C") for ch in value)):
            raise ConfigurationError("invalid_or_placeholder_shared_credentials")
    return {key: values[key] for key in CREDENTIAL_KEYS}


def add_environment_arguments(parser):
    parser.allow_abbrev = False  # Real-money selection must use an exact supported flag.
    parser.add_argument("--REAL", "--real", dest="real", action="store_true",
                        help="Select Capital.com LIVE (real money); default: DEMO")
    parser.add_argument("--account", help="Active account ID or selection key; never switches accounts")


def integration_environment(argv):
    """Route the two host-restricted integration checkers without a fallback."""
    import argparse
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--REAL", "--real", dest="real", action="store_true")
    parser.add_argument("--environment", choices=("demo", "live"))
    args, _ = parser.parse_known_args(argv)
    if args.real and args.environment == "demo":
        parser.error("--REAL/--real conflicts with --environment demo")
    return "live" if args.real else (args.environment or "demo")


def add_trading_arguments(parser):
    """The same LIVE execution controls on every order-capable strategy."""
    from decimal import Decimal

    add_environment_arguments(parser)
    parser.add_argument("--symbol", default=defaults.SYMBOL, help="Instrument epic (default: EURUSD)")
    parser.add_argument("--size", type=positive_size, default=defaults.SIZE, help="Position size (default: 100)")
    for option in ("margin", "exposure", "charges", "loss"):
        parser.add_argument(f"--max-{option}", type=Decimal,
                            default=getattr(defaults, "MAX_" + option.upper()),
                            help=f"Override LIVE {option} limit in USD (default: %(default)s)")
    parser.add_argument("--max-orders", type=int, default=defaults.MAX_ORDERS,
                        help="LIVE opening-order limit per run (default: %(default)s)")
    parser.add_argument("--stop-distance", type=Decimal, default=defaults.STOP_DISTANCE,
                        help="LIVE broker stop distance in price units (default: %(default)s)")
    parser.add_argument("--fee-profile", type=Path, default=ROOT / ".live-integration/fees.json",
                        help="Optional existing verified evidence for fees absent from the broker API")


def add_network_arguments(parser):
    """Read retry, outage recovery and stale-cycle controls for scheduled strategies."""
    group = parser.add_argument_group(
        "network recovery",
        "Read-only GET retries and DEMO pause/resume. Trade-changing requests are never retried.",
    )
    group.add_argument("--network-retries", type=_bounded(int, 0, 10), default=defaults.NETWORK_RETRIES,
                       help="Retries per read-only request after the first attempt; 0 disables (default: %(default)s)")
    group.add_argument("--network-retry-delay", type=_bounded(float, 0, 600), default=defaults.NETWORK_RETRY_DELAY,
                       help="Seconds before the first retry, doubling per retry (default: %(default)s)")
    group.add_argument("--network-retry-max-delay", type=_bounded(float, 0, 600),
                       default=defaults.NETWORK_RETRY_MAX_DELAY,
                       help="Maximum seconds for one retry delay (default: %(default)s)")
    group.add_argument("--network-retry-jitter", type=_bounded(float, 0, 0.99),
                       default=defaults.NETWORK_RETRY_JITTER,
                       help="Random +/- fraction applied to each delay (default: %(default)s)")
    group.add_argument("--recovery-interval", type=_bounded(float, 1, 3600), default=defaults.RECOVERY_INTERVAL,
                       help="Seconds between connectivity checks while paused (default: %(default)s)")
    group.add_argument("--max-outage", type=_bounded(float, 0, 30 * 86400), default=defaults.MAX_OUTAGE,
                       help="Stop after this many paused seconds; 0 waits indefinitely (default: %(default)s)")
    group.add_argument("--max-signal-delay", type=_bounded(float, 1, 86400), default=defaults.MAX_SIGNAL_DELAY,
                       help="Skip a cycle started more than this many seconds after its boundary "
                            "(default: %(default)s)")
    group.add_argument("--no-network-recovery", dest="network_recovery", action="store_false",
                       help="Stop on a network outage instead of pausing and resuming")


def add_execution_arguments(parser):
    """Options of the shared single-position execution (execution/single_position.py).

    Every scheduled single-position strategy accepts these with the same meaning.
    """
    parser.add_argument("--read-only", action="store_true",
                        help="DEMO session/history diagnostics; never calculates signals, reads "
                             "positions or places orders")
    parser.add_argument("--cycles", type=int, help="Stop after this many scheduled cycles")
    parser.add_argument("--verbose", action="store_true",
                        help="Show candle, indicator, execution and scheduling diagnostics")
    parser.add_argument("--no-color", action="store_true",
                        help="Plain terminal output. Colors are used only on an interactive terminal "
                             "and never with the NO_COLOR environment variable set")
    add_candle_settle_arguments(parser)
    add_network_arguments(parser)
    add_management_arguments(parser)


def add_management_arguments(parser):
    """Local status and event publishing, on by default (issue #43; docs/management.md).

    ``args.management`` is None when neither switch is given (publishing is on), True
    with ``--management`` and False with ``--no-management``.
    """
    group = parser.add_argument_group(
        "management",
        "Publish sanitized status and events to a private local store for tb-manage and "
        "the optional tb-discord. On by default; --no-management disables it. Never blocks "
        "trading: failures only disable publishing.",
    )
    switch = group.add_mutually_exclusive_group()
    switch.add_argument("--management", action="store_true", default=None,
                        help="Publish status and events; the default, accepted for "
                             "compatibility (default store: "
                             "$XDG_STATE_HOME/trading-bot/management, else "
                             "~/.local/state/trading-bot/management)")
    switch.add_argument("--no-management", dest="management", action="store_false", default=None,
                        help="Record nothing for this run; not allowed with --management, "
                             "--management-dir or --instance-id")
    group.add_argument("--management-dir", type=_absolute_path, metavar="DIR",
                       help="Private runtime directory of the store")
    group.add_argument("--instance-id", type=_instance_id, metavar="ID",
                       help="Instance name in the store, unique per environment "
                            "(default: STRATEGY-SYMBOL, such as hma-eurusd, with "
                            "-readonly appended for --read-only runs)")
    group.add_argument("--remote-control", action="store_true",
                       help="DEMO trading runs only: accept pause, resume and stop requests from "
                            "this user's local programs, such as a tb-discord with control "
                            "enabled, over a private Unix socket. Default off. Pause and stop "
                            "never close positions")


def _absolute_path(value):
    return Path(value).expanduser().absolute()


def _instance_id(value):
    import argparse
    from trading_bot.management.schema import valid_instance_id

    if not valid_instance_id(value):
        raise argparse.ArgumentTypeError(
            "expected 1-64 lower-case letters, digits, '-' or '_', starting with a letter or digit")
    return value


def add_candle_settle_arguments(parser):
    """Opt-in wait for just-completed broker candles to settle (issue #17)."""
    group = parser.add_argument_group(
        "candle settle delay",
        "Wait after each boundary before reading candles, for the broker to publish their final "
        "values. The boundary does not move: --max-signal-delay is still measured from it. "
        "Default 0: read at the boundary, as before. Candidate values from the issue #17 "
        "research, not yet confirmed: 30 and 75 (docs/shared-execution.md).",
    )
    limit = defaults.MAX_CANDLE_SETTLE_DELAY
    group.add_argument("--candle-settle-delay", type=_bounded(float, 0, limit),
                       default=defaults.CANDLE_SETTLE_DELAY, metavar="S",
                       help="Seconds after the boundary at which a decision reads its candles "
                            "(default: %(default)s)")
    group.add_argument("--hourly-candle-settle-delay", type=_bounded(float, 0, limit),
                       default=defaults.HOURLY_CANDLE_SETTLE_DELAY, metavar="S",
                       help="Seconds instead, for the strategy's HOUR or longer candles, also "
                            "when smaller or 0. A decision reads every input once, after the "
                            "longest delay one of its completing candles needs (default: "
                            "--candle-settle-delay)")


def color_allowed(args) -> bool:
    """False with ``--no-color``; the stream and NO_COLOR are checked when writing."""
    return getattr(args, "no_color", False) is not True


def check_execution_arguments(parser, args):
    """Reject invalid shared execution options before credentials or authentication."""
    if args.cycles is not None and args.cycles <= 0:
        parser.error("--cycles must be positive")
    if args.read_only and args.real:
        parser.error("read-only diagnostics require DEMO; omit --REAL/--real")
    if args.network_retry_max_delay < args.network_retry_delay:
        parser.error("--network-retry-max-delay must be at least --network-retry-delay")
    if args.management is False:
        for option, value in (("--management-dir", args.management_dir),
                              ("--instance-id", args.instance_id)):
            if value is not None:
                parser.error(f"{option} is not allowed with --no-management")
    if args.remote_control:
        if args.real:
            parser.error("--remote-control is available for DEMO only; LIVE cannot be "
                         "controlled remotely")
        if args.read_only:
            parser.error("--remote-control applies to trading runs, not to --read-only diagnostics")
        if args.management is False:
            parser.error("--remote-control is not allowed with --no-management")
    for option, delay in (("--candle-settle-delay", args.candle_settle_delay),
                          ("--hourly-candle-settle-delay", args.hourly_candle_settle_delay)):
        if delay is not None and delay >= args.max_signal_delay:
            parser.error(f"{option} must be less than --max-signal-delay: every decision "
                         "it applies to would be stale")


def network_policies(args):
    """Build validated retry and recovery policies from add_network_arguments values."""
    from trading_bot.api.retry import RetryPolicy
    from trading_bot.utils.network_recovery import RecoveryPolicy

    try:
        retry = RetryPolicy(max_retries=args.network_retries, base_delay=args.network_retry_delay,
                            max_delay=args.network_retry_max_delay, jitter=args.network_retry_jitter)
        recovery = RecoveryPolicy(enabled=args.network_recovery, interval=args.recovery_interval,
                                  max_outage=args.max_outage)
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from None
    return retry, recovery


def _bounded(kind, minimum, maximum):
    import argparse
    import math

    def parse(value):
        try:
            number = kind(value)
        except (TypeError, ValueError):
            raise argparse.ArgumentTypeError(f"expected a number between {minimum} and {maximum}") from None
        if not math.isfinite(number) or not minimum <= number <= maximum:
            raise argparse.ArgumentTypeError(f"expected a number between {minimum} and {maximum}")
        return number
    return parse


def positive_size(value):
    import argparse
    import math
    try:
        size = float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("size must be a finite positive number") from None
    if not math.isfinite(size) or size <= 0:
        raise argparse.ArgumentTypeError("size must be a finite positive number")
    return size


def create_trading_api(args, *, symbol=None, size=None, order_execution=True):
    """Authenticate only the selected host, verify it, then optionally arm LIVE orders."""
    from trading_bot.api.client import TradingApi

    environment = "live" if args.real else "demo"
    if args.real:
        banner = paint("!!! LIVE TRADING — REAL MONEY AT RISK !!!", colors.YELLOW, sys.stdout,
                       allowed=color_allowed(args))
        print(f"\n{banner}\n")
    if args.real and order_execution:
        from trading_bot.risk.live_execution import LiveExecution
        LiveExecution.validate_options(args, symbol, size)
    api = TradingApi(environment=environment, account=args.account, auto_authenticate=False)
    api.color_errors = color_allowed(args)
    if api.createNewSession() is None:
        from trading_bot.api.network_errors import TradingUnavailable
        if isinstance(getattr(api, "_unavailable", None), str):
            raise TradingUnavailable(api._unavailable) from None
        raise ConfigurationError(f"{environment}_authentication_failed_no_fallback")
    account = api.verify_account_environment()
    api.pin_session_identity(account)
    account_id = account["accountId"]
    suffix = account_id[-4:]
    if len(account_id) <= 4 or not (suffix.isascii() and suffix.isalnum()):
        suffix = ""
    print(paint(f"Authenticated {environment.upper()} account ****{suffix}", colors.GREEN, sys.stdout,
                allowed=color_allowed(args)), flush=True)
    if args.real and order_execution:
        gate = LiveExecution(api, args, symbol, size)
        try:
            gate.arm()
        except BaseException:
            gate.release()
            raise
        api._live_execution = gate
    return api
