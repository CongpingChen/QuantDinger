"""Partial intraday market data: keep exits working via a degraded cycle."""

from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services import market_schedule, trading_executor as runtime
from app.services.strategy_runtime import candle_readiness
from app.services.strategy_v2.models import InstrumentSpec, StrategyManifest, SubscriptionSpec, UniverseSpec


def _intent(symbol, kind, value):
    return SimpleNamespace(
        symbol=symbol, kind=kind, value=value, position_side="", signal_time=None,
        client_order_id=f"{kind}:{symbol}",
    )


def test_split_members_by_readiness_isolates_stale_symbol():
    now = datetime(2026, 12, 15, 20, 0, 30, tzinfo=timezone.utc)

    def frame(last):
        idx = pd.date_range(end=pd.Timestamp(last), periods=3, freq="30min", tz="UTC")
        return pd.DataFrame(
            {"open": 100., "high": 101., "low": 99., "close": 100., "volume": 10.}, index=idx,
        )

    members = [
        {"key": "USStock:AAPL", "market": "USStock", "symbol": "AAPL", "market_type": "spot"},
        {"key": "USStock:BOXX", "market": "USStock", "symbol": "BOXX", "market_type": "spot"},
    ]
    bundles = {"30m": {
        "USStock:AAPL": frame("2026-12-15T19:30:00Z"),
        "USStock:BOXX": frame("2026-12-15T19:00:00Z"),
    }}
    ready, incomplete = candle_readiness.split_members_by_readiness(bundles, members, now=now)
    assert [m["key"] for m in ready] == ["USStock:AAPL"]
    assert [m["key"] for m in incomplete] == ["USStock:BOXX"]
    assert candle_readiness.runtime_frames_ready(bundles, members, now=now) is False


def test_intent_is_risk_reducing():
    assert runtime._intent_is_risk_reducing(_intent("USStock:AAPL", "target_quantity", 0.0)) is True
    assert runtime._intent_is_risk_reducing(_intent("USStock:AAPL", "target_percent", 0.0)) is True
    assert runtime._intent_is_risk_reducing(_intent("USStock:AAPL", "target_percent", 0.25)) is False
    assert runtime._intent_is_risk_reducing(_intent("USStock:AAPL", "target_quantity", 5.0)) is False
    assert runtime._intent_is_risk_reducing(_intent("USStock:AAPL", "quantity", -3.0)) is True
    assert runtime._intent_is_risk_reducing(_intent("USStock:AAPL", "quantity", 3.0)) is False


