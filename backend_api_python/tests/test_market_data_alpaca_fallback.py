"""Alpaca-first market data with system fallback ("alpaca_system")."""

import pytest

from app.data_sources.market_data_context import MarketDataContext
from app.services.market_data_provider_router import MarketDataProviderRouter


def _ctx(provider: str) -> MarketDataContext:
    return MarketDataContext(
        provider=provider,
        user_id=1,
        credential_id=3,
        feed="iex",
        adjustment="split",
    )


class _AlpacaOk:
    def get_kline(self, symbol, timeframe, limit, **kwargs):
        return [{"time": 1, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]

    def get_tickers(self, symbols):
        return {s: {"last": 100.0} for s in symbols}

    def get_ticker(self, symbol):
        return {"last": 100.0}


class _AlpacaEmpty(_AlpacaOk):
    def get_kline(self, symbol, timeframe, limit, **kwargs):
        return []

    def get_tickers(self, symbols):
        return {}

    def get_ticker(self, symbol):
        return {}


class _AlpacaBoom(_AlpacaOk):
    def get_kline(self, symbol, timeframe, limit, **kwargs):
        raise RuntimeError("alpaca down")

    def get_tickers(self, symbols):
        raise RuntimeError("alpaca down")

    def get_ticker(self, symbol):
        raise RuntimeError("alpaca down")


@pytest.fixture(autouse=True)
def _quiet_health(monkeypatch):
    monkeypatch.setattr(MarketDataProviderRouter, "_record", classmethod(lambda cls, *a, **k: None))


def _system_rows(*args, **kwargs):
    return ([{"time": 2, "open": 9, "high": 9, "low": 9, "close": 9, "volume": 9}], None)


def test_alpaca_first_uses_alpaca_when_available(monkeypatch):
    monkeypatch.setattr(MarketDataProviderRouter, "_alpaca_source", classmethod(lambda cls, ctx: _AlpacaOk()))
    called = {"system": 0}

    def _sys(*args, **kwargs):
        called["system"] += 1
        return _system_rows()

    from app.data_sources.factory import DataSourceFactory
    monkeypatch.setattr(DataSourceFactory, "get_kline_with_diagnostics", staticmethod(_sys))
    rows, failure = MarketDataProviderRouter.get_kline_with_diagnostics(
        context=_ctx("alpaca_system"), market="USStock", symbol="AAPL", timeframe="1D", limit=10,
    )
    assert rows and rows[-1]["close"] == 1
    assert failure is None
    assert called["system"] == 0


def test_empty_alpaca_falls_back_to_system(monkeypatch):
    monkeypatch.setattr(MarketDataProviderRouter, "_alpaca_source", classmethod(lambda cls, ctx: _AlpacaEmpty()))
    from app.data_sources.factory import DataSourceFactory
    monkeypatch.setattr(DataSourceFactory, "get_kline_with_diagnostics", staticmethod(_system_rows))
    rows, failure = MarketDataProviderRouter.get_kline_with_diagnostics(
        context=_ctx("alpaca_system"), market="USStock", symbol="AAPL", timeframe="1D", limit=10,
    )
    assert rows and rows[-1]["close"] == 9
    assert failure is None


def test_alpaca_error_falls_back_only_for_fallback_provider(monkeypatch):
    monkeypatch.setattr(MarketDataProviderRouter, "_alpaca_source", classmethod(lambda cls, ctx: _AlpacaBoom()))
    from app.data_sources.factory import DataSourceFactory
    monkeypatch.setattr(DataSourceFactory, "get_kline_with_diagnostics", staticmethod(_system_rows))
    rows, failure = MarketDataProviderRouter.get_kline_with_diagnostics(
        context=_ctx("alpaca_system"), market="USStock", symbol="AAPL", timeframe="1D", limit=10,
    )
    assert rows and rows[-1]["close"] == 9
    with pytest.raises(Exception):
        MarketDataProviderRouter.get_kline_with_diagnostics(
            context=_ctx("alpaca"), market="USStock", symbol="AAPL", timeframe="1D", limit=10,
        )


def test_tickers_fill_missing_symbols_from_system(monkeypatch):
    class _Partial(_AlpacaOk):
        def get_tickers(self, symbols):
            return {"AAPL": {"last": 100.0}}

    monkeypatch.setattr(MarketDataProviderRouter, "_alpaca_source", classmethod(lambda cls, ctx: _Partial()))
    from app.data_sources.factory import DataSourceFactory
    monkeypatch.setattr(
        DataSourceFactory,
        "get_tickers",
        staticmethod(lambda market, symbols, exchange_id=None, market_type=None: {s: {"last": 55.0} for s in symbols}),
    )
    quotes = MarketDataProviderRouter.get_tickers(
        context=_ctx("alpaca_system"), market="USStock", symbols=["AAPL", "TSLA"],
    )
    assert quotes["AAPL"]["last"] == 100.0
    assert quotes["TSLA"]["last"] == 55.0
