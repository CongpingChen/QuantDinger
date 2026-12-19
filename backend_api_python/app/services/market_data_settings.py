"""Resolve per-user and per-strategy market-data provider settings."""
from __future__ import annotations

from typing import Any, Optional

from app.data_sources.market_data_context import (
    MarketDataContext,
    MarketDataContextError,
    normalize_context,
    system_context,
)
from app.services.market_data_credentials import (
    MarketDataCredentialError,
    resolve_alpaca_credential,
)
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_MARKET = "USStock"


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _market_data_section(config: Any) -> dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    section = config.get("market_data") or config.get("marketData") or {}
    return section if isinstance(section, dict) else {}


# ----------------------------------------------------------------------
# User default settings
# ----------------------------------------------------------------------


def get_user_market_data_setting(
    user_id: int, market: str = DEFAULT_MARKET
) -> Optional[dict[str, Any]]:
    """Read one user default; missing tables/rows mean "system"."""
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT market, provider, credential_id, feed, adjustment,
                       accept_iex_data_quality, updated_at
                FROM qd_user_market_data_settings
                WHERE user_id = %s AND market = %s
                """,
                (int(user_id), str(market or DEFAULT_MARKET)),
            )
            row = cur.fetchone()
            cur.close()
    except Exception as exc:
        logger.warning(
            "User market-data settings unavailable: %s", type(exc).__name__
        )
        return None
    if not row:
        return None
    data = dict(row)
    return {
        "market": str(data.get("market") or market),
        "provider": str(data.get("provider") or "system"),
        "credentialId": int(data.get("credential_id") or 0),
        "feed": str(data.get("feed") or "iex"),
        "adjustment": str(data.get("adjustment") or "raw"),
        "acknowledgeIexDataQuality": bool(
            data.get("accept_iex_data_quality")
        ),
        "updatedAt": data.get("updated_at"),
    }


def _validate_user_setting(
    user_id: int,
    market: str,
    provider: str,
    credential_id: int,
    feed: str,
    accept_iex_data_quality: bool,
    adjustment: str,
) -> MarketDataContext:
    provider = str(provider or "system").strip().lower()
    if provider == "system":
        return system_context()
    if provider not in {"alpaca", "alpaca_system"}:
        raise MarketDataContextError("marketData.unsupportedProvider")
    if int(credential_id or 0) <= 0:
        raise MarketDataContextError("marketData.credentialRequired")
    if not accept_iex_data_quality:
        raise MarketDataContextError("marketData.iexAcknowledgementRequired")
    if str(feed or "iex").strip().lower() != "iex":
        raise MarketDataContextError("marketData.alpacaSipRequired")
    context = normalize_context(
        MarketDataContext(
            provider=provider,
            user_id=int(user_id or 0),
            credential_id=int(credential_id),
            feed="iex",
            adjustment=str(adjustment or "raw"),
        )
    )
    # Fail at save time if the credential is missing or belongs to another user.
    try:
        resolve_alpaca_credential(int(user_id), int(credential_id))
    except MarketDataCredentialError as exc:
        raise MarketDataContextError(exc.code) from exc
    return context


def save_user_market_data_setting(
    user_id: int,
    *,
    market: str = DEFAULT_MARKET,
    provider: str = "system",
    credential_id: int = 0,
    feed: str = "iex",
    accept_iex_data_quality: bool = False,
    adjustment: str = "raw",
) -> dict[str, Any]:
    """Validate and upsert one user default."""
    market = str(market or DEFAULT_MARKET)
    context = _validate_user_setting(
        user_id,
        market,
        provider,
        int(credential_id or 0),
        feed,
        bool(accept_iex_data_quality),
        adjustment,
    )
    is_alpaca = context.is_alpaca
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            INSERT INTO qd_user_market_data_settings (
                user_id, market, provider, credential_id, feed, adjustment,
                accept_iex_data_quality, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (user_id, market) DO UPDATE SET
                provider = EXCLUDED.provider,
                credential_id = EXCLUDED.credential_id,
                feed = EXCLUDED.feed,
                adjustment = EXCLUDED.adjustment,
                accept_iex_data_quality = EXCLUDED.accept_iex_data_quality,
                updated_at = NOW()
            """,
            (
                int(user_id),
                market,
                context.provider,
                int(context.credential_id if is_alpaca else 0),
                context.feed if is_alpaca else "iex",
                context.adjustment,
                bool(is_alpaca),
            ),
        )
        db.commit()
        cur.close()
    return get_user_market_data_setting(user_id, market) or {
        "market": market,
        "provider": context.provider,
        "credentialId": int(context.credential_id if is_alpaca else 0),
        "feed": context.feed,
        "adjustment": context.adjustment,
        "acknowledgeIexDataQuality": is_alpaca,
    }


def resolve_user_market_data_context(
    user_id: int, market: str = DEFAULT_MARKET
) -> MarketDataContext:
    """Resolve the saved user default; invalid rows fail closed."""
    row = get_user_market_data_setting(user_id, market)
    if not row:
        return system_context()
    provider = str(row.get("provider") or "system").strip().lower()
    if provider in ("", "system"):
        return system_context()
    if provider not in {"alpaca", "alpaca_system"}:
        raise MarketDataContextError("marketData.unsupportedProvider")
    if not row.get("acknowledgeIexDataQuality"):
        raise MarketDataContextError("marketData.iexAcknowledgementRequired")
    return normalize_context(
        MarketDataContext(
            provider=provider,
            user_id=int(user_id or 0),
            credential_id=int(row.get("credentialId") or 0),
            feed=str(row.get("feed") or "iex"),
            adjustment=str(row.get("adjustment") or "raw"),
        )
    )


# ----------------------------------------------------------------------
# Strategy resolution (request/strategy > user default > system)
# ----------------------------------------------------------------------


def resolve_strategy_market_data_context(
    strategy_config: Any, user_id: int, market: str = ""
) -> MarketDataContext:
    """Return the run-scoped provider for one strategy.

    Invalid explicit choices fail closed instead of silently reverting to the
    system provider, because a mid-run source change would alter execution
    prices and backtest parity.
    """
    section = _market_data_section(strategy_config)
    if not section:
        if str(market or "").strip() == DEFAULT_MARKET:
            return resolve_user_market_data_context(user_id, market)
        return system_context()

    provider = str(section.get("provider") or "system").strip().lower()
    if provider in ("", "system"):
        return system_context()
    if provider not in {"alpaca", "alpaca_system"}:
        raise MarketDataContextError("marketData.unsupportedProvider")

    try:
        credential_id = int(
            section.get("credential_id")
            or section.get("credentialId")
            or 0
        )
    except (TypeError, ValueError) as exc:
        raise MarketDataContextError(
            "marketData.credentialRequired"
        ) from exc
    if credential_id <= 0:
        raise MarketDataContextError("marketData.credentialRequired")

    acknowledged = (
        section.get("accept_iex_data_quality")
        or section.get("acceptIexDataQuality")
        or section.get("acknowledgeIexDataQuality")
    )
    if not _truthy(acknowledged):
        raise MarketDataContextError(
            "marketData.iexAcknowledgementRequired"
        )

    feed = str(section.get("feed") or "iex").strip().lower()
    if feed != "iex":
        raise MarketDataContextError("marketData.alpacaSipRequired")

    return normalize_context(
        MarketDataContext(
            provider=provider,
            user_id=int(user_id or 0),
            credential_id=credential_id,
            feed=feed,
            adjustment=str(section.get("adjustment") or "raw"),
        )
    )
