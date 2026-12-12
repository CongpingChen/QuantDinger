"""Alpaca IEX market-data adapter for US equity strategies.

Only the IEX feed is supported. IEX is a single venue: its volume is not
consolidated market volume and must be labelled as such in strategy results.
"""
from __future__ import annotations

import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

import pandas as pd

from app.data_sources.alpaca_rate_limit import get_alpaca_rate_limiter
from app.data_sources.base import BaseDataSource
from app.data_sources.errors import MarketDataFailure, classify_market_data_failure
from app.data_sources.market_data_context import MarketDataContext
from app.utils.logger import get_logger

logger = get_logger(__name__)


TIMEFRAME_ALIASES = {
    "1h": "1H",
    "1hour": "1H",
    "60m": "1H",
    "4h": "4H",
    "1d": "1D",
    "1day": "1D",
    "d": "1D",
    "1w": "1W",
    "1wk": "1W",
    "w": "1W",
    "1mo": "1M",
    "1month": "1M",
    "m": "1M",
}

TIMEFRAME_SECONDS = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1H": 3600,
    "4H": 14400,
    "1D": 86400,
    "1W": 604800,
    "1M": 2592000,
}

INTRADAY_TIMEFRAMES = frozenset(
    {"1m", "3m", "5m", "15m", "30m", "1H", "4H"}
)


class AlpacaMarketDataError(RuntimeError):
    """Base error for the Alpaca market-data adapter."""


