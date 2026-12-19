"""Whole-share sizing for US equities.

IBKR rejects fractional share orders submitted through the API (error 10243),
so percent/value targets for whole-share markets must resolve to integral
quantities before an order is queued.
"""

import pytest

from app.services.strategy_v2 import OrderIntent
from app.services.trading_executor import TradingExecutor


def _intent(symbol: str, kind: str, value: float) -> OrderIntent:
    return OrderIntent(symbol=symbol, kind=kind, value=value)


def test_target_percent_floors_to_whole_shares_for_us_equity():
    target = TradingExecutor._target_amount(
        _intent("USStock:AAPL", "target_percent", 0.20),
        current=0.0,
        capital=20000.0,
        price=350.34,
        market_type="spot",
        exchange_id="ibkr",
    )
    assert target == 11.0


def test_target_percent_never_rounds_up_past_the_budget():
    target = TradingExecutor._target_amount(
        _intent("USStock:TSLA", "target_percent", 0.064),
        current=0.0,
        capital=20000.0,
        price=360.565,
        market_type="spot",
        exchange_id="ibkr",
    )
    assert target == 3.0
    assert target * 360.565 <= 20000.0 * 0.064 + 1e-9


def test_target_quantity_is_floored_for_us_equity():
    target = TradingExecutor._target_amount(
        _intent("USStock:MSFT", "target_quantity", 7.9),
        current=0.0,
        capital=20000.0,
        price=450.0,
        market_type="spot",
        exchange_id="ibkr",
    )
    assert target == 7.0


def test_fractional_alpaca_us_equity_quantities_are_preserved():
    target = TradingExecutor._target_amount(
        _intent("USStock:MSFT", "target_quantity", 7.9),
        current=0.0,
        capital=20000.0,
        price=450.0,
        market_type="spot",
        exchange_id="alpaca",
    )
    assert target == pytest.approx(7.9)


def test_fractional_quantities_are_preserved_for_crypto():
    target = TradingExecutor._target_amount(
        _intent("Crypto:BTC/USDT@binance:swap", "target_percent", 0.50),
        current=0.0,
        capital=10000.0,
        price=60000.0,
        market_type="swap",
    )
    assert target == pytest.approx(10000.0 * 0.50 / 60000.0)
