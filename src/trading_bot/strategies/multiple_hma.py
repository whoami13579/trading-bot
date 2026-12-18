"""multiple-hma: 4H 13-indicator vote with a 30-minute HMA20 slope trigger.

Online execution is the shared single-position engine
(``trading_bot.execution.single_position``). This module supplies the signal
inputs and the pure decision shared with the backtest (``signals.agreement_target``):
when the long-term vote and the trigger agree, hold that side (opening only when
flat); when they disagree (including a Neutral vote), be flat.

Signal inputs (issue #11): only candles completed by the cycle boundary, as HMA uses
(``utils.candles.completed_closes``), for both timeframes:

* the long-term vote reads the newest 210 completed long-term candles. A long-term
  candle is eligible only from its own completion boundary on: with the defaults, at
  10:30 UTC the 04:00-08:00 HOUR_4 candle is the newest eligible one, and the
  08:00-12:00 candle is used from the 12:00 boundary on. Between long-term
  boundaries the same completed candle is reused at every short-term boundary;
* the trigger reads the newest ``3 * hma_period`` completed short-term candles.

The candle still forming in either timeframe is never used. When an expected
completed candle is missing (including after the weekend reopening, until the first
long-term candle of the new session completes), the data is malformed, or too few
candles have completed, the cycle is skipped: no decision and no order, and an open
position is neither closed nor changed. Misaligned candle timestamps skip the cycle
too (strict alignment).

``--hma_period`` must be at least 2. The trigger history must fit one Capital.com
price request, allowing periods through 333 for a native trigger and 162 for
``HOUR_2``. This is checked before authentication.

Timeframes: ``--long_term`` must be a whole multiple of ``--short_term``. Online,
equal timeframes are accepted (backward compatible); the backtest requires at least
twice the signal timeframe, so such configurations cannot be backtested, and
online/backtest signal equivalence applies only to configurations both support.
"""

from trading_bot.config.trading_config import (
    add_execution_arguments,
    add_trading_arguments,
    check_execution_arguments,
    create_trading_api,
    network_policies,
)
from trading_bot.backtesting.timeframes import HOUR_2, MINUTES
from trading_bot.strategies.indicators import (
    MULTIPLE_HISTORY, check_completed_history, completed_history, completed_history_probe,
)
from trading_bot.strategies import signals
import argparse
from trading_bot.utils.scheduler import SCHEDULE_TIMEFRAMES, wait_until_targets, timeframe_to_minutes

# --- Configuration ---
DEFAULT_SYMBOL: str = "EURUSD"
DEFAULT_HMA_PERIOD: int = signals.MULTIPLE_HMA_HMA_PERIOD  # Length of the Hull window
DEFAULT_QUANTITY: int = 100
DEFAULT_SHORT_TERM = signals.MULTIPLE_HMA_SHORT_TERM
DEFAULT_LONG_TERM = signals.MULTIPLE_HMA_LONG_TERM
DEFAULT_DAYS = 5


def target(value, position):
    """Agreement holds or opens that side; disagreement (or a Neutral vote) is flat."""
    from trading_bot.execution.single_position import FLAT

    long_term, short_term = value
    return signals.agreement_target(long_term, short_term, position) or FLAT


