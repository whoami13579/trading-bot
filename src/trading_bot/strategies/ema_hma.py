"""ema-hma: EMA 200/20 trend filter with an HMA16 slope trigger on 5-minute ask closes.

Online execution is the shared single-position engine
(``trading_bot.execution.single_position``). This module supplies the signal
inputs and the pure decision shared with the backtest (``signals.agreement_target``):
when trend and trigger agree, hold that side (opening only when flat); when they
disagree, be flat.

Signal input (issue #11): one read of the broker's newest candles at each boundary,
of which only the candles completed by that boundary are used, as HMA does
(``utils.candles.completed_closes``). The candle still forming is never used. Both
indicators are calculated from that one completed series, so they are aligned to
the same boundary: the EMA trend over its newest ``long_period`` closes and the HMA
trigger over its newest ``3 * hma_period``, exactly the backtest's windows. When
the expected completed candle is missing, the data is malformed or fewer than
``max(long_period, 3 * hma_period)`` candles have completed, the cycle is skipped:
no decision and no order, and an open position is neither closed nor changed.
Misaligned candle timestamps skip the cycle too (strict alignment).

The periods follow the backtest's rules and the history must fit one Capital.com
price request. The limit is 999 completed native candles or 486 completed
``HOUR_2`` candles. Both are checked before authentication.
"""

from trading_bot.config.trading_config import (
    add_execution_arguments,
    add_trading_arguments,
    check_execution_arguments,
    create_trading_api,
    network_policies,
)
from trading_bot.backtesting.timeframes import HOUR_2
from trading_bot.strategies.indicators import (
    check_completed_history, completed_history, completed_history_probe,
)
from trading_bot.strategies import signals
import argparse
from trading_bot.utils.scheduler import SCHEDULE_TIMEFRAMES, wait_until_targets, timeframe_to_minutes

# --- Configuration ---
DEFAULT_SYMBOL: str = "EURUSD"
DEFAULT_HMA_PERIOD: int = signals.EMA_HMA_HMA_PERIOD  # Length of the Hull window
DEFAULT_QUANTITY: int = 100
DEFAULT_DAYS = 7
DEFAULT_LONG_PERIOD = signals.EMA_HMA_LONG_PERIOD
DEFAULT_SHORT_PERIOD = signals.EMA_HMA_SHORT_PERIOD
DEFAULT_TIME_FRAME = signals.EMA_HMA_TIME_FRAME


def target(value, position):
    """Agreement holds or opens that side; disagreement is flat."""
    from trading_bot.execution.single_position import FLAT

    trend, trigger = value
    return signals.agreement_target(trend, trigger, position) or FLAT


def main() -> None:
    parser = argparse.ArgumentParser()
    add_trading_arguments(parser)
    parser.add_argument("--long_period", type=int,
                        help=f"EMA long period (default {DEFAULT_LONG_PERIOD}); "
                             "max(long_period, 3 x hma_period) must be at most 999 "
                             "(486 for HOUR_2)")
    parser.add_argument("--short_period", type=int,
                        help=f"EMA short period, below --long_period (default {DEFAULT_SHORT_PERIOD})")
    parser.add_argument("--hma_period", type=int,
                        help=f"HMA period, at least 2 (default {DEFAULT_HMA_PERIOD})")
    parser.add_argument("--days", type=int)
    candle_timeframes = (*SCHEDULE_TIMEFRAMES, HOUR_2)
    parser.add_argument("--time_frame", type=str, metavar="TIMEFRAME",
                        help=f"Candle timeframe ({', '.join(candle_timeframes)}); "
                             "HOUR_2 requires --schedule-time-frame")
    parser.add_argument("--schedule-time-frame", choices=SCHEDULE_TIMEFRAMES,
                        help="Override the polling schedule independently of candle duration")
    add_execution_arguments(parser)

    args = parser.parse_args()
    check_execution_arguments(parser, args)
    if args.time_frame and args.time_frame not in candle_timeframes:
        parser.error(f"--time_frame must be one of {', '.join(candle_timeframes)}")
    TIME_FRAME: str = args.time_frame or DEFAULT_TIME_FRAME
    if TIME_FRAME == HOUR_2 and not args.schedule_time_frame:
        parser.error("HOUR_2 requires --schedule-time-frame for online execution")
    HMA_PERIOD: int = DEFAULT_HMA_PERIOD if args.hma_period is None else args.hma_period
    LONG_PERIOD: int = DEFAULT_LONG_PERIOD if args.long_period is None else args.long_period
    SHORT_PERIOD: int = DEFAULT_SHORT_PERIOD if args.short_period is None else args.short_period
    try:  # Before authentication: no broker request is made for an invalid configuration.
        signals.check_ema_hma_periods(LONG_PERIOD, SHORT_PERIOD, HMA_PERIOD)
    except ValueError as error:
        parser.error(f"invalid --long_period/--short_period/--hma_period: {error}")
    HISTORY: int = signals.ema_hma_history(LONG_PERIOD, HMA_PERIOD)
    try:
        check_completed_history(HISTORY, "ema-hma max(--long_period, 3 x --hma_period)",
                                time_frame=TIME_FRAME)
    except ValueError as error:
        parser.error(f"{error}; use a smaller --long_period or --hma_period")
    network_policies(args)  # Validated before authentication.
    QUANTITY = args.size
    SYMBOL = args.symbol

    DAYS: int = args.days or DEFAULT_DAYS

    from trading_bot.execution.single_position import SinglePositionStrategy, run

    def signal(api, boundary):
        # Only candles completed by this boundary; None skips the cycle (issue #11).
        closes = completed_history(api, SYMBOL, TIME_FRAME, HISTORY, boundary)
        if closes is None:
            return None
        return signals.ema_hma_signals(closes, LONG_PERIOD, SHORT_PERIOD, HMA_PERIOD,
                                       diagnostics=args.verbose)

    strategy = SinglePositionStrategy(
        key="ema-hma", symbol=SYMBOL, size=QUANTITY,
        schedule=timeframe_to_minutes(args.schedule_time_frame or TIME_FRAME),
        signal=signal, target=target,
        probes=(completed_history_probe(TIME_FRAME, HISTORY),),
        candle_timeframes=(TIME_FRAME,),
        days=DAYS,
        label=f"EMA({SHORT_PERIOD}/{LONG_PERIOD}) + HMA({HMA_PERIOD}) | {TIME_FRAME}",
        format_signal=lambda value: f"EMA trend {value[0]} | HMA trigger {value[1]}",
    )
    # Module-level names are resolved at call time, so they remain patch points.
    run(strategy, args,
        connect=lambda **options: create_trading_api(args, symbol=SYMBOL, size=QUANTITY, **options),
        wait=lambda *targets, **options: wait_until_targets(*targets, **options))


if __name__ == "__main__":
    main()
