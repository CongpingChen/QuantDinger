"""Per-user default provider precedence and validation."""

from types import SimpleNamespace

import pytest

from app.data_sources.market_data_context import MarketDataContextError
from app.services import market_data_settings as settings
from app.services.market_data_settings import (
    resolve_strategy_market_data_context,
    resolve_user_market_data_context,
)


def _alpaca_row():
    return {
        "market": "USStock",
        "provider": "alpaca",
        "credentialId": 7,
        "feed": "iex",
        "adjustment": "raw",
        "acknowledgeIexDataQuality": True,
    }


def test_strategy_without_section_uses_user_default(monkeypatch):
    monkeypatch.setattr(
        settings, "get_user_market_data_setting", lambda *_a: _alpaca_row()
    )
    context = resolve_strategy_market_data_context({}, 1, market="USStock")
    assert context.provider == "alpaca"
    assert context.credential_id == 7


def test_explicit_strategy_system_overrides_user_default(monkeypatch):
    monkeypatch.setattr(
        settings, "get_user_market_data_setting", lambda *_a: _alpaca_row()
    )
    context = resolve_strategy_market_data_context(
        {"market_data": {"provider": "system"}}, 1, market="USStock"
    )
    assert context.provider == "system"


def test_non_us_market_ignores_user_default(monkeypatch):
    monkeypatch.setattr(
        settings, "get_user_market_data_setting", lambda *_a: _alpaca_row()
    )
    context = resolve_strategy_market_data_context({}, 1, market="Crypto")
    assert context.provider == "system"


def test_user_setting_requires_iex_acknowledgement(monkeypatch):
    row = _alpaca_row()
    row["acknowledgeIexDataQuality"] = False
    monkeypatch.setattr(
        settings, "get_user_market_data_setting", lambda *_a: row
    )
    with pytest.raises(MarketDataContextError) as exc:
        resolve_user_market_data_context(1, "USStock")
    assert exc.value.code == "marketData.iexAcknowledgementRequired"


def test_validate_user_setting_requires_owned_credential(monkeypatch):
    def denied(*_args, **_kwargs):
        from app.services.market_data_credentials import MarketDataCredentialError

        raise MarketDataCredentialError("marketData.credentialUnavailable")

    monkeypatch.setattr(settings, "resolve_alpaca_credential", denied)
    with pytest.raises(MarketDataContextError) as exc:
        settings._validate_user_setting(
            1, "USStock", "alpaca", 7, "iex", True, "raw"
        )
    assert exc.value.code == "marketData.credentialUnavailable"


def test_validate_user_setting_accepts_owned_credential(monkeypatch):
    monkeypatch.setattr(
        settings,
        "resolve_alpaca_credential",
        lambda *_a, **_k: SimpleNamespace(credential_id=7, user_id=1),
    )
    context = settings._validate_user_setting(
        1, "USStock", "alpaca", 7, "iex", True, "raw"
    )
    assert context.provider == "alpaca"
    assert context.credential_id == 7


def test_validate_user_setting_rejects_sip():
    with pytest.raises(MarketDataContextError) as exc:
        settings._validate_user_setting(
            1, "USStock", "alpaca", 7, "sip", True, "raw"
        )
    assert exc.value.code == "marketData.alpacaSipRequired"


def test_validate_user_setting_requires_acknowledgement():
    with pytest.raises(MarketDataContextError) as exc:
        settings._validate_user_setting(
            1, "USStock", "alpaca", 7, "iex", False, "raw"
        )
    assert exc.value.code == "marketData.iexAcknowledgementRequired"
