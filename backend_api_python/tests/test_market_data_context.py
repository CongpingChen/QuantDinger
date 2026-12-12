"""Provider context validation for strategy-scoped market data."""

import pytest

from app.data_sources.market_data_context import (
    MarketDataContext,
    MarketDataContextError,
    normalize_context,
    system_context,
)


def test_none_keeps_system_provider():
    context = normalize_context(None)
    assert context == system_context()
    assert context.cache_suffix() == "system"
    assert context.public_metadata()["volumeScope"] == "consolidated"


def test_mapping_is_normalized():
    context = normalize_context({
        "provider": "alpaca",
        "userId": 7,
        "credentialId": 9,
        "feed": "IEX",
        "adjustment": "raw",
    })
    assert context.provider == "alpaca"
    assert context.user_id == 7
    assert context.credential_id == 9
    assert context.feed == "iex"
    assert context.cache_suffix() == "alpaca:9:iex:raw"


def test_alpaca_requires_tenant_identity():
    with pytest.raises(MarketDataContextError) as exc:
        normalize_context({"provider": "alpaca", "feed": "iex"})
    assert exc.value.code == "marketData.credentialRequired"


def test_sip_is_rejected_without_subscription():
    with pytest.raises(MarketDataContextError) as exc:
        normalize_context(
            MarketDataContext(
                provider="alpaca",
                user_id=1,
                credential_id=2,
                feed="sip",
            )
        )
    assert exc.value.code == "marketData.alpacaSipRequired"


def test_unknown_provider_is_rejected():
    with pytest.raises(MarketDataContextError) as exc:
        normalize_context({"provider": "polygon"})
    assert exc.value.code == "marketData.unsupportedProvider"


def test_unknown_adjustment_is_rejected():
    with pytest.raises(MarketDataContextError) as exc:
        normalize_context({
            "provider": "alpaca",
            "user_id": 1,
            "credential_id": 2,
            "adjustment": "none",
        })
    assert exc.value.code == "marketData.unsupportedAdjustment"


def test_alpaca_public_metadata_marks_iex_volume():
    context = normalize_context({
        "provider": "alpaca",
        "user_id": 1,
        "credential_id": 2,
    })
    metadata = context.public_metadata()
    assert metadata["provider"] == "alpaca"
    assert metadata["feed"] == "iex"
    assert metadata["volumeScope"] == "iex"
    assert metadata["consolidated"] is False
    assert "volume" in metadata["warning"].lower()
