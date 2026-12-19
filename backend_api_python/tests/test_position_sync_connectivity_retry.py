"""Transient connectivity errors must not auto-stop a live strategy on the first blip."""

from unittest.mock import patch

import pytest

from app.services import pending_order_position_sync as sync_mod
from app.services.strategy_lifecycle import is_transient_connectivity_error


IBKR_BLIP = (
    "Failed to connect to IBKR TWS/Gateway. Please check if it's running."
)
NETWORK_UNREACHABLE = (
    "Multiple exceptions: [Errno 111] Connect call failed ('192.168.65.254', 4002), "
    "[Errno 101] Network is unreachable"
)
AUTH_FATAL = 'Binance HTTP 401: {"code":-2015,"msg":"Invalid API-key"}'


@pytest.fixture(autouse=True)
def _reset_state():
    sync_mod.reset_position_sync_connectivity_state_for_tests()
    yield
    sync_mod.reset_position_sync_connectivity_state_for_tests()


def test_transient_classification():
    assert is_transient_connectivity_error(NETWORK_UNREACHABLE)
    assert is_transient_connectivity_error(IBKR_BLIP)
    assert not is_transient_connectivity_error(AUTH_FATAL)


def test_single_connectivity_blip_does_not_auto_stop():
    with patch.object(sync_mod, "auto_stop_live_strategy") as stop:
        for _ in range(sync_mod.POSITION_SYNC_CONNECTIVITY_THRESHOLD - 1):
            assert sync_mod.handle_position_sync_fatal_error(
                11, NETWORK_UNREACHABLE, source="position_sync_client"
            )
        stop.assert_not_called()


def test_repeated_connectivity_failures_never_auto_stop():
    with patch.object(sync_mod, "auto_stop_live_strategy") as stop:
        for _ in range(sync_mod.POSITION_SYNC_CONNECTIVITY_THRESHOLD * 3):
            assert sync_mod.handle_position_sync_fatal_error(
                11, IBKR_BLIP, source="position_sync_client"
            )
        stop.assert_not_called()


def test_maybe_auto_stop_ignores_connectivity_blips():
    from app.services.strategy_lifecycle import maybe_auto_stop_on_exchange_error

    with patch("app.services.strategy_lifecycle.auto_stop_live_strategy") as stop:
        for _ in range(10):
            assert not maybe_auto_stop_on_exchange_error(
                11,
                NETWORK_UNREACHABLE,
                source="test",
                consecutive_failures=10,
                consecutive_threshold=5,
            )
        stop.assert_not_called()


def test_auth_fatal_error_stops_immediately():
    with patch.object(sync_mod, "auto_stop_live_strategy") as stop:
        assert sync_mod.handle_position_sync_fatal_error(
            8, AUTH_FATAL, source="position_sync"
        )
        stop.assert_called_once()
        assert stop.call_args[0][1] == AUTH_FATAL


def test_success_clears_connectivity_streak():
    with patch.object(sync_mod, "auto_stop_live_strategy") as stop:
        for _ in range(sync_mod.POSITION_SYNC_CONNECTIVITY_THRESHOLD - 1):
            sync_mod.handle_position_sync_fatal_error(
                11, IBKR_BLIP, source="position_sync_client"
            )
        sync_mod.clear_position_sync_connectivity_failures(11)
        for _ in range(sync_mod.POSITION_SYNC_CONNECTIVITY_THRESHOLD - 1):
            sync_mod.handle_position_sync_fatal_error(
                11, IBKR_BLIP, source="position_sync_client"
            )
        stop.assert_not_called()


def test_client_creation_retries_transient_error_then_succeeds():
    calls = {"n": 0}
    client = object()

    def fake_create(config, market_type=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError(NETWORK_UNREACHABLE)
        return client

    with patch.object(sync_mod, "create_client", side_effect=fake_create):
        result = sync_mod.create_position_sync_client_with_retry(
            {}, market_type="spot", attempts=3, retry_delay_sec=0
        )
    assert result is client
    assert calls["n"] == 3


def test_client_creation_does_not_retry_auth_error():
    calls = {"n": 0}

    def fake_create(config, market_type=None):
        calls["n"] += 1
        raise RuntimeError(AUTH_FATAL)

    with patch.object(sync_mod, "create_client", side_effect=fake_create):
        with pytest.raises(RuntimeError):
            sync_mod.create_position_sync_client_with_retry(
                {}, market_type="spot", attempts=3, retry_delay_sec=0
            )
    assert calls["n"] == 1


def test_client_creation_raises_after_retry_exhausted():
    calls = {"n": 0}

    def fake_create(config, market_type=None):
        calls["n"] += 1
        raise ConnectionError(IBKR_BLIP)

    with patch.object(sync_mod, "create_client", side_effect=fake_create):
        with pytest.raises(ConnectionError):
            sync_mod.create_position_sync_client_with_retry(
                {}, market_type="spot", attempts=3, retry_delay_sec=0
            )
    assert calls["n"] == 3
