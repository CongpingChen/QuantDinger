"""Focused contracts for deployment-wide agent notional limits.

Covers the guard added to the paper quick-trade path: a single order may not
exceed ``AGENT_GLOBAL_MAX_ORDER_NOTIONAL`` and a tenant's aggregate open paper
position may not exceed ``AGENT_GLOBAL_MAX_POSITION_NOTIONAL``.
"""
from __future__ import annotations

from contextlib import contextmanager

import pytest

from app.routes.agent_v1 import quick_trade
from app.services.quick_trade import notional_limits
from app.utils import agent_auth


def _token(scopes: str = "R,W,B,N,T") -> dict:
    return {
        "id": 601,
        "user_id": 7,
        "name": "paper-limits-agent",
        "owner_role": "user",
        "scopes": scopes,
        "markets": "*",
        "instruments": "*",
        "paper_only": True,
        "rate_limit_per_min": 100,
        "max_order_notional": 1000000,
        "max_daily_notional": 1000000,
        "status": "active",
        "expires_at": None,
    }


class _Cursor:
    def __init__(self, rows=None):
        self._rows = list(rows or [])
        self._result: list = []

    def execute(self, sql, params=None):
        if "FROM qd_agent_paper_orders" in sql:
            self._result = list(self._rows)
        else:
            self._result = []

    def fetchall(self):
        return self._result

    def fetchone(self):
        return self._result[0] if self._result else None

    def close(self):
        pass


class _Connection:
    def __init__(self, rows=None):
        self.cur = _Cursor(rows)
        self.committed = False
        self.rolled_back = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def _fake_db(rows=None, state=None):
    state = state if state is not None else {}
    conn = _Connection(rows)
    state["conn"] = conn

    @contextmanager
    def factory():
        yield conn

    return factory


def _position_rows(*, symbol: str, net_qty: float, net_cost: float) -> list[dict]:
    return [{
        "market": "USStock",
        "symbol": symbol,
        "net_qty": net_qty,
        "net_cost": net_cost,
    }]


