"""Backtest provider fields, context threading, and cache isolation."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.data_sources.market_data_context import (
    MarketDataContext,
    MarketDataContextError,
    system_context,
)
from app.services.backtest_jobs import (
    build_market_data_context,
    run_backtest_job,
    validate_backtest_market_data,
)
from app.services.strategy_v2.market_data import _shared_frame_key
from app.services.strategy_v2.service import StrategyV2BacktestService


def _payload(**overrides):
    payload = {
        "code": "def initialize(context):\n    pass\n",
        "startDate": "2026-01-01",
        "endDate": "2026-02-01",
        "__user_id": 1,
    }
    payload.update(overrides)
    return payload


def test_market_data_defaults_to_system():
    assert validate_backtest_market_data({})["provider"] == "system"
    assert build_market_data_context({}, 1) == system_context()


def test_alpaca_requires_credential_and_acknowledgement():
    with pytest.raises(MarketDataContextError) as exc:
        validate_backtest_market_data({"dataProvider": "alpaca"})
    assert exc.value.code == "marketData.credentialRequired"

    with pytest.raises(MarketDataContextError) as exc:
        validate_backtest_market_data({
            "dataProvider": "alpaca",
            "dataCredentialId": 7,
        })
    assert exc.value.code == "marketData.iexAcknowledgementRequired"


def test_alpaca_rejects_sip():
    with pytest.raises(MarketDataContextError) as exc:
        validate_backtest_market_data({
            "dataProvider": "alpaca",
            "dataCredentialId": 7,
            "acknowledgeIexDataQuality": True,
            "dataFeed": "sip",
        })
    assert exc.value.code == "marketData.alpacaSipRequired"


def test_unknown_provider_is_rejected():
    with pytest.raises(MarketDataContextError) as exc:
        validate_backtest_market_data({"dataProvider": "polygon"})
    assert exc.value.code == "marketData.unsupportedProvider"


def test_build_context_carries_tenant_identity():
    context = build_market_data_context(
        {
            "dataProvider": "alpaca",
            "dataCredentialId": 7,
            "acknowledgeIexDataQuality": True,
        },
        42,
    )
    assert context.provider == "alpaca"
    assert context.user_id == 42
    assert context.credential_id == 7
    assert context.feed == "iex"


def test_run_backtest_job_passes_context_to_service():
    captured = {}

    class FakeService:
        def run(self, **kwargs):
            captured.update(kwargs)
            return 1, {"ok": True}

    result = run_backtest_job(
        _payload(
            dataProvider="alpaca",
            dataCredentialId=7,
            acknowledgeIexDataQuality=True,
        ),
        service=FakeService(),
    )
    context = captured["market_data_context"]
    assert context.provider == "alpaca"
    assert context.credential_id == 7
    assert context.user_id == 1
    assert result["runId"] == 1


def test_run_backtest_job_keeps_system_default():
    captured = {}

    class FakeService:
        def run(self, **kwargs):
            captured.update(kwargs)
            return 1, {"ok": True}

    run_backtest_job(_payload(), service=FakeService())
    assert captured["market_data_context"].provider == "system"


def test_fetch_frames_threads_data_context():
    seen = []

    def frame_fetcher(*args, **kwargs):
        seen.append(kwargs.get("data_context"))
        return None

    service = StrategyV2BacktestService(
        repository=SimpleNamespace(),
        universe_service=SimpleNamespace(),
        frame_fetcher=frame_fetcher,
        snapshot_store=SimpleNamespace(),
        instrument_rules_provider=SimpleNamespace(),
    )
    context = MarketDataContext(
        provider="alpaca", user_id=1, credential_id=7
    )
    service.fetch_frames(
        [{"market": "USStock", "symbol": "AAPL", "key": "USStock:AAPL"}],
        "1d",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 2, 1, tzinfo=timezone.utc),
        data_context=context,
    )
    assert seen == [context]


def test_shared_frame_cache_key_is_provider_isolated():
    system_key = _shared_frame_key(
        "USStock", "AAPL", "1d", "spot", "alpaca", data_context=system_context()
    )
    alpaca_a = _shared_frame_key(
        "USStock", "AAPL", "1d", "spot", "alpaca",
        data_context=MarketDataContext(
            provider="alpaca", user_id=1, credential_id=7
        ),
    )
    alpaca_b = _shared_frame_key(
        "USStock", "AAPL", "1d", "spot", "alpaca",
        data_context=MarketDataContext(
            provider="alpaca", user_id=1, credential_id=8
        ),
    )
    assert len({system_key, alpaca_a, alpaca_b}) == 3
