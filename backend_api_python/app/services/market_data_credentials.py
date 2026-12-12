"""Resolve per-user Alpaca credentials for market-data access.

Credentials remain encrypted at rest. This module enforces ownership and keeps
a short-lived in-memory cache so strategy batches do not decrypt on every bar
request. Secrets are never logged and never included in cache keys.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

from app.data_sources.alpaca_market_data import AlpacaMarketDataCredential
from app.utils.credential_crypto import decrypt_credential_blob
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)


class MarketDataCredentialError(Exception):
    """Stable credential error safe to expose through the API contract."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code or "marketData.credentialUnavailable")
        super().__init__(message or self.code)


_CACHE: Dict[Tuple[int, int], Tuple[float, AlpacaMarketDataCredential]] = {}
_CACHE_LOCK = threading.Lock()


def _cache_ttl_seconds() -> float:
    raw = os.getenv("ALPACA_MARKET_DATA_CREDENTIAL_CACHE_TTL_SEC", "60")
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 60.0


def _fetch_credential_row(
    user_id: int, credential_id: int
) -> Optional[Dict[str, Any]]:
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, user_id, encrypted_config
            FROM qd_exchange_credentials
            WHERE id = %s AND user_id = %s AND exchange_id = 'alpaca'
            """,
            (int(credential_id), int(user_id)),
        )
        row = cur.fetchone()
        cur.close()
    return dict(row) if row else None


def resolve_alpaca_credential(
    user_id: int,
    credential_id: int,
    *,
    row_loader=None,
) -> AlpacaMarketDataCredential:
    """Return an owned Alpaca credential or raise a stable error."""
    uid = int(user_id or 0)
    cid = int(credential_id or 0)
    if uid <= 0 or cid <= 0:
        raise MarketDataCredentialError("marketData.credentialRequired")

    ttl = _cache_ttl_seconds()
    now = time.monotonic()
    if ttl > 0:
        with _CACHE_LOCK:
            cached = _CACHE.get((uid, cid))
            if cached is not None and cached[0] > now:
                return cached[1]

    loader = row_loader or _fetch_credential_row
    row = loader(uid, cid)
    if not row:
        raise MarketDataCredentialError("marketData.credentialUnavailable")

    # Defense in depth: a loader must never cross tenant boundaries.
    if int(row.get("user_id") or 0) != uid:
        raise MarketDataCredentialError("marketData.credentialUnavailable")

    try:
        plain = decrypt_credential_blob(row.get("encrypted_config"))
        config = json.loads(plain) if plain else {}
    except Exception as exc:
        logger.warning(
            "Alpaca market-data credential could not be decrypted: %s",
            type(exc).__name__,
        )
        raise MarketDataCredentialError("marketData.credentialUnavailable") from exc

    if not isinstance(config, dict):
        raise MarketDataCredentialError("marketData.credentialUnavailable")

    api_key = str(config.get("api_key") or config.get("apiKey") or "").strip()
    secret_key = str(
        config.get("secret_key") or config.get("secretKey") or ""
    ).strip()
    if not api_key or not secret_key:
        raise MarketDataCredentialError("marketData.credentialUnavailable")

    paper_raw = config.get("paper")
    if paper_raw is None:
        paper = api_key.upper().startswith("PK")
    elif isinstance(paper_raw, bool):
        paper = paper_raw
    else:
        paper = str(paper_raw).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
            "paper",
        )

    credential = AlpacaMarketDataCredential(
        credential_id=cid,
        user_id=uid,
        api_key=api_key,
        secret_key=secret_key,
        paper=paper,
    )
    if ttl > 0:
        with _CACHE_LOCK:
            _CACHE[(uid, cid)] = (now + ttl, credential)
    return credential


def clear_credential_cache(
    user_id: Optional[int] = None,
    credential_id: Optional[int] = None,
) -> None:
    """Drop cached credentials after rotation/deletion or in tests."""
    with _CACHE_LOCK:
        if user_id is None and credential_id is None:
            _CACHE.clear()
            return
        for key in list(_CACHE):
            if user_id is not None and key[0] != int(user_id):
                continue
            if credential_id is not None and key[1] != int(credential_id):
                continue
            _CACHE.pop(key, None)