def _post_paper_order(client, body: dict):
    return client.post(
        "/api/agent/v1/quick-trade/orders",
        headers={
            "Authorization": "Bearer qd_agent_PAPERLIMIT123456",
            "Idempotency-Key": "paper-limit-test",
        },
        json=body,
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("AGENT_GLOBAL_MAX_ORDER_NOTIONAL", raising=False)
    monkeypatch.delenv("AGENT_GLOBAL_MAX_POSITION_NOTIONAL", raising=False)
    agent_auth._schema_ready = True
    agent_auth._rate_state.clear()
    monkeypatch.setattr(agent_auth, "_lookup_token", lambda _raw: _token())
    monkeypatch.setattr(agent_auth, "_touch_token_last_used", lambda *_: None)
    monkeypatch.setattr(agent_auth, "_audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_auth, "_reserve_idempotency", lambda *_args: ("new", None))
    monkeypatch.setattr(agent_auth, "_complete_idempotency", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(quick_trade, "record_completed_job", lambda **_kwargs: None)

    @contextmanager
    def no_existing_job():
        yield None

    monkeypatch.setattr(quick_trade, "with_idempotency", lambda _kind: no_existing_job())
    yield
    agent_auth._rate_state.clear()


def test_defaults_are_2000_per_order_and_10000_position():
    assert notional_limits.max_order_notional() == 2000.0
    assert notional_limits.max_position_notional() == 10000.0


def test_env_override_is_honoured(monkeypatch):
    monkeypatch.setenv("AGENT_GLOBAL_MAX_ORDER_NOTIONAL", "500")
    monkeypatch.setenv("AGENT_GLOBAL_MAX_POSITION_NOTIONAL", "1500")
    assert notional_limits.max_order_notional() == 500.0
    assert notional_limits.max_position_notional() == 1500.0


def test_invalid_env_value_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("AGENT_GLOBAL_MAX_ORDER_NOTIONAL", "not-a-number")
    monkeypatch.setenv("AGENT_GLOBAL_MAX_POSITION_NOTIONAL", "-5")
    assert notional_limits.max_order_notional() == 2000.0
    assert notional_limits.max_position_notional() == 10000.0


def test_single_order_over_cap_is_rejected():
    cur = _Cursor()
    allowed, details = notional_limits.check_paper_order(
        cur,
        user_id=7,
        market="USStock",
        symbol="AAPL",
        side="buy",
        qty=21,
        price=100.0,
        price_lookup=lambda _m, _s: 100.0,
    )
    assert allowed is False
    assert details["reason"] == "max_order_notional"
    assert details["scope"] == "global"
    assert details["limit"] == 2000.0
    assert details["estimated_notional"] == 2100.0


def test_single_order_at_cap_is_allowed():
    cur = _Cursor()
    allowed, details = notional_limits.check_paper_order(
        cur,
        user_id=7,
        market="USStock",
        symbol="AAPL",
        side="buy",
        qty=20,
        price=100.0,
        price_lookup=lambda _m, _s: 100.0,
    )
    assert allowed is True
    assert details["projected_position_notional"] == 2000.0


def test_buy_beyond_total_position_cap_is_rejected():
    cur = _Cursor(_position_rows(symbol="AAPL", net_qty=95, net_cost=9500.0))
    allowed, details = notional_limits.check_paper_order(
        cur,
        user_id=7,
        market="USStock",
        symbol="MSFT",
        side="buy",
        qty=6,
        price=100.0,
        price_lookup=lambda _m, _s: 100.0,
    )
    assert allowed is False
    assert details["reason"] == "max_position_notional"
    assert details["current_position_notional"] == 9500.0
    assert details["projected_position_notional"] == 10100.0
    assert details["positions"][0]["symbol"] == "AAPL"


def test_buy_that_exactly_fills_the_position_cap_is_allowed():
    cur = _Cursor(_position_rows(symbol="AAPL", net_qty=95, net_cost=9500.0))
    allowed, details = notional_limits.check_paper_order(
        cur,
        user_id=7,
        market="USStock",
        symbol="MSFT",
        side="buy",
        qty=5,
        price=100.0,
        price_lookup=lambda _m, _s: 100.0,
    )
    assert allowed is True
    assert details["projected_position_notional"] == 10000.0


def test_sell_is_not_blocked_by_position_cap():
    cur = _Cursor(_position_rows(symbol="AAPL", net_qty=95, net_cost=9500.0))
    allowed, details = notional_limits.check_paper_order(
        cur,
        user_id=7,
        market="USStock",
        symbol="AAPL",
        side="sell",
        qty=10,
        price=100.0,
        price_lookup=lambda _m, _s: 100.0,
    )
    assert allowed is True
    assert details["current_position_notional"] == 9500.0


def test_oversized_sell_exit_is_allowed():
    cur = _Cursor(_position_rows(symbol="AAPL", net_qty=100, net_cost=10000.0))
    allowed, details = notional_limits.check_paper_order(
        cur,
        user_id=7,
        market="USStock",
        symbol="AAPL",
        side="sell",
        qty=100,
        price=100.0,
        price_lookup=lambda _m, _s: 100.0,
    )
    assert allowed is True
    assert details["estimated_notional"] == 10000.0


def test_position_value_falls_back_to_cost_basis_without_a_price():
    cur = _Cursor(_position_rows(symbol="AAPL", net_qty=10, net_cost=900.0))
    value, detail = notional_limits.paper_position_value(cur, 7, price_lookup=None)
    assert value == 900.0
    assert detail[0]["price_basis"] == "cost"


def test_route_rejects_oversized_paper_order(client, monkeypatch):
    state: dict = {}
    monkeypatch.setattr(notional_limits, "get_db_connection", _fake_db([], state))
    monkeypatch.setattr(quick_trade, "_last_price", lambda _m, _s: 100.0)
    monkeypatch.setattr(
        quick_trade,
        "_record_paper_order",
        lambda **_kwargs: pytest.fail("rejected order reached the paper ledger"),
    )

    response = _post_paper_order(
        client,
        {"market": "USStock", "symbol": "AAPL", "side": "buy", "qty": 25},
    )

    assert response.status_code == 403
    payload = response.get_json()
    assert payload["details"]["reason"] == "max_order_notional"
    assert payload["details"]["scope"] == "global"


def test_route_rejects_buy_that_breaches_the_position_cap(client, monkeypatch):
    state: dict = {}
    monkeypatch.setattr(
        notional_limits,
        "get_db_connection",
        _fake_db(_position_rows(symbol="AAPL", net_qty=95, net_cost=9500.0), state),
    )
    monkeypatch.setattr(quick_trade, "_last_price", lambda _m, _s: 100.0)
    monkeypatch.setattr(
        quick_trade,
        "_record_paper_order",
        lambda **_kwargs: pytest.fail("rejected order reached the paper ledger"),
    )

    response = _post_paper_order(
        client,
        {"market": "USStock", "symbol": "MSFT", "side": "buy", "qty": 6},
    )

    assert response.status_code == 403
    assert response.get_json()["details"]["reason"] == "max_position_notional"
    assert state["conn"].rolled_back is True


def test_route_records_allowed_paper_order_with_policy(client, monkeypatch):
    state: dict = {}
    monkeypatch.setattr(notional_limits, "get_db_connection", _fake_db([], state))
    monkeypatch.setattr(quick_trade, "_last_price", lambda _m, _s: 100.0)
    recorded: dict = {}

    def fake_record(**kwargs):
        recorded.update(kwargs)
        return {"order_uid": "abc", "status": "filled", "paper": True}

    monkeypatch.setattr(quick_trade, "_record_paper_order", fake_record)

    response = _post_paper_order(
        client,
        {"market": "USStock", "symbol": "AAPL", "side": "buy", "qty": 10},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["message"] == "paper-fill"
    assert payload["data"]["notional_policy"]["max_order_notional"] == 2000.0
    assert payload["data"]["notional_policy"]["max_position_notional"] == 10000.0
    assert recorded["fill_price"] == 100.0
    assert state["conn"].committed is True
