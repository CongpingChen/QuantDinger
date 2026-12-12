"""Deployment-wide notional limits for agent quick orders.

The per-token ``max_order_notional`` / ``max_daily_notional`` columns only guard
live routing. Paper orders are recorded without that check, so a paper-only
agent could otherwise "buy" an unbounded notional. These helpers add two limits
that apply to every Agent Token and every tenant:

``AGENT_GLOBAL_MAX_ORDER_NOTIONAL`` (default ``2000``)
    Notional (qty * price) allowed on a single buy order.

``AGENT_GLOBAL_MAX_POSITION_NOTIONAL`` (default ``10000``)
    Aggregate open paper-position value allowed for one tenant after the new
    buy order. Sells reduce exposure and are never blocked by either cap.

Notional is expressed in the instrument's quote currency (USD for US stocks).
Prices come from the caller so the module stays free of data-source coupling.
"""
from __future__ import annotations

import math
import os
from typing import Any, Callable

from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)

_EPSILON = 1e-9
_DEFAULT_MAX_ORDER_NOTIONAL = 2000.0
_DEFAULT_MAX_POSITION_NOTIONAL = 10000.0

PriceLookup = Callable[[str, str], float | None]

_POSITION_SQL = """
    SELECT market,
           symbol,
           COALESCE(SUM(CASE WHEN LOWER(side) = 'buy' THEN qty ELSE -qty END), 0) AS net_qty,
           COALESCE(SUM(CASE WHEN LOWER(side) = 'buy' THEN fill_value ELSE -fill_value END), 0) AS net_cost
    FROM qd_agent_paper_orders
    WHERE user_id = %s AND status = 'filled' AND fill_value IS NOT NULL
    GROUP BY market, symbol
"""


def _positive_env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    try:
        value = float(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        logger.warning(f"agent notional limits: {name} is not numeric; using {default}")
        return default
    if not math.isfinite(value) or value <= 0:
        logger.warning(f"agent notional limits: {name} must be positive; using {default}")
        return default
    return value


def max_order_notional() -> float:
    """Deployment-wide cap for a single order's notional."""
    return _positive_env_float("AGENT_GLOBAL_MAX_ORDER_NOTIONAL", _DEFAULT_MAX_ORDER_NOTIONAL)


def max_position_notional() -> float:
    """Deployment-wide cap for a tenant's aggregate open paper position."""
    return _positive_env_float("AGENT_GLOBAL_MAX_POSITION_NOTIONAL", _DEFAULT_MAX_POSITION_NOTIONAL)


def order_notional(qty: float, price: float) -> float:
    """Notional of one order, defensively floored at zero."""
    try:
        value = float(qty) * float(price)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def _last_price(lookup: PriceLookup | None, market: str, symbol: str) -> float:
    if lookup is None:
        return 0.0
    try:
        price = float(lookup(market, symbol) or 0)
    except Exception as exc:  # a data-source hiccup must not bypass other checks
        logger.warning(f"agent notional limits: price lookup failed for {market}/{symbol}: {exc}")
        return 0.0
    return price if math.isfinite(price) and price > 0 else 0.0


def paper_position_value(
    cur: Any,
    user_id: int,
    price_lookup: PriceLookup | None = None,
) -> tuple[float, list[dict]]:
    """Market value of the tenant's open paper longs, from filled paper orders.

    Falls back to average cost when a current price is unavailable so the guard
    stays deterministic instead of silently under-counting exposure.
    """
    cur.execute(_POSITION_SQL, (user_id,))
    rows = cur.fetchall() or []
    total = 0.0
    detail: list[dict] = []
    for row in rows:
        net_qty = float(row.get("net_qty") or 0)
        if net_qty <= 0:
            continue
        market = str(row.get("market") or "")
        symbol = str(row.get("symbol") or "")
        price = _last_price(price_lookup, market, symbol)
        basis = "last"
        if price <= 0:
            net_cost = float(row.get("net_cost") or 0)
            price = (net_cost / net_qty) if net_qty > 0 else 0.0
            basis = "cost"
        value = max(0.0, net_qty * price)
        total += value
        detail.append({
            "market": market,
            "symbol": symbol,
            "net_qty": round(net_qty, 8),
            "price": round(price, 8),
            "price_basis": basis,
            "value": round(value, 2),
        })
    return total, detail


def check_paper_order(
    cur: Any,
    *,
    user_id: int,
    market: str,
    symbol: str,
    side: str,
    qty: float,
    price: float,
    price_lookup: PriceLookup | None = None,
) -> tuple[bool, dict]:
    """Validate one paper order against the deployment-wide notional limits.

    Returns ``(allowed, details)``; ``details["reason"]`` is set on rejection.
    """
    per_order_limit = max_order_notional()
    position_limit = max_position_notional()
    notional = order_notional(qty, price)
    is_buy = str(side).strip().lower() == "buy"
    base = {
        "scope": "global",
        "max_order_notional": per_order_limit,
        "max_position_notional": position_limit,
        "estimated_notional": round(notional, 2),
    }
    # Exits must never be blocked: the caps apply to opening exposure only.
    if is_buy and notional > per_order_limit + _EPSILON:
        return False, {**base, "reason": "max_order_notional", "limit": per_order_limit}

    current_value, positions = paper_position_value(cur, user_id, price_lookup)
    base["current_position_notional"] = round(current_value, 2)
    if not is_buy:
        return True, base

    projected = current_value + notional
    base["projected_position_notional"] = round(projected, 2)
    if projected > position_limit + _EPSILON:
        return False, {
            **base,
            "reason": "max_position_notional",
            "limit": position_limit,
            "positions": positions,
        }
    return True, base


def check_paper_order_for_tenant(
    *,
    user_id: int,
    market: str,
    symbol: str,
    side: str,
    qty: float,
    price: float,
    price_lookup: PriceLookup | None = None,
) -> tuple[bool, dict]:
    """Serialize the position check per tenant and evaluate it.

    The advisory transaction lock keeps two concurrent buys from both passing
    the aggregate position cap.
    """
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), %s)",
                ("agent-paper-notional", int(user_id)),
            )
            allowed, details = check_paper_order(
                cur,
                user_id=user_id,
                market=market,
                symbol=symbol,
                side=side,
                qty=qty,
                price=price,
                price_lookup=price_lookup,
            )
            if allowed:
                db.commit()
            else:
                db.rollback()
            return allowed, details
        finally:
            cur.close()
