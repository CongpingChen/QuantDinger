"""Route strategy market-data requests to the selected provider.

The default provider delegates to DataSourceFactory unchanged. Alpaca requests
are tenant-scoped and never fall back to another provider; a strategy run must
use one data source for its whole lifetime.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from app.data_sources.alpaca_market_data import AlpacaMarketDataSource
from app.data_sources.errors import (
    MarketDataFailure,
    MarketDataUnavailableError,
    classify_market_data_failure,
)
from app.data_sources.factory import DataSourceFactory
from app.data_sources.market_data_context import (
    MarketDataContext,
    MarketDataContextError,
    normalize_context,
)
from app.services.market_data_credentials import (
    MarketDataCredentialError,
    resolve_alpaca_credential,
)
from app.services.market_data_health import get_market_data_health
from app.utils.logger import get_logger

logger = get_logger(__name__)


_CONTEXT_FAILURE_CODES = {
    "marketData.credentialRequired": "credential_required",
    "marketData.credentialUnavailable": "credential_unavailable",
    "marketData.alpacaSipRequired": "alpaca_sip_required",
    "marketData.unsupportedProvider": "unsupported_provider",
    "marketData.unsupportedAdjustment": "unsupported_adjustment",
    "marketData.invalidContext": "invalid_market_context",
}


class MarketDataProviderRouter:
    """Provider-aware facade used by strategy and backtest data loading."""

    _alpaca_sources: Dict[Tuple[int, int], AlpacaMarketDataSource] = {}
    _source_lock = threading.Lock()

    @classmethod
    def get_source(
        cls, context: Optional[MarketDataContext] = None
    ) -> Any:
        ctx = normalize_context(context)
        if not ctx.is_alpaca:
            return DataSourceFactory.get_source("USStock")
        return cls._alpaca_source(ctx)

    @classmethod
    def get_kline(
        cls,
        *,
        context: Optional[MarketDataContext],
        market: str,
        symbol: str,
        timeframe: str,
        limit: int,
        before_time: Optional[int] = None,
        after_time: Optional[int] = None,
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
        closed_only: bool = False,
    ) -> List[Dict[str, Any]]:
        ctx = normalize_context(context)
        if not ctx.is_alpaca:
            return DataSourceFactory.get_kline(
                market=market,
                symbol=symbol,
                timeframe=timeframe,
                limit=limit,
                before_time=before_time,
                after_time=after_time,
                exchange_id=exchange_id,
                market_type=market_type,
                closed_only=closed_only,
            )
        rows, _failure = cls.get_kline_with_diagnostics(
            context=context,
            market=market,
            symbol=symbol,
            timeframe=timeframe,
            limit=limit,
            before_time=before_time,
            after_time=after_time,
            exchange_id=exchange_id,
            market_type=market_type,
            closed_only=closed_only,
        )
        return rows

    @classmethod
    def get_kline_with_diagnostics(
        cls,
        *,
        context: Optional[MarketDataContext],
        market: str,
        symbol: str,
        timeframe: str,
        limit: int,
        before_time: Optional[int] = None,
        after_time: Optional[int] = None,
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
        closed_only: bool = False,
    ) -> Tuple[List[Dict[str, Any]], Optional[MarketDataFailure]]:
        ctx = normalize_context(context)
        if not ctx.is_alpaca:
            return DataSourceFactory.get_kline_with_diagnostics(
                market=market,
                symbol=symbol,
                timeframe=timeframe,
                limit=limit,
                before_time=before_time,
                after_time=after_time,
                exchange_id=exchange_id,
                market_type=market_type,
                closed_only=closed_only,
            )
        cls._require_us_stock(market, symbol=symbol, timeframe=timeframe)
        started = time.monotonic()
        rows: List[Dict[str, Any]] = []
        failure: Optional[MarketDataFailure] = None
        source = None
        try:
            source = cls._alpaca_source(ctx)
            rows = source.get_kline(
                symbol, timeframe, limit, before_time=before_time,
                after_time=after_time,
            )
            if closed_only and rows:
                from app.services.market_schedule import filter_closed_equity_klines

                rows = filter_closed_equity_klines(rows, timeframe, "USStock")
            rows.sort(key=lambda item: item["time"])
        except Exception as exc:  # noqa: BLE001 - fallback decides the outcome
            if not ctx.allows_fallback:
                # Provider failures stay visible unless the operator opted into
                # the alpaca_system fallback chain.
                raise
            failure = classify_market_data_failure(
                str(exc),
                exchange_id="alpaca",
                market_type="spot",
                symbol=symbol,
                timeframe=timeframe,
            )
            rows = []
        if rows:
            cls._record(ctx, success=True, started=started)
            return rows, None

        if not ctx.allows_fallback:
            if source is not None:
                failure = (getattr(source, "get_last_failure", lambda: None)() or failure)
            if failure is None:
                failure = classify_market_data_failure(
                    "Alpaca returned no K-line rows",
                    exchange_id="alpaca",
                    market_type="spot",
                    symbol=symbol,
                    timeframe=timeframe,
                )
            cls._record(
                ctx,
                success=False,
                started=started,
                error=failure.code if failure is not None else "",
            )
            return [], failure

        if source is not None:
            failure = (getattr(source, "get_last_failure", lambda: None)() or failure)
        logger.warning(
            "alpaca kline unavailable for %s %s (%s); falling back to system",
            symbol,
            timeframe,
            (failure.code if failure is not None else "empty"),
        )
        fb_rows, fb_failure = DataSourceFactory.get_kline_with_diagnostics(
            market=market,
            symbol=symbol,
            timeframe=timeframe,
            limit=limit,
            before_time=before_time,
            after_time=after_time,
            exchange_id=exchange_id,
            market_type=market_type,
            closed_only=closed_only,
        )
        if fb_rows:
            cls._record(ctx, success=True, started=started, error="fallback_system")
            return fb_rows, None
        failure = fb_failure or failure
        if failure is None:
            failure = classify_market_data_failure(
                "Alpaca returned no K-line rows",
                exchange_id="alpaca",
                market_type="spot",
                symbol=symbol,
                timeframe=timeframe,
            )
        cls._record(
            ctx,
            success=False,
            started=started,
            error=failure.code if failure is not None else "",
        )
        return [], failure

    @classmethod
    def get_ticker(
        cls,
        *,
        context: Optional[MarketDataContext],
        market: str,
        symbol: str,
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        ctx = normalize_context(context)
        if not ctx.is_alpaca:
            return DataSourceFactory.get_ticker(
                market,
                symbol,
                exchange_id=exchange_id,
                market_type=market_type,
            )
        cls._require_us_stock(market, symbol=symbol)
        started = time.monotonic()
        try:
            quote = cls._alpaca_source(ctx).get_ticker(symbol)
        except Exception as exc:
            if not ctx.allows_fallback:
                cls._record(ctx, success=False, started=started, error=type(exc).__name__)
                raise
            logger.warning("alpaca ticker failed for %s (%s); falling back to system", symbol, type(exc).__name__)
            quote = {}
        if not (quote or {}).get("last") and ctx.allows_fallback:
            quote = DataSourceFactory.get_ticker(
                market,
                symbol,
                exchange_id=exchange_id,
                market_type=market_type,
            )
            cls._record(ctx, success=bool(quote.get("last")), started=started, error="fallback_system")
            return quote
        cls._record(ctx, success=bool((quote or {}).get("last")), started=started)
        return quote

    @classmethod
    def get_tickers(
        cls,
        *,
        context: Optional[MarketDataContext],
        market: str,
        symbols: List[str],
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
    ) -> Dict[str, Dict[str, Any]]:
        ctx = normalize_context(context)
        if not ctx.is_alpaca:
            return DataSourceFactory.get_tickers(
                market,
                symbols,
                exchange_id=exchange_id,
                market_type=market_type,
            )
        cls._require_us_stock(market, symbol=",".join(symbols[:5]))
        started = time.monotonic()
        try:
            quotes = cls._alpaca_source(ctx).get_tickers(symbols)
        except Exception as exc:
            if not ctx.allows_fallback:
                cls._record(ctx, success=False, started=started, error=type(exc).__name__)
                raise
            logger.warning(
                "alpaca tickers failed for %d symbols (%s); falling back to system",
                len(symbols),
                type(exc).__name__,
            )
            quotes = {}
        quotes = dict(quotes or {})
        used_fallback = False
        if ctx.allows_fallback:
            missing = [s for s in symbols if not (quotes.get(s) or {}).get("last")]
            if missing:
                fallback = DataSourceFactory.get_tickers(
                    market,
                    missing,
                    exchange_id=exchange_id,
                    market_type=market_type,
                )
                quotes.update(fallback or {})
                used_fallback = True
        cls._record(
            ctx,
            success=any(bool(item.get("last")) for item in quotes.values()),
            started=started,
            error="fallback_system" if used_fallback else "",
        )
        return quotes

    @classmethod
    def clear_provider_cache(cls) -> None:
        with cls._source_lock:
            cls._alpaca_sources.clear()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @classmethod
    def _alpaca_source(cls, context: MarketDataContext) -> AlpacaMarketDataSource:
        if not cls._alpaca_enabled():
            raise MarketDataUnavailableError(
                MarketDataFailure(
                    code="provider_disabled",
                    message="Alpaca market data is disabled by configuration.",
                    exchange_id="alpaca",
                    market_type="spot",
                    retryable=False,
                )
            )
        key = (int(context.user_id), int(context.credential_id))
        with cls._source_lock:
            source = cls._alpaca_sources.get(key)
            if source is not None:
                return source
        try:
            credential = resolve_alpaca_credential(
                context.user_id, context.credential_id
            )
        except MarketDataCredentialError as exc:
            raise MarketDataUnavailableError(
                cls._context_failure(exc.code, context, "")
            ) from exc
        source = AlpacaMarketDataSource(credential, context=context)
        with cls._source_lock:
            cls._alpaca_sources.setdefault(key, source)
            return cls._alpaca_sources[key]

    @staticmethod
    def _alpaca_enabled() -> bool:
        import os

        raw = os.getenv("ALPACA_MARKET_DATA_ENABLED", "true")
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _record(
        context: MarketDataContext,
        *,
        success: bool,
        started: float,
        error: str = "",
    ) -> None:
        get_market_data_health().record(
            "alpaca",
            context.credential_id,
            success=success,
            latency_ms=(time.monotonic() - started) * 1000.0,
            error=error,
        )

    @staticmethod
    def _require_us_stock(
        market: str, *, symbol: str = "", timeframe: str = ""
    ) -> None:
        normalized = DataSourceFactory.normalize_market(market or "")
        if normalized != "USStock":
            raise MarketDataUnavailableError(
                MarketDataFailure(
                    code="unsupported_market",
                    message="Alpaca market data only supports US equities.",
                    symbol=symbol,
                    timeframe=timeframe,
                    retryable=False,
                )
            )

    @staticmethod
    def _context_failure(
        code: str, context: MarketDataContext, symbol: str
    ) -> MarketDataFailure:
        return MarketDataFailure(
            code=_CONTEXT_FAILURE_CODES.get(code, "credential_unavailable"),
            message=str(code or "marketData.credentialUnavailable"),
            exchange_id="alpaca",
            market_type="spot",
            symbol=symbol,
            retryable=False,
        )
