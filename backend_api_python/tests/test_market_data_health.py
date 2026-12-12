"""Provider health counters used by the diagnostics endpoint."""

from app.services.market_data_health import MarketDataHealth


def test_records_success_and_failure():
    health = MarketDataHealth()
    health.record("alpaca", 7, success=True, latency_ms=123.4)
    health.record("alpaca", 7, success=False, error="marketData.rate_limited")
    snapshot = health.snapshot()
    assert len(snapshot) == 1
    item = snapshot[0]
    assert item["provider"] == "alpaca"
    assert item["credentialId"] == 7
    assert item["successes"] == 1
    assert item["failures"] == 1
    assert item["rateLimited"] == 1
    assert item["lastError"] == "marketData.rate_limited"
    assert item["lastLatencyMs"] == 123.4


def test_snapshot_is_sorted_and_reset_works():
    health = MarketDataHealth()
    health.record("alpaca", 9, success=True)
    health.record("alpaca", 3, success=True)
    assert [item["credentialId"] for item in health.snapshot()] == [3, 9]
    health.reset()
    assert health.snapshot() == []


def test_failure_without_latency_keeps_zero():
    health = MarketDataHealth()
    health.record("alpaca", 1, success=False, error="sip")
    item = health.snapshot()[0]
    assert item["lastLatencyMs"] == 0.0
    assert item["lastFailureAt"] is not None
