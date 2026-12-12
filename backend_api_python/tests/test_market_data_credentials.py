"""Tenant-scoped Alpaca credential resolution."""

import json

import pytest

from app.services import market_data_credentials as credentials


@pytest.fixture(autouse=True)
def _clear_cache():
    credentials.clear_credential_cache()
    yield
    credentials.clear_credential_cache()


def _row(user_id=1, credential_id=7, config=None):
    return {
        "id": credential_id,
        "user_id": user_id,
        "encrypted_config": "ciphertext",
    }


def _patch_decrypt(monkeypatch, config):
    monkeypatch.setattr(
        credentials,
        "decrypt_credential_blob",
        lambda _value: json.dumps(config),
    )


def test_resolves_owned_credential(monkeypatch):
    _patch_decrypt(
        monkeypatch,
        {"api_key": "PKTESTKEY", "secret_key": "secret", "paper": True},
    )
    credential = credentials.resolve_alpaca_credential(
        1, 7, row_loader=lambda user_id, credential_id: _row()
    )
    assert credential.credential_id == 7
    assert credential.user_id == 1
    assert credential.api_key == "PKTESTKEY"
    assert credential.paper is True


def test_paper_is_inferred_from_key_prefix(monkeypatch):
    _patch_decrypt(
        monkeypatch,
        {"api_key": "PKABCDEF", "secret_key": "secret"},
    )
    credential = credentials.resolve_alpaca_credential(
        1, 7, row_loader=lambda user_id, credential_id: _row()
    )
    assert credential.paper is True


def test_cross_tenant_row_is_rejected(monkeypatch):
    _patch_decrypt(
        monkeypatch,
        {"api_key": "PKABCDEF", "secret_key": "secret"},
    )
    with pytest.raises(credentials.MarketDataCredentialError) as exc:
        credentials.resolve_alpaca_credential(
            1,
            7,
            row_loader=lambda user_id, credential_id: _row(user_id=2),
        )
    assert exc.value.code == "marketData.credentialUnavailable"


def test_missing_credential_is_rejected():
    with pytest.raises(credentials.MarketDataCredentialError) as exc:
        credentials.resolve_alpaca_credential(
            1, 7, row_loader=lambda user_id, credential_id: None
        )
    assert exc.value.code == "marketData.credentialUnavailable"


def test_identity_is_required():
    with pytest.raises(credentials.MarketDataCredentialError) as exc:
        credentials.resolve_alpaca_credential(0, 7, row_loader=lambda *_: None)
    assert exc.value.code == "marketData.credentialRequired"


def test_successful_resolution_is_cached(monkeypatch):
    _patch_decrypt(
        monkeypatch,
        {"api_key": "PKABCDEF", "secret_key": "secret"},
    )
    calls = []

    def loader(user_id, credential_id):
        calls.append((user_id, credential_id))
        return _row()

    first = credentials.resolve_alpaca_credential(1, 7, row_loader=loader)
    second = credentials.resolve_alpaca_credential(1, 7, row_loader=loader)
    assert first == second
    assert calls == [(1, 7)]


def test_clear_cache_forces_reload(monkeypatch):
    _patch_decrypt(
        monkeypatch,
        {"api_key": "PKABCDEF", "secret_key": "secret"},
    )
    calls = []

    def loader(user_id, credential_id):
        calls.append((user_id, credential_id))
        return _row()

    credentials.resolve_alpaca_credential(1, 7, row_loader=loader)
    credentials.clear_credential_cache(1, 7)
    credentials.resolve_alpaca_credential(1, 7, row_loader=loader)
    assert len(calls) == 2


def test_repr_never_exposes_secrets():
    credential = credentials.AlpacaMarketDataCredential(
        credential_id=1,
        user_id=1,
        api_key="PKSECRETKEY",
        secret_key="TOPSECRET",
    )
    text = repr(credential)
    assert "PKSECRETKEY" not in text
    assert "TOPSECRET" not in text
    assert "***" in text
