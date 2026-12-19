"""A basket leg without market data must degrade the cycle, not stop the bot.

Reproduces the 2026-12-16 incident: BOXX was dropped from the daily frame
bundle (data source gap) while the strategy still read it in handle_data,
which raised strategyV2.dataUnavailable and auto-stopped a healthy strategy.
"""

from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd

from app.services import market_schedule, trading_executor as runtime
from app.services.strategy_runtime import candle_readiness
from app.services.strategy_v2.contract import StrategyV2ContractError
from app.services.strategy_v2.models import InstrumentSpec, StrategyManifest, SubscriptionSpec, UniverseSpec


def test_strategy_data_unavailable_degrades_cycle_without_stopping(monkeypatch):
    now = pd.Timestamp("2026-11-25T02:00:00Z")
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
    symbols = ["00700.HK", "00005.HK"]
    specs = tuple(InstrumentSpec(market="HKStock", symbol=symbol, market_type="spot") for symbol in symbols)
    members = [{**spec.metadata(), "key": spec.key} for spec in specs]
    keys = [spec.key for spec in specs]
    manifest = StrategyManifest(2, "fixture", "portfolio", UniverseSpec("static", instruments=specs),
                                (SubscriptionSpec(instruments=specs),), (), warmup_bars=2)
    program = SimpleNamespace(manifest=manifest, has_handler=lambda _: False, namespace={})
    monkeypatch.setattr(runtime, "inspect_strategy_v2", lambda _: program)
    frame = pd.DataFrame({"open": 100., "high": 101., "low": 99., "close": 100., "volume": 1.},
                         index=pd.date_range("2026-11-20", "2026-11-24", freq="B"))
    frames = {key: frame for key in keys}
    monkeypatch.setattr(runtime.StrategyV2BacktestService, "resolve_candidates", lambda *a, **kw: (members, 0))
    monkeypatch.setattr(runtime.StrategyV2BacktestService, "fetch_frequency_frames", lambda *a, **kw: ({"1d": frames}, []))

    def quotes(*args, **kwargs):
        return {symbol: {"last": 100., "quote_time": now.timestamp(), "quote_source": "test"} for symbol in symbols}

    monkeypatch.setattr(runtime.DataSourceFactory, "get_tickers", quotes)

    def failing_process(*args, **kwargs):
        raise StrategyV2ContractError(
            "strategyV2.runtimeFailed:handle_data:strategyV2.dataUnavailable:USStock:BOXX"
        )

    session = Mock()
    session.context.order_references.return_value = set()
    session.context.order_status_snapshot.return_value = {}
    session.evaluate_equity_risk.return_value = ([], [], "")
    session.evaluate_protections.return_value = []
    session.pending_protection_exit_symbols.return_value = set()
    session.process.side_effect = failing_process
    session.session_snapshot.return_value = {}
    monkeypatch.setattr(runtime, "StrategyV2LiveSession", Mock(return_value=session))
    monkeypatch.setattr(runtime, "build_runtime_event_bus", Mock(return_value=Mock()))
    executor = runtime.TradingExecutor(external_bar_triggers=False)
    strategy = {"id": 1, "user_id": 1, "execution_mode": "live", "initial_capital": 1000, "market_category": "HKStock"}
    monkeypatch.setattr(executor, "_load_strategy", lambda _: strategy)
    monkeypatch.setattr(executor, "_load_source", lambda _: (1, "fixture"))
    monkeypatch.setattr(executor, "_load_schedule_timezone", lambda _: "UTC")
    monkeypatch.setattr(executor, "_positions_by_symbol", lambda *a, **kw: {})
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
    batches = Mock(side_effect=lambda **kw: nullcontext("batch"))
    monkeypatch.setattr(runtime, "rebalance_batch", batches)
    cycles = iter([True, True, True, False])
    monkeypatch.setattr(executor, "_is_strategy_running", lambda *a: next(cycles))
    try:
        for _ in executor._run_strategy_loop(1):
            tick[0] += 60
    finally:
        executor.close()

    assert not executor._last_exit_reason, logs.call_args_list
    executor._mark_stopped.assert_not_called()
    assert session.process.call_count >= 2
    submit.assert_not_called()
    statuses = [call.kwargs.get("status") for call in heartbeat.call_args_list]
    assert "degraded" in statuses
    assert "marketData.no_market_data" in [c.kwargs.get("last_error") for c in heartbeat.call_args_list]
    assert "strategyV2.dataUnavailable:USStock:BOXX" in str(logs.call_args_list)
