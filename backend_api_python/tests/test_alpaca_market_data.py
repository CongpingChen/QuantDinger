"""Alpaca IEX adapter behavior without network access."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.data_sources.alpaca_market_data import (
    AlpacaMarketDataCredential,
    AlpacaMarketDataSource,
)


UTC = timezone.utc


def _stamp(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _bar(text, close=100.0):
    return SimpleNamespace(
        timestamp=_stamp(text),
        open=close - 1,
        high=close + 1,
        low=close - 2,
        close=close,
        volume=1234,
    )


class _Data:
    def __init__(self, data):
        self.data = data


class _FakeClient:
    def __init__(self, *, bars=None, trades=None, quotes=None, error=None):
        self.bars = list(bars or [])
        self.trades = dict(trades or {})
        self.quotes = dict(quotes or {})
        self.error = error
        self.last_bars_request = None
        self.last_trade_request = None
        self.last_quote_request = None

    def get_stock_bars(self, request):
        self.last_bars_request = request
        if self.error:
            raise self.error
        symbols = request.symbol_or_symbols
        if isinstance(symbols, str):
            return _Data({symbols: self.bars})
        return _Data({symbol: self.bars for symbol in symbols})

    def get_stock_latest_trade(self, request):
        self.last_trade_request = request
        if self.error:
            raise self.error
        return _Data(self.trades)

    def get_stock_latest_quote(self, request):
        self.last_quote_request = request
        if self.error:
            raise self.error
        return _Data(self.quotes)


def _credential():
    return AlpacaMarketDataCredential(
        credential_id=11,
        user_id=3,
        api_key="PKTESTKEY",
        secret_key="secret",
    )


def _source(client):
    return AlpacaMarketDataSource(
        _credential(),
        client_factory=lambda _credential: client,
    )


@pytest.fixture(autouse=True)
def _reset_provider_state(monkeypatch):
    monkeypatch.setenv("ALPACA_MARKET_DATA_MIN_INTERVAL_SEC", "0")
    AlpacaMarketDataSource._next_request_at.clear()
    AlpacaMarketDataSource._blocked_until.clear()
    yield
    AlpacaMarketDataSource._next_request_at.clear()
    AlpacaMarketDataSource._blocked_until.clear()


@pytest.mark.parametrize(
    "timeframe,expected",
    [
        ("1m", "1Min"),
        ("3m", "3Min"),
        ("5m", "5Min"),
        ("15m", "15Min"),
        ("30m", "30Min"),
        ("1H", "1Hour"),
        ("4H", "4Hour"),
        ("1D", "1Day"),
        ("1W", "1Week"),
        ("1M", "1Month"),
    ],
)
def test_timeframe_mapping(timeframe, expected):
    client = _FakeClient()
    source = _source(client)
    source.get_kline("AAPL", timeframe, 10)
    assert str(client.last_bars_request.timeframe) == expected


def test_unsupported_timeframe_is_rejected_instead_of_daily_fallback():
    client = _FakeClient()
    source = _source(client)
    assert source.get_kline("AAPL", "2H", 10) == []
    assert client.last_bars_request is None
    failure = source.get_last_failure()
    assert failure is not None
    assert failure.code == "unsupported_timeframe"


def test_request_uses_iex_and_raw_adjustment():
    client = _FakeClient()
    source = _source(client)
    source.get_kline("AAPL", "1m", 10)
    assert client.last_bars_request.feed.value == "iex"
    assert client.last_bars_request.adjustment.value == "raw"


def test_intraday_bars_are_filtered_to_regular_session():
    bars = [
        _bar("2026-12-11T13:00:00", 90),
        _bar("2026-12-11T14:30:00", 91),
        _bar("2026-12-11T16:00:00", 92),
        _bar("2026-12-11T20:59:00", 93),
        _bar("2026-12-11T21:00:00", 94),
        _bar("2026-12-11T21:18:00", 95),
    ]
    source = _source(_FakeClient(bars=bars))
    rows = source.get_kline("AAPL", "1m", 10)
    expected = [
        int(_stamp("2026-12-11T14:30:00").timestamp()),
        int(_stamp("2026-12-11T16:00:00").timestamp()),
        int(_stamp("2026-12-11T20:59:00").timestamp()),
    ]
    assert [row["time"] for row in rows] == expected


def test_daily_label_is_normalized_to_session_open():
    bars = [_bar("2026-12-11T05:00:00", 338.50)]
    source = _source(_FakeClient(bars=bars))
    rows = source.get_kline("AAPL", "1D", 10)
    assert rows[0]["time"] == int(
        _stamp("2026-12-11T14:30:00").timestamp()
    )
    assert rows[0]["close"] == 338.50


def test_weekly_label_is_monday_midnight_new_york():
    bars = [_bar("2026-12-07T05:00:00", 340.0)]
    source = _source(_FakeClient(bars=bars))
    rows = source.get_kline("AAPL", "1W", 10)
    assert rows[0]["time"] == int(
        _stamp("2026-12-07T05:00:00").timestamp()
    )


def test_monthly_label_is_first_day_new_york():
    bars = [_bar("2026-12-01T05:00:00", 340.0)]
    source = _source(_FakeClient(bars=bars))
    rows = source.get_kline("AAPL", "1M", 10)
    assert rows[0]["time"] == int(
        _stamp("2026-12-01T05:00:00").timestamp()
    )


def test_limit_keeps_latest_rows():
    bars = [
        _bar("2026-12-11T14:30:00", 90),
        _bar("2026-12-11T14:31:00", 91),
        _bar("2026-12-11T14:32:00", 92),
    ]
    source = _source(_FakeClient(bars=bars))
    rows = source.get_kline("AAPL", "1m", 2)
    assert [row["close"] for row in rows] == [91.0, 92.0]


def test_ticker_prefers_latest_trade_price_and_time():
    trade_time = _stamp("2026-12-11T21:00:00")
    client = _FakeClient(
        trades={"AAPL": SimpleNamespace(price=338.65, timestamp=trade_time)},
        quotes={
            "AAPL": SimpleNamespace(
                bid_price=338.6,
                ask_price=338.7,
                bid_size=10,
                ask_size=20,
                timestamp=trade_time,
            )
        },
    )
    ticker = _source(client).get_ticker("AAPL")
    assert ticker["last"] == 338.65
    assert ticker["quote_source"] == "alpaca:iex"
    assert ticker["quote_time"] == int(trade_time.timestamp())
    assert ticker["bid"] == 338.6
    assert ticker["ask"] == 338.7


def test_batch_tickers_returns_every_symbol():
    trade_time = _stamp("2026-12-11T21:00:00")
    client = _FakeClient(
        trades={
            "AAPL": SimpleNamespace(price=338.65, timestamp=trade_time),
            "MSFT": SimpleNamespace(price=439.91, timestamp=trade_time),
        },
        quotes={
            "AAPL": SimpleNamespace(
                bid_price=338.6, ask_price=338.7, bid_size=1,
                ask_size=2, timestamp=trade_time,
            ),
            "MSFT": SimpleNamespace(
                bid_price=439.8, ask_price=440.0, bid_size=3,
                ask_size=4, timestamp=trade_time,
            ),
        },
    )
    quotes = _source(client).get_tickers(["AAPL", "MSFT"])
    assert quotes["AAPL"]["last"] == 338.65
    assert quotes["MSFT"]["last"] == 439.91


def test_sip_permission_error_is_actionable():
    client = _FakeClient(
        error=Exception(
            "subscription does not permit querying recent SIP data"
        )
    )
    source = _source(client)
    assert source.get_kline("AAPL", "1D", 10) == []
    failure = source.get_last_failure()
    assert failure is not None
    assert failure.code == "alpaca_sip_required"
    assert failure.retryable is False


def test_provider_error_returns_no_data_without_cross_provider_fallback():
    source = _source(_FakeClient(error=Exception("service unavailable 503")))
    assert source.get_kline("AAPL", "1D", 10) == []
    assert source.get_ticker("AAPL")["last"] == 0
    failure = source.get_last_failure()
    assert failure is not None
    assert failure.code == "exchange_unavailable"
