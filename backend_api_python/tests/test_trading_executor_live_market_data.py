"""Live price and frame loading honor the selected market-data provider."""

from types import SimpleNamespace

import pandas as pd
import pytest

from app.data_sources.errors import MarketDataFailure, MarketDataUnavailableError
from app.data_sources.market_data_context import MarketDataContext
from app.services import trading_executor as executor_module
from app.services.market_data_provider_router import MarketDataProviderRouter
from app.services.strategy_runtime.timeframes import load_live_frequency_frames
from app.services.trading_executor import TradingExecutor


def _context():
    return MarketDataContext(
        provider="alpaca", user_id=1, credential_id=7, feed="iex"
    )


def _candidates():
    return [
        {
            "market": "USStock",
            "symbol": "AAPL",
            "key": "USStock:AAPL",
            "exchange_id": "alpaca",
            "market_type": "spot",
        }
    ]


def test_live_prices_threads_context_to_provider(monkeypatch):
    captured = {}

    def fake_tickers(cls, **kwargs):
        captured.update(kwargs)
        return {"AAPL": {"last": 100.0}}

    monkeypatch.setattr(
        MarketDataProviderRouter, "get_tickers", classmethod(fake_tickers)
    )
    prices = TradingExecutor._live_prices(
        _candidates(), data_context=_context()
    )
    assert prices == {"USStock:AAPL": 100.0}
    assert captured["context"].provider == "alpaca"
    assert captured["context"].credential_id == 7


def test_live_prices_fail_closed_without_system_fallback(monkeypatch):
    def denied(cls, **kwargs):
        raise MarketDataUnavailableError(
            MarketDataFailure(
                code="credential_unavailable",
                message="credential unavailable",
                retryable=False,
            )
        )

    monkeypatch.setattr(
        MarketDataProviderRouter, "get_tickers", classmethod(denied)
    )
    monkeypatch.setattr(
        executor_module.DataSourceFactory,
        "get_tickers",
        classmethod(lambda cls, *args, **kwargs: pytest.fail("system fallback used")),
    )
    prices = TradingExecutor._live_prices(
        _candidates(), data_context=_context()
    )
    assert prices == {}


def test_execution_account_prices_forwards_context(monkeypatch):
    captured = {}

    def fake_live_prices(candidates, **kwargs):
        captured.update(kwargs)
        return {"USStock:AAPL": 100.0}

    monkeypatch.setattr(
        TradingExecutor, "_live_prices", staticmethod(fake_live_prices)
    )
    prices = TradingExecutor._execution_account_prices(
        _candidates(),
        {"exchange_id": "alpaca"},
        {},
        data_context=_context(),
    )
    assert prices == {"USStock:AAPL": 100.0}
    assert captured["data_context"].provider == "alpaca"


def test_live_frame_loader_forwards_context():
    captured = {}

    class FakeService:
        def fetch_frequency_frames(
            self, candidates, frequencies, start_dates, end_date, *, data_context=None
        ):
            captured["data_context"] = data_context
            frame = pd.DataFrame(
                {"close": [100.0]},
                index=pd.DatetimeIndex(["2026-12-11"]),
            )
            return {"1d": {"USStock:AAPL": frame}}, []

    manifest = SimpleNamespace(
        frequencies=("1d",),
        driving_frequency="1d",
        warmup_bars=0,
        fundamental_dependencies=[],
    )
    context = _context()
    bundles = load_live_frequency_frames(
        service=FakeService(),
        candidates=_candidates(),
        manifest=manifest,
        end_date=pd.Timestamp("2026-12-12").to_pydatetime(),
        data_context=context,
    )
    assert captured["data_context"] is context
    assert "USStock:AAPL" in bundles["1d"]