def test_partial_intraday_frames_run_exit_only_cycle(monkeypatch):
    now = pd.Timestamp("2026-12-15T20:00:30Z")
    tick = [100.0]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.to_pydatetime().astimezone(tz or timezone.utc)

    class Timestamp(pd.Timestamp):
        @classmethod
        def now(cls, tz=None):
            return now.tz_convert(tz or "UTC")

    proxy = Mock(wraps=pd)
    proxy.Timestamp = Timestamp
    proxy.DataFrame = pd.DataFrame
    monkeypatch.setattr(runtime, "pd", proxy)
    for module in (runtime, candle_readiness, market_schedule):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: tick[0], time=lambda: now.timestamp()))
    monkeypatch.setenv("BAR_CLOSE_EVENT_SCHEDULER_ENABLED", "0")
    monkeypatch.setenv("EQUITY_QUOTE_MAX_AGE_MINUTES", "16")

    symbols = ["AAPL", "BOXX"]
    specs = tuple(InstrumentSpec(market="USStock", symbol=s, market_type="spot") for s in symbols)
    members = [{**spec.metadata(), "key": spec.key} for spec in specs]
    keys = [spec.key for spec in specs]
    manifest = StrategyManifest(
        2, "fixture", "script",
        UniverseSpec("static", instruments=specs),
        (SubscriptionSpec(instruments=specs, frequency="30m"),),
        (), warmup_bars=2,
    )
    program = SimpleNamespace(manifest=manifest, has_handler=lambda _: False, namespace={})
    monkeypatch.setattr(runtime, "inspect_strategy_v2", lambda _: program)

    def frame(last_open):
        idx = pd.date_range(end=pd.Timestamp(last_open), periods=3, freq="30min", tz="UTC")
        return pd.DataFrame({"open": 100., "high": 101., "low": 99., "close": 100., "volume": 10.}, index=idx)

    frames = {keys[0]: frame("2026-12-15T19:30:00Z"), keys[1]: frame("2026-12-15T19:00:00Z")}
    monkeypatch.setattr(runtime.StrategyV2BacktestService, "resolve_candidates", lambda *a, **kw: (members, 0))
    monkeypatch.setattr(
        runtime.StrategyV2BacktestService, "fetch_frequency_frames",
        lambda *a, **kw: ({"30m": frames}, []),
    )
    monkeypatch.setattr(
        runtime.DataSourceFactory, "get_tickers",
        lambda *a, **kw: {s: {"last": 100., "quote_time": now.timestamp(), "quote_source": "test"} for s in symbols},
    )
    intents = [
        _intent(keys[0], "target_percent", 0.5),
        _intent(keys[0], "target_quantity", 0.0),
    ]
    session = Mock()
    session.context.order_references.return_value = set()
    session.context.order_status_snapshot.return_value = {}
    session.evaluate_equity_risk.return_value = ([], [], "")
    session.evaluate_protections.return_value = []
    session.pending_protection_exit_symbols.return_value = set()
    session.process.return_value = (intents, [], now)
    session.session_snapshot.return_value = {}
    monkeypatch.setattr(runtime, "StrategyV2LiveSession", Mock(return_value=session))
    monkeypatch.setattr(runtime, "build_runtime_event_bus", Mock(return_value=Mock()))
    executor = runtime.TradingExecutor(external_bar_triggers=False)
    strategy = {"id": 1, "user_id": 1, "execution_mode": "live", "initial_capital": 1000, "market_category": "USStock"}
    positions = {keys[0]: {"amount": 1., "avg_cost": 90., "last_price": 100.}}
    monkeypatch.setattr(executor, "_load_strategy", lambda _: strategy)
    monkeypatch.setattr(executor, "_load_source", lambda _: (1, "fixture"))
    monkeypatch.setattr(executor, "_load_schedule_timezone", lambda _: "UTC")
    monkeypatch.setattr(executor, "_positions_by_symbol", lambda *a, **kw: positions)
    monkeypatch.setattr(executor, "_calculate_current_equity", lambda *a, **kw: 1000.)
    monkeypatch.setattr(executor, "_register_event_subscriptions", lambda *a: None)
    monkeypatch.setattr("app.services.live_trading.records.mark_live_positions", Mock())
    monkeypatch.setattr(executor, "_mark_stopped", Mock())
    heartbeat, submit, logs = Mock(), Mock(return_value=True), Mock()
    monkeypatch.setattr(executor, "_heartbeat", heartbeat)
    monkeypatch.setattr(executor, "_execute_strategy_v2_intent", submit)
    monkeypatch.setattr(runtime, "append_strategy_log", logs)
    monkeypatch.setattr(runtime, "ensure_strategy_run", lambda **kw: SimpleNamespace(strategy_run_id=1, runtime_epoch=1))
    monkeypatch.setattr(runtime, "finish_strategy_run", Mock())
    store = Mock()
    store.load.return_value = {}
    monkeypatch.setattr(runtime, "RuntimeStateStore", lambda **kw: store)
    monkeypatch.setattr(runtime, "OrderIntentService", Mock())
    monkeypatch.setattr(runtime, "persist_cancellations", Mock())
    monkeypatch.setattr(runtime, "rebalance_batch", Mock(side_effect=lambda **kw: nullcontext("batch")))
    cycles = iter([True, True, False])
    monkeypatch.setattr(executor, "_is_strategy_running", lambda *a: next(cycles))
    try:
        for _ in executor._run_strategy_loop(1):
            tick[0] += 60
    finally:
        executor.close()

    session.process.assert_called()
    assert submit.call_count == 1
    assert submit.call_args.kwargs["intent"].kind == "target_quantity"
    assert submit.call_args.kwargs["intent"].value == 0.0
    assert "degraded exit-only cycle" in str(logs.call_args_list)
    assert "dropped 1 non-exit order intent" in str(logs.call_args_list)
    assert heartbeat.call_args.kwargs["status"] == "degraded"


def test_all_members_incomplete_still_blocks_signal_cycle(monkeypatch):
    """When nothing is current the old strict failure path stays in place."""
    now = datetime(2026, 12, 15, 20, 0, 30, tzinfo=timezone.utc)

    def frame(last):
        idx = pd.date_range(end=pd.Timestamp(last), periods=3, freq="30min", tz="UTC")
        return pd.DataFrame({"open": 100., "high": 101., "low": 99., "close": 100., "volume": 10.}, index=idx)

    members = [{"key": "USStock:BOXX", "market": "USStock", "symbol": "BOXX", "market_type": "spot"}]
    bundles = {"30m": {"USStock:BOXX": frame("2026-12-15T19:00:00Z")}}
    ready, incomplete = candle_readiness.split_members_by_readiness(bundles, members, now=now)
    assert ready == []
    assert [m["key"] for m in incomplete] == ["USStock:BOXX"]
