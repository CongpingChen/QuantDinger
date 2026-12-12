"""Shared asynchronous runner for Strategy API V2 backtests."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from app.data_sources.market_data_context import (
    MarketDataContext,
    MarketDataContextError,
    normalize_context,
    system_context,
)
from app.services.backtest_execution import (
    default_commission_if_missing,
    default_slippage_if_missing,
)
from app.services.strategy_v2 import StrategyV2BacktestService


_backtest = StrategyV2BacktestService()


def parse_backtest_date(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value)
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"Invalid date: {text}")


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def validate_backtest_market_data(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate backtest provider fields without touching credentials."""
    raw_provider = (
        payload.get("dataProvider")
        or payload.get("data_provider")
        or "system"
    )
    provider = str(raw_provider).strip().lower() or "system"
    if provider == "system":
        return {"provider": "system", "credential_id": 0, "feed": "iex"}
    if provider != "alpaca":
        raise MarketDataContextError("marketData.unsupportedProvider")

    credential_raw = (
        payload.get("dataCredentialId")
        or payload.get("data_credential_id")
    )
    try:
        credential_id = int(credential_raw or 0)
    except (TypeError, ValueError) as exc:
        raise MarketDataContextError(
            "marketData.credentialRequired"
        ) from exc
    if credential_id <= 0:
        raise MarketDataContextError("marketData.credentialRequired")

    if not _truthy(
        payload.get("acknowledgeIexDataQuality")
        or payload.get("acknowledge_iex_data_quality")
    ):
        raise MarketDataContextError(
            "marketData.iexAcknowledgementRequired"
        )

    feed = str(payload.get("dataFeed") or payload.get("data_feed") or "iex").strip().lower()
    if feed != "iex":
        raise MarketDataContextError("marketData.alpacaSipRequired")

    return {
        "provider": "alpaca",
        "credential_id": credential_id,
        "feed": feed,
    }


def build_market_data_context(
    payload: dict[str, Any], user_id: int
) -> MarketDataContext:
    """Build the run-scoped provider context; system stays the default."""
    spec = validate_backtest_market_data(payload)
    if spec["provider"] == "system":
        return system_context()
    return normalize_context(
        MarketDataContext(
            provider="alpaca",
            user_id=int(user_id or 0),
            credential_id=int(spec["credential_id"]),
            feed=spec["feed"],
        )
    )


def run_backtest_job(
    payload: dict[str, Any],
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    *,
    service: StrategyV2BacktestService | None = None,
) -> dict[str, Any]:
    """Run a persisted backtest job for either the human UI or Agent API."""
    code = str(payload.get("code") or "").strip()
    if not code:
        raise ValueError("code is required")

    start_date = parse_backtest_date(payload.get("startDate"))
    end_date = parse_backtest_date(payload.get("endDate"))
    if not start_date or not end_date:
        raise ValueError("start_date and end_date are required (YYYY-MM-DD)")

    params = payload.get("params") or {}
    leverage_enabled = bool(payload.get("leverageEnabled"))
    emitted_progress = False

    def report_progress(event: dict[str, Any]) -> None:
        nonlocal emitted_progress
        emitted_progress = True
        if on_progress:
            on_progress(event)

    user_id = int(payload.get("__user_id") or 1)
    market_data_context = build_market_data_context(payload, user_id)
    run_id, result = (service or _backtest).run(
        user_id=user_id,
        code=code,
        start_date=start_date,
        end_date=end_date.replace(hour=23, minute=59, second=59),
        initial_capital=float(payload.get("initialCapital") or 10_000),
        leverage_enabled=leverage_enabled,
        leverage=float(payload.get("leverage") or 1) if leverage_enabled else 1.0,
        commission=default_commission_if_missing(payload.get("commission")),
        slippage=default_slippage_if_missing(payload.get("slippage")),
        params=params if isinstance(params, dict) else {},
        strategy_id=_positive_int(payload.get("__strategy_id")),
        source_id=_positive_int(payload.get("__source_id")),
        strategy_name=str(payload.get("__strategy_name") or ""),
        instrument_rules_snapshot_id=str(
            payload.get("instrumentRulesSnapshotId") or ""
        ).strip(),
        persist=bool(payload.get("persist", True)),
        on_progress=report_progress if on_progress else None,
        market_data_context=market_data_context,
    )
    if on_progress and not emitted_progress:
        on_progress({"phase": "finalizing", "percent": 95})
    return {**result, "runId": run_id}


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None
