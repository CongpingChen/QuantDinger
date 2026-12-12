"""Provider routing and no-silent-fallback behavior."""

from types import SimpleNamespace

import pytest

from app.data_sources.errors import MarketDataFailure, MarketDataUnavailableError
from app.data_sources.factory import DataSourceFactory
from app.data_sources.market_data_context import MarketDataContext, system_context
from app.services import market_data_provider_router as router_module
from app.services.market_data_credentials import MarketDataCredentialError
from app.services.market_data_provider_router import MarketDataProviderRouter


@pytest.fixture(autouse=True)
def _clear_sources():
    MarketDataProviderRouter.clear_provider_cache()
    yield
    MarketDataProviderRouter.clear_provider_cache()


def _alpaca_context():
    return MarketDataContext(
        provider="alpaca", user_id=1, credential_id=7, feed="iex"
    )


def test_system_context_delegates_to_factory(monkeypatch):
    captured = {}

    def fake_diagnostics(cls, **kwargs):
        captured.update(kwargs)
        return [{"time": 1, "close": 2.0}], None

    monkeypatch.setattr(
        DataSourceFactory,
        "get_kline_with_diagnostics",
        classmethod(fake_diagnostics),
    )
    rows, failure = MarketDataProviderRouter.get_kline_with_diagnostics(
        context=system_context(),
        market="USStock",
        symbol="AAPL",
        timeframe="1D",
        limit=10,
    )
    assert rows == [{"time": 1, "close": 2.0}]
    assert failure is None
    assert captured["market"] == "USStock"


def test_alpaca_context_uses_adapter_without_factory(monkeypatch):
    fake_source = SimpleNamespace(
        get_kline=lambda *args, **kwargs: [{"time": 2, "close": 3.0}],
        get_last_failure=lambda: None,
    )
    monkeypatch.setattr(
        MarketDataProviderRouter,
        "_alpaca_source",
        classmethod(lambda cls, context: fake_source),
    )
    monkeypatch.setattr(
        DataSourceFactory,
        "get_kline_with_diagnostics",
        classmethod(lambda cls, **kwargs: pytest.fail("system path used")),
    )
    rows, failure = MarketDataProviderRouter.get_kline_with_diagnostics(
        context=_alpaca_context(),
        market="USStock",
        symbol="AAPL",
        timeframe="1D",
        limit=10,
    )
    assert rows == [{"time": 2, "close": 3.0}]
    assert failure is None


def test_alpaca_rejects_non_us_markets():
    with pytest.raises(MarketDataUnavailableError) as exc:
        MarketDataProviderRouter.get_kline_with_diagnostics(
            context=_alpaca_context(),
            market="HKStock",
            symbol="0700.HK",
            timeframe="1D",
            limit=10,
        )
    assert exc.value.failure.code == "unsupported_market"


def test_disabled_provider_is_rejected(monkeypatch):
    monkeypatch.setenv("ALPACA_MARKET_DATA_ENABLED", "false")
    with pytest.raises(MarketDataUnavailableError) as exc:
        MarketDataProviderRouter.get_kline_with_diagnostics(
            context=_alpaca_context(),
            market="USStock",
            symbol="AAPL",
            timeframe="1D",
            limit=10,
        )
    assert exc.value.failure.code == "provider_disabled"


def test_credential_error_is_mapped(monkeypatch):
    def denied(*args, **kwargs):
        raise MarketDataCredentialError("marketData.credentialUnavailable")

    monkeypatch.setattr(router_module, "resolve_alpaca_credential", denied)
    with pytest.raises(MarketDataUnavailableError) as exc:
        MarketDataProviderRouter.get_kline_with_diagnostics(
            context=_alpaca_context(),
            market="USStock",
            symbol="AAPL",
            timeframe="1D",
            limit=10,
        )
    assert exc.value.failure.code == "credential_unavailable"


def test_adapter_failure_has_no_cross_provider_fallback(monkeypatch):
    failure = MarketDataFailure(
        code="alpaca_sip_required",
        message="SIP required",
        retryable=False,
    )
    fake_source = SimpleNamespace(
        get_kline=lambda *args, **kwargs: [],
        get_last_failure=lambda: failure,
    )
    monkeypatch.setattr(
        MarketDataProviderRouter,
        "_alpaca_source",
        classmethod(lambda cls, context: fake_source),
    )
    monkeypatch.setattr(
        DataSourceFactory,
        "get_kline_with_diagnostics",
        classmethod(lambda cls, **kwargs: pytest.fail("system fallback used")),
    )
    rows, observed = MarketDataProviderRouter.get_kline_with_diagnostics(
        context=_alpaca_context(),
        market="USStock",
        symbol="AAPL",
        timeframe="1D",
        limit=10,
    )
    assert rows == []
    assert observed is failure


def test_ticker_routing_uses_adapter(monkeypatch):
    fake_source = SimpleNamespace(
        get_ticker=lambda symbol: {"last": 100.0, "symbol": symbol}
    )
    monkeypatch.setattr(
        MarketDataProviderRouter,
        "_alpaca_source",
        classmethod(lambda cls, context: fake_source),
    )
    quote = MarketDataProviderRouter.get_ticker(
        context=_alpaca_context(), market="USStock", symbol="AAPL"
    )
    assert quote["last"] == 100.0