def main() -> None:
    parser = argparse.ArgumentParser()
    add_trading_arguments(parser)
    parser.add_argument("--long_term", type=str,
                        help=f"long-term vote timeframe (default {DEFAULT_LONG_TERM}): a whole multiple "
                             "of --short_term, up to DAY, including synthetic HOUR_2. "
                             "Equal timeframes run online but cannot be "
                             "backtested (the backtest needs at least twice --short_term)")
    parser.add_argument("--hma_period", type=int,
                        help=f"HMA trigger period, 2 to 333 (2 to 162 for HOUR_2; "
                             f"default {DEFAULT_HMA_PERIOD})")
    parser.add_argument("--short_term", type=str,
                        help=f"trigger timeframe (default {DEFAULT_SHORT_TERM}); "
                             "HOUR_2 requires --schedule-time-frame")
    parser.add_argument("--schedule-time-frame", choices=SCHEDULE_TIMEFRAMES,
                        help="Override the polling schedule independently of the trigger timeframe")
    parser.add_argument("--days", type=int)
    add_execution_arguments(parser)

    args = parser.parse_args()
    check_execution_arguments(parser, args)
    short_timeframes = (*SCHEDULE_TIMEFRAMES, HOUR_2)
    if args.short_term and args.short_term not in short_timeframes:
        parser.error(f"--short_term must be one of {', '.join(short_timeframes)}")
    # Completion needs a known candle duration, aligned with the short-term boundaries.
    short, long_ = args.short_term or DEFAULT_SHORT_TERM, args.long_term or DEFAULT_LONG_TERM
    if short == HOUR_2 and not args.schedule_time_frame:
        parser.error("HOUR_2 requires --schedule-time-frame for online execution")
    if long_ not in MINUTES:
        parser.error(f"--long_term must be one of {', '.join(MINUTES)}")
    if MINUTES[long_] < MINUTES[short] or MINUTES[long_] % MINUTES[short]:
        parser.error("--long_term must be a whole multiple of --short_term")
    HMA_PERIOD: int = DEFAULT_HMA_PERIOD if args.hma_period is None else args.hma_period
    # Before authentication: no broker request is made for an invalid configuration.
    try:
        signals.check_period(HMA_PERIOD, "--hma_period", 2)
    except ValueError as error:
        parser.error(str(error))
    try:
        check_completed_history(HMA_PERIOD * 3, "the multiple-hma trigger (3 x --hma_period)",
                                time_frame=short)
    except ValueError as error:
        suggestion = "162" if short == HOUR_2 else "333"
        parser.error(f"{error}; use --hma_period {suggestion} or less")
    check_completed_history(MULTIPLE_HISTORY, "the multiple-hma long-term vote", time_frame=long_)
    network_policies(args)  # Validated before authentication.
    QUANTITY = args.size
    SYMBOL = args.symbol

    SHORT_TERM: str = args.short_term or DEFAULT_SHORT_TERM
    DAYS: int = args.days or DEFAULT_DAYS
    LONG_TERM: str = args.long_term or DEFAULT_LONG_TERM

    from trading_bot.execution.single_position import SinglePositionStrategy, run

    def signal(api, boundary):
        # Only candles completed by this boundary; None skips the cycle (issue #11).
        long_closes = completed_history(api, SYMBOL, LONG_TERM, MULTIPLE_HISTORY, boundary)
        if long_closes is None:
            return None
        short_closes = completed_history(api, SYMBOL, SHORT_TERM, HMA_PERIOD * 3, boundary)
        if short_closes is None:
            return None
        return signals.multiple_hma_signals(long_closes, short_closes, HMA_PERIOD,
                                            diagnostics=args.verbose)

    strategy = SinglePositionStrategy(
        key="multiple-hma", symbol=SYMBOL, size=QUANTITY,
        schedule=timeframe_to_minutes(args.schedule_time_frame or SHORT_TERM),
        signal=signal, target=target,
        probes=(completed_history_probe(LONG_TERM, MULTIPLE_HISTORY),
                completed_history_probe(SHORT_TERM, HMA_PERIOD * 3)),
        candle_timeframes=(LONG_TERM, SHORT_TERM),
        days=DAYS,
        label=f"Multiple-HMA | 13-indicator vote: {LONG_TERM} | HMA({HMA_PERIOD}): {SHORT_TERM}",
        format_signal=lambda value: f"Vote {value[0]} | HMA trigger {value[1]}",
    )
    # Module-level names are resolved at call time, so they remain patch points.
    run(strategy, args,
        connect=lambda **options: create_trading_api(args, symbol=SYMBOL, size=QUANTITY, **options),
        wait=lambda *targets, **options: wait_until_targets(*targets, **options))


if __name__ == "__main__":
    main()
