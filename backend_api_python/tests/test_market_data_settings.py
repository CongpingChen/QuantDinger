"""Strategy-level market-data provider resolution."""

import pytest

from app.data_sources.market_data_context import MarketDataContextError
from app.services.market_data_settings import resolve_strategy_market_data_context


def test_defaults_to_system():
    context = resolve_strategy_market_data_context({}, 1)
    assert context.provider == "system"


def test_resolves_alpaca_strategy_section():
    context = resolve_strategy_market_data_context(
        {
            "market_data": {
                "provider": "alpaca",
                "credential_id": 7,
                "accept_iex_data_quality": True,
            }
        },
        42,
    )
    assert context.provider == "alpaca"
    assert context.user_id == 42
    assert context.credential_id == 7
    assert context.feed == "iex"


def test_requires_credential():
    with pytest.raises(MarketDataContextError) as exc:
        resolve_strategy_market_data_context(
            {"market_data": {"provider": "alpaca", "accept_iex_data_quality": True}},
            1,
        )
    assert exc.value.code == "marketData.credentialRequired"


def test_requires_iex_acknowledgement():
    with pytest.raises(MarketDataContextError) as exc:
        resolve_strategy_market_data_context(
            {"market_data": {"provider": "alpaca", "credential_id": 7}},
            1,
        )
    assert exc.value.code == "marketData.iexAcknowledgementRequired"


def test_rejects_sip_feed():
    with pytest.raises(MarketDataContextError) as exc:
        resolve_strategy_market_data_context(
            {
                "market_data": {
                    "provider": "alpaca",
                    "credential_id": 7,
                    "accept_iex_data_quality": True,
                    "feed": "sip",
                }
            },
            1,
        )
    assert exc.value.code == "marketData.alpacaSipRequired"


def test_rejects_unknown_provider():
    with pytest.raises(MarketDataContextError) as exc:
        resolve_strategy_market_data_context(
            {"market_data": {"provider": "polygon"}}, 1
        )
    assert exc.value.code == "marketData.unsupportedProvider"
