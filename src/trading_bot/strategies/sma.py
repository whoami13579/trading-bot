"""sma: SMA 9 / SMA 21 crossover of one-minute ask opens.

Online execution is the shared single-position engine
(``trading_bot.execution.single_position``). This module supplies the signal input
(the newest 21 broker candles' ask opens, unchanged) and the pure decision shared
with the backtest (``signals.reversal_target`` over ``signals.sma_side``).

The decision is stop-and-reverse: BUY while SMA(fast) is above SMA(slow), SELL
while below. The strategy declares the engine's ``STOP_AND_REVERSE`` policy
(issue #10): a reversal closes the owned position by its deal ID, waits for the
broker to confirm the closure, then opens the other side. No opposite order is
ever sent over an open position.
"""

import argparse

from trading_bot.config.trading_config import (
    add_execution_arguments,
    add_trading_arguments,
    check_execution_arguments,
    create_trading_api,
    network_policies,
)
from trading_bot.strategies.indicators import calculate_sma as calculate_sma
from trading_bot.strategies.signals import (
    POLLING_TIME_FRAME,
    SMA_FAST_PERIOD,
    SMA_SLOW_PERIOD,
    reversal_target,
    sma_side,
)
from trading_bot.utils.scheduler import timeframe_to_minutes, wait_until_targets

# Configuration Constants
SYMBOL = "EURUSD"
FAST_PERIOD = SMA_FAST_PERIOD
SLOW_PERIOD = SMA_SLOW_PERIOD
QUANTITY = 100


def target(prices, position):
    """The backtest rule: the side of SMA(fast) against SMA(slow); equal values hold."""
    from trading_bot.execution.single_position import HOLD

    return reversal_target(sma_side(prices, FAST_PERIOD, SLOW_PERIOD), position) or HOLD


def main():
    parser = argparse.ArgumentParser()
    add_trading_arguments(parser)
    add_execution_arguments(parser)
    args = parser.parse_args()
    check_execution_arguments(parser, args)
    network_policies(args)  # Validated before authentication.
    symbol, size = args.symbol, args.size

    from trading_bot.execution.single_position import HOLD, STOP_AND_REVERSE, SinglePositionStrategy, run
    from trading_bot.utils.candles import newest_opens

    def signal(api, boundary):
        history, _ = api.getHistoricalPrices(symbol, POLLING_TIME_FRAME, SLOW_PERIOD)
        prices = newest_opens(history, SLOW_PERIOD)
        if prices is None:
            return None
        return sma_side(prices, FAST_PERIOD, SLOW_PERIOD, diagnostics=args.verbose) or HOLD

    strategy = SinglePositionStrategy(
        key="sma", symbol=symbol, size=size,
        reversal=STOP_AND_REVERSE,
        schedule=timeframe_to_minutes(POLLING_TIME_FRAME),
        signal=signal, target=lambda side, position: side,
        probes=((POLLING_TIME_FRAME, SLOW_PERIOD),),
        candle_timeframes=(POLLING_TIME_FRAME,),
        label=f"SMA({FAST_PERIOD}/{SLOW_PERIOD}) | {POLLING_TIME_FRAME}",
    )
    # Module-level names are resolved at call time, so they remain patch points.
    run(strategy, args,
        connect=lambda **options: create_trading_api(args, symbol=symbol, size=size, **options),
        wait=lambda *targets, **options: wait_until_targets(*targets, **options))


if __name__ == "__main__":
    main()
