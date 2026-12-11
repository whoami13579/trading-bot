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
"""

from trading_bot.config.trading_config import (
    add_execution_arguments,
    add_trading_arguments,
    check_execution_arguments,
    create_trading_api,
    network_policies,
)
from trading_bot.strategies.indicators import completed_history
from trading_bot.strategies import signals
from trading_bot.utils.colors import colors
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
    parser.add_argument("--long_period", type=int)
    parser.add_argument("--short_period", type=int)
    parser.add_argument("--hma_period", type=int)
    parser.add_argument("--days", type=int)
    parser.add_argument("--time_frame", type=str)
    add_execution_arguments(parser)

    args = parser.parse_args()
    check_execution_arguments(parser, args)
    if args.time_frame and args.time_frame not in SCHEDULE_TIMEFRAMES:
        parser.error(f"--time_frame must be one of {', '.join(SCHEDULE_TIMEFRAMES)}")
    network_policies(args)  # Validated before authentication.
    QUANTITY = args.size
    SYMBOL = args.symbol

    HMA_PERIOD: int = args.hma_period or DEFAULT_HMA_PERIOD
    DAYS: int = args.days or DEFAULT_DAYS
    LONG_PERIOD: int = args.long_period or DEFAULT_LONG_PERIOD
    SHORT_PERIOD: int = args.short_period or DEFAULT_SHORT_PERIOD
    TIME_FRAME: str = args.time_frame or DEFAULT_TIME_FRAME

    HISTORY: int = signals.ema_hma_history(LONG_PERIOD, HMA_PERIOD)

    from trading_bot.execution.single_position import SinglePositionStrategy, run

    def signal(api, boundary):
        # Only candles completed by this boundary; None skips the cycle (issue #11).
        closes = completed_history(api, SYMBOL, TIME_FRAME, HISTORY, boundary)
        if closes is None:
            return None
        ema_result, hma_result = signals.ema_hma_signals(closes, LONG_PERIOD, SHORT_PERIOD, HMA_PERIOD)
        print(f"{colors.YELLOW}ema_result: {ema_result}{colors.ENDC}")
        print(f"{colors.YELLOW}hma_result: {hma_result}{colors.ENDC}")
        return ema_result, hma_result

    strategy = SinglePositionStrategy(
        key="ema-hma", symbol=SYMBOL, size=QUANTITY,
        schedule=timeframe_to_minutes(TIME_FRAME),
        signal=signal, target=target,
        probes=((TIME_FRAME, HISTORY + 1),),  # The signal's single history read.
        days=DAYS,
    )
    # Module-level names are resolved at call time, so they remain patch points.
    run(strategy, args,
        connect=lambda **options: create_trading_api(args, symbol=SYMBOL, size=QUANTITY, **options),
        wait=lambda *targets, **options: wait_until_targets(*targets, **options))


if __name__ == "__main__":
    main()