class AlpacaProviderBlocked(AlpacaMarketDataError):
    """Raised while a credential is in a shared backoff window."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class AlpacaMarketDataCredential:
    """Decrypted Alpaca credential scoped to one user."""

    credential_id: int
    user_id: int
    api_key: str
    secret_key: str
    paper: bool = True

    def __repr__(self) -> str:  # never expose secrets through repr/logging
        return (
            "AlpacaMarketDataCredential("
            f"credential_id={self.credential_id}, user_id={self.user_id}, "
            f"paper={self.paper}, api_key=***, secret_key=***)"
        )

    __str__ = __repr__


class AlpacaMarketDataSource(BaseDataSource):
    """Fetch US equity bars/quotes from Alpaca's IEX feed."""

    name = "USStock/alpaca"

    _modules: Optional[Dict[str, Any]] = None
    _modules_lock = threading.Lock()
    _calendar_instance: Any = None
    _calendar_lock = threading.Lock()

    _throttle_lock = threading.Lock()
    _next_request_at: Dict[int, float] = {}
    _blocked_until: Dict[int, float] = {}

    def __init__(
        self,
        credential: AlpacaMarketDataCredential,
        *,
        context: Optional[MarketDataContext] = None,
        client_factory: Optional[Callable[[AlpacaMarketDataCredential], Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        if not credential.api_key or not credential.secret_key:
            raise ValueError("Alpaca market data requires api_key and secret_key")
        self.credential = credential
        self.context = context or MarketDataContext(
            provider="alpaca",
            user_id=credential.user_id,
            credential_id=credential.credential_id,
            feed="iex",
        )
        self._client_factory = client_factory
        self._client: Any = None
        self._client_lock = threading.Lock()
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._last_failure: Optional[MarketDataFailure] = None

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def get_kline(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        before_time: Optional[int] = None,
        after_time: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        normalized_symbol = str(symbol or "").strip().upper()
        normalized_timeframe = self._normalize_timeframe(timeframe)
        if not normalized_symbol:
            return []
        if not normalized_timeframe:
            self._last_failure = MarketDataFailure(
                code="unsupported_timeframe",
                message="Alpaca does not provide the requested timeframe.",
                symbol=normalized_symbol,
                timeframe=str(timeframe or ""),
                retryable=False,
            )
            return []
        try:
            start, end = self._window(
                normalized_timeframe, int(limit or 0), before_time, after_time
            )
            if end <= start:
                return []
            bars = self._fetch_bars(
                normalized_symbol, normalized_timeframe, start, end
            )
            rows = self._rows_from_bars(normalized_timeframe, bars)
            if limit and int(limit) > 0:
                rows = rows[-int(limit):]
            self._last_failure = None
            return rows
        except AlpacaProviderBlocked as exc:
            self._set_failure(exc, normalized_symbol, normalized_timeframe)
            return []
        except Exception as exc:
            self._set_failure(exc, normalized_symbol, normalized_timeframe)
            return []

    def get_ticker(self, symbol: str) -> Dict[str, Any]:
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            return {"last": 0, "symbol": ""}
        return self.get_tickers([normalized_symbol]).get(
            normalized_symbol, {"last": 0, "symbol": normalized_symbol}
        )

    def get_tickers(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        normalized = list(dict.fromkeys(
            str(item or "").strip().upper()
            for item in (symbols or [])
            if str(item or "").strip()
        ))
        if not normalized:
            return {}
        try:
            trades, quotes = self._fetch_latest(normalized)
            output: Dict[str, Dict[str, Any]] = {}
            for item in normalized:
                output[item] = self._ticker_payload(
                    item, trades.get(item), quotes.get(item)
                )
            self._last_failure = None
            return output
        except AlpacaProviderBlocked as exc:
            self._set_failure(exc, ",".join(normalized[:5]), "")
        except Exception as exc:
            self._set_failure(exc, ",".join(normalized[:5]), "")
        return {
            item: {"last": 0, "symbol": item}
            for item in normalized
        }

    def get_last_failure(self) -> Optional[MarketDataFailure]:
        return self._last_failure

    # ------------------------------------------------------------------
    # Client and modules
    # ------------------------------------------------------------------

    @classmethod
    def _ensure_modules(cls) -> Dict[str, Any]:
        if cls._modules is not None:
            return cls._modules
        with cls._modules_lock:
            if cls._modules is not None:
                return cls._modules
            from alpaca.data.enums import Adjustment, DataFeed
            from alpaca.data.historical import StockHistoricalDataClient
            from alpaca.data.requests import (
                StockBarsRequest,
                StockLatestQuoteRequest,
                StockLatestTradeRequest,
            )
            from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

            cls._modules = {
                "Adjustment": Adjustment,
                "DataFeed": DataFeed,
                "StockHistoricalDataClient": StockHistoricalDataClient,
                "StockBarsRequest": StockBarsRequest,
                "StockLatestQuoteRequest": StockLatestQuoteRequest,
                "StockLatestTradeRequest": StockLatestTradeRequest,
                "TimeFrame": TimeFrame,
                "TimeFrameUnit": TimeFrameUnit,
            }
            return cls._modules

    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            if self._client_factory is not None:
                self._client = self._client_factory(self.credential)
            else:
                modules = self._ensure_modules()
                self._client = modules["StockHistoricalDataClient"](
                    self.credential.api_key,
                    self.credential.secret_key,
                )
            return self._client

    @classmethod
    def _calendar(cls) -> Any:
        if cls._calendar_instance is not None:
            return cls._calendar_instance
        with cls._calendar_lock:
            if cls._calendar_instance is None:
                import exchange_calendars as exchange_calendars

                cls._calendar_instance = exchange_calendars.get_calendar("XNYS")
            return cls._calendar_instance

    # ------------------------------------------------------------------
    # Request throttling and failure state
    # ------------------------------------------------------------------

    @staticmethod
    def _max_requests_per_min() -> int:
        try:
            return max(1, int(os.getenv("ALPACA_MARKET_DATA_MAX_REQUESTS_PER_MIN", "150")))
        except (TypeError, ValueError):
            return 150

    @classmethod
    def _min_interval(cls) -> float:
        raw = os.getenv("ALPACA_MARKET_DATA_MIN_INTERVAL_SEC")
        if raw is not None and str(raw).strip():
            try:
                return max(0.0, float(raw))
            except (TypeError, ValueError):
                pass
        return 60.0 / cls._max_requests_per_min()

    def _throttle(self) -> None:
        key = int(self.credential.credential_id or 0)
        interval = self._min_interval()
        with self._throttle_lock:
            now = time.monotonic()
            blocked = self._blocked_until.get(key, 0.0)
            if now < blocked:
                raise AlpacaProviderBlocked("marketData.rateLimited")
            wait = max(0.0, self._next_request_at.get(key, 0.0) - now)
            self._next_request_at[key] = max(now, self._next_request_at.get(key, 0.0)) + interval
        if wait > 0:
            time.sleep(wait)
        limit = self._max_requests_per_min()
        try:
            timeout = float(
                os.getenv("ALPACA_MARKET_DATA_RATE_LIMIT_TIMEOUT_SEC", "5")
            )
        except (TypeError, ValueError):
            timeout = 5.0
        if not get_alpaca_rate_limiter().acquire(
            str(key),
            rate_per_sec=limit / 60.0,
            burst=max(1, limit // 4),
            timeout_sec=timeout,
        ):
            raise AlpacaProviderBlocked("marketData.rateLimited")

    def _set_failure(
        self, exc: Exception, symbol: str, timeframe: str
    ) -> None:
        detail = str(exc or "")
        lowered = detail.lower()
        key = int(self.credential.credential_id or 0)
        if "subscription does not permit" in lowered or "sip" in lowered:
            code = "alpaca_sip_required"
            message = (
                "Alpaca SIP market data requires a paid subscription; "
                "only IEX is available."
            )
            self._blocked_until[key] = time.monotonic() + 300.0
            failure = MarketDataFailure(
                code=code,
                message=message,
                technical_detail=detail[:500],
                symbol=symbol,
                timeframe=timeframe,
                retryable=False,
            )
        else:
            failure = classify_market_data_failure(
                detail or "Alpaca returned no market data",
                exchange_id="alpaca",
                market_type="spot",
                symbol=symbol,
                timeframe=timeframe,
            )
            if "429" in lowered or "rate limit" in lowered:
                self._blocked_until[key] = time.monotonic() + 60.0
        self._last_failure = failure

    # ------------------------------------------------------------------
    # Bars
    # ------------------------------------------------------------------

    def _fetch_bars(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> List[Any]:
        modules = self._ensure_modules()
        client = self._ensure_client()
        self._throttle()
        request = modules["StockBarsRequest"](
            symbol_or_symbols=symbol,
            timeframe=self._timeframe(timeframe),
            start=start,
            end=end,
            feed=modules["DataFeed"].IEX,
            adjustment=modules["Adjustment"](self.context.adjustment),
        )
        result = client.get_stock_bars(request)
        data = getattr(result, "data", None)
        if data is None and isinstance(result, dict):
            data = result
        if not isinstance(data, dict):
            return []
        bars = data.get(symbol)
        if bars is None:
            bars = data.get(symbol.upper())
        return list(bars or [])

    def _rows_from_bars(
        self, timeframe: str, bars: Iterable[Any]
    ) -> List[Dict[str, Any]]:
        seconds = TIMEFRAME_SECONDS.get(timeframe, 86400)
        calendar = self._calendar()
        by_time: Dict[int, Dict[str, Any]] = {}
        for bar in bars:
            stamp = self._bar_stamp(bar)
            if stamp is None:
                continue
            if seconds < 86400 and not self._in_regular_session(
                stamp, calendar
            ):
                continue
            label = self._label_time(timeframe, stamp, calendar)
            try:
                row = self.format_kline(
                    timestamp=int(label.timestamp()),
                    open_price=float(bar.open),
                    high=float(bar.high),
                    low=float(bar.low),
                    close=float(bar.close),
                    volume=float(getattr(bar, "volume", 0) or 0),
                )
            except (AttributeError, TypeError, ValueError):
                continue
            by_time[int(row["time"])] = row
        return [by_time[key] for key in sorted(by_time)]

    @staticmethod
    def _bar_stamp(bar: Any) -> Optional[datetime]:
        value = getattr(bar, "timestamp", None)
        if value is None:
            return None
        try:
            stamp = pd.Timestamp(value)
        except Exception:
            return None
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
        return stamp.tz_convert("UTC").to_pydatetime()

    @staticmethod
    def _in_regular_session(stamp: datetime, calendar: Any) -> bool:
        day = pd.Timestamp(stamp.date())
        try:
            if not calendar.is_session(day):
                return False
            opens = calendar.session_open(day).to_pydatetime()
            closes = calendar.session_close(day).to_pydatetime()
        except Exception:
            return False
        return opens <= stamp < closes

    @staticmethod
    def _label_time(timeframe: str, stamp: datetime, calendar: Any) -> datetime:
        day = pd.Timestamp(stamp.date())
        if timeframe == "1D":
            try:
                if calendar.is_session(day):
                    return calendar.session_open(day).to_pydatetime()
            except Exception:
                pass
            return stamp
        if timeframe == "1W":
            monday = day - pd.Timedelta(days=day.weekday())
            return (
                pd.Timestamp(monday)
                .tz_localize("America/New_York")
                .tz_convert("UTC")
                .to_pydatetime()
            )
        if timeframe == "1M":
            first = day.replace(day=1)
            return (
                pd.Timestamp(first)
                .tz_localize("America/New_York")
                .tz_convert("UTC")
                .to_pydatetime()
            )
        return stamp

    def _timeframe(self, timeframe: str) -> Any:
        modules = self._ensure_modules()
        TimeFrame = modules["TimeFrame"]
        unit = modules["TimeFrameUnit"]
        presets = {
            "1m": TimeFrame.Minute,
            "1H": TimeFrame.Hour,
            "1D": TimeFrame.Day,
            "1W": TimeFrame.Week,
            "1M": TimeFrame.Month,
        }
        if timeframe in presets:
            return presets[timeframe]
        mapping = {
            "3m": (3, unit.Minute),
            "5m": (5, unit.Minute),
            "15m": (15, unit.Minute),
            "30m": (30, unit.Minute),
            "4H": (4, unit.Hour),
        }
        amount, frame_unit = mapping.get(timeframe, (1, unit.Day))
        if amount == 1:
            return TimeFrame.Day
        return TimeFrame(amount, frame_unit)

    def _window(
        self,
        timeframe: str,
        limit: int,
        before_time: Optional[int],
        after_time: Optional[int],
    ) -> tuple[datetime, datetime]:
        end = (
            self._from_epoch(before_time)
            if before_time
            else self._now_fn()
        )
        days = self._estimate_days(timeframe, limit)
        start = end - timedelta(days=days)
        if after_time:
            start = max(start, self._from_epoch(after_time))
        return start, end

    @staticmethod
    def _estimate_days(timeframe: str, limit: int) -> int:
        effective = max(1, int(limit or 300))
        seconds = TIMEFRAME_SECONDS.get(timeframe, 86400)
        if seconds < 86400:
            bars_per_day = max(1, int((6.5 * 3600) // seconds))
            days = math.ceil(effective / bars_per_day * 7 / 5) + 5
            return min(60, max(5, days))
        if seconds == 86400:
            return min(3650, int(effective * 1.7) + 10)
        if seconds == 604800:
            return min(3650, effective * 7 + 14)
        return min(36500, effective * 31 + 31)

    @staticmethod
    def _from_epoch(value: int) -> datetime:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)

    # ------------------------------------------------------------------
    # Latest quotes and trades
    # ------------------------------------------------------------------

    def _fetch_latest(
        self, symbols: List[str]
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        modules = self._ensure_modules()
        client = self._ensure_client()
        self._throttle()
        trade_result = client.get_stock_latest_trade(
            modules["StockLatestTradeRequest"](
                symbol_or_symbols=symbols
            )
        )
        self._throttle()
        quote_result = client.get_stock_latest_quote(
            modules["StockLatestQuoteRequest"](
                symbol_or_symbols=symbols
            )
        )
        return self._extract_map(trade_result), self._extract_map(quote_result)

    @staticmethod
    def _extract_map(result: Any) -> Dict[str, Any]:
        data = getattr(result, "data", None)
        if data is None and isinstance(result, dict):
            data = result
        return data if isinstance(data, dict) else {}

    def _ticker_payload(
        self, symbol: str, trade: Any, quote: Any
    ) -> Dict[str, Any]:
        bid = self._num(getattr(quote, "bid_price", None))
        ask = self._num(getattr(quote, "ask_price", None))
        last = self._num(getattr(trade, "price", None))
        stamp = getattr(trade, "timestamp", None) or getattr(
            quote, "timestamp", None
        )
        if last <= 0 and bid > 0 and ask > 0:
            last = (bid + ask) / 2.0
        if last <= 0:
            return {"last": 0, "symbol": symbol}
        return {
            "last": last,
            "quote_time": self._epoch_seconds(stamp),
            "quote_source": "alpaca:iex",
            "bid": bid or None,
            "ask": ask or None,
            "bidSize": self._num(getattr(quote, "bid_size", None)) or None,
            "askSize": self._num(getattr(quote, "ask_size", None)) or None,
            "change": 0.0,
            "changePercent": 0.0,
            "previousClose": 0.0,
            "symbol": symbol,
        }

    @staticmethod
    def _num(value: Any) -> float:
        try:
            return float(value) if value is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _epoch_seconds(value: Any) -> float:
        if value is None:
            return 0.0
        try:
            stamp = pd.Timestamp(value)
        except Exception:
            return 0.0
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
        return float(stamp.timestamp())

    @staticmethod
    def _normalize_timeframe(timeframe: str) -> str:
        raw = str(timeframe or "1D").strip()
        normalized = TIMEFRAME_ALIASES.get(raw.lower(), raw)
        return normalized if normalized in TIMEFRAME_SECONDS else ""
