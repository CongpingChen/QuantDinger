"""IBKR portfolio reads use a dedicated clientId and release their session."""
from types import SimpleNamespace

import pytest

from app.services.asset_overview import sources
from app.services.live_trading import factory


def _ibkr_read(monkeypatch, *, config=None, raise_inside=False, env=None):
    captured = {}
    client = SimpleNamespace(disconnected=False)

    def disconnect():
        client.disconnected = True

    client.disconnect = disconnect

    def create_client(cfg, **kwargs):
        captured["config"] = dict(cfg)
        captured["kwargs"] = kwargs
        return client

    def stock_rows(obj):
        assert obj is client
        if raise_inside:
            raise RuntimeError("broker read failed")
        return [{"symbol": "AAPL", "quantity": 2}], 1000, "USD", "DU123"

    monkeypatch.setattr(factory, "create_client", create_client)
    monkeypatch.setattr(sources, "stock_rows", stock_rows)
    if env is not None:
        monkeypatch.setenv("IBKR_PORTFOLIO_CLIENT_ID", env)
    else:
        monkeypatch.delenv("IBKR_PORTFOLIO_CLIENT_ID", raising=False)
    cfg = config or {"exchange_id": "ibkr", "ibkr_client_id": 9, "ibkr_port": 4002}
    result = sources.read_connection(1, 1, cfg, "ibkr", True)
    return result, captured, client


def test_ibkr_portfolio_read_uses_dedicated_client_id_and_disconnects(monkeypatch):
    (rows, equity, currency, paper), captured, client = _ibkr_read(monkeypatch)

    assert rows == [{"symbol": "AAPL", "quantity": 2}]
    assert (equity, currency, paper) == (1000, "USD", True)
    assert captured["config"]["ibkr_client_id"] == 12
    assert captured["kwargs"] == {"market_type": "spot", "user_id": 1}
    assert client.disconnected is True


def test_ibkr_portfolio_client_id_honors_env_override(monkeypatch):
    _, captured, client = _ibkr_read(monkeypatch, env="23")

    assert captured["config"]["ibkr_client_id"] == 23
    assert client.disconnected is True


def test_ibkr_portfolio_read_disconnects_when_read_fails(monkeypatch):
    cfg = {"exchange_id": "ibkr", "ibkr_client_id": 9}
    with pytest.raises(RuntimeError, match="broker read failed"):
        _ibkr_read(monkeypatch, config=cfg, raise_inside=True)
    # Confirm the client created for the failed read was released as well.
    released = []
    client = SimpleNamespace(disconnect=lambda: released.append(True))
    monkeypatch.setattr(factory, "create_client", lambda cfg, **kw: client)
    monkeypatch.setattr(sources, "stock_rows", lambda obj: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        sources.read_connection(1, 1, cfg, "ibkr", True)
    assert released == [True]


def test_non_ibkr_connection_config_is_unchanged():
    cfg = {"exchange_id": "alpaca", "ibkr_client_id": 9}
    assert sources._ibkr_read_config(cfg) is cfg
