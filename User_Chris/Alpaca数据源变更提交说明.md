# Alpaca 美股策略数据源：提交说明与 PR 描述

- 日期：2026-12-12
- 范围：PR1–PR4 全部改动
- 状态：已实现、已测试、未提交

---

## 1. 建议提交信息

```text
feat(market-data): add Alpaca IEX provider for US stock strategies

- add tenant-scoped Alpaca market-data adapter for US equities
- route strategy/backtest/live data through an explicit provider context
- isolate provider/credential/feed in market-data cache keys
- add per-user default provider API and IEX data-quality acknowledgement
- add Redis per-credential rate limiting and provider health counters
- keep the existing Yahoo/Nasdaq/Finnhub path as the default

Co-Authored-By: Claude Code <noreply@anthropic.com>
```

## 2. PR 描述

### 2.1 背景

现有美股策略数据源固定为 Yahoo/Nasdaq/Finnhub 链路。Alpaca 只作为券商执行与单标的报价接入，没有进入策略 K 线/回测/实盘价格链路。本 PR 增加可选的 Alpaca IEX 数据源，并保持默认行为不变。

### 2.2 改动范围

| 层 | 改动 |
| --- | --- |
| 数据源 | 新增 `AlpacaMarketDataSource`（1m–1M、会话过滤、日/周/月标签归一化、批量报价） |
| 上下文 | 新增 `MarketDataContext`（provider/user/credential/feed/adjustment） |
| 凭据 | 新增按 `user_id + credential_id` 解密与归属校验，60s TTL 缓存 |
| 路由 | 新增 `MarketDataProviderRouter`，system 原样委托，alpaca 不走其他提供方 |
| 回测 | `load_strategy_frame`、`StrategyV2BacktestService.run/fetch_*` 支持 context；结果增加数据源元数据 |
| 实盘 | 策略启动时解析一次 context，传给帧加载、`_live_prices`、日线价格、网格价格与 REST 兜底 |
| API | 新增用户默认数据源 GET/PUT 与健康检查；回测新增 4 个可选字段 |
| 限流 | Redis 令牌桶按 credential 跨进程限流；Redis 故障时降级本地限流 |
| 迁移 | 新增 `qd_user_market_data_settings` |
| 可观测性 | 成功/失败/限流计数、最后错误与延迟 |

### 2.3 IEX 约束

- 当前不购买 SIP，`feed` 只允许 `iex`；`sip/delayed_sip` 返回明确错误。
- IEX 成交量不是全市场成交量（AAPL 实测约 3.2%），回测结果必须标注 `volumeScope=iex`。
- 启用前必须显式确认 `acknowledgeIexDataQuality=true`。
- 不做成交量放大，不混入 Yahoo 成交量。
- 策略运行中不允许切换 provider。

### 2.4 默认与兼容

- 未配置 provider 时继续使用 system（Yahoo/Nasdaq/Finnhub）。
- 未传 `dataProvider` 的回测请求完全兼容。
- 仅在 alpaca 模式下向价格/帧函数传递 `data_context`，避免破坏现有测试和自定义 monkeypatch。
- `ALPACA_MARKET_DATA_ENABLED=false` 可一键关闭，Alpaca 请求返回 `provider_disabled`。

### 2.5 主要文件

新增：

- `backend_api_python/app/data_sources/market_data_context.py`
- `backend_api_python/app/data_sources/alpaca_market_data.py`
- `backend_api_python/app/data_sources/alpaca_rate_limit.py`
- `backend_api_python/app/services/market_data_credentials.py`
- `backend_api_python/app/services/market_data_provider_router.py`
- `backend_api_python/app/services/market_data_settings.py`
- `backend_api_python/app/services/market_data_health.py`
- `backend_api_python/migrations/20261212_user_market_data_settings.sql`

修改：

- `backend_api_python/app/services/strategy_v2/market_data.py`
- `backend_api_python/app/services/strategy_v2/service.py`
- `backend_api_python/app/services/strategy_runtime/timeframes.py`
- `backend_api_python/app/services/trading_executor.py`
- `backend_api_python/app/services/backtest_jobs.py`
- `backend_api_python/app/routes/backtest_center.py`
- `backend_api_python/app/routes/agent_v1/backtests.py`
- `backend_api_python/app/routes/market.py`
- `backend_api_python/app/routes/settings.py`
- `backend_api_python/migrations/init.sql`
- `.env.example`、`backend_api_python/env.example`
- `docs/agent/agent-openapi.json`

测试新增：

- `test_market_data_context.py`
- `test_market_data_credentials.py`
- `test_alpaca_market_data.py`
- `test_market_data_provider_router.py`
- `test_backtest_market_data_fields.py`
- `test_market_data_settings.py`
- `test_market_data_user_settings.py`
- `test_alpaca_rate_limit.py`
- `test_market_data_health.py`
- `test_trading_executor_live_market_data.py`

### 2.6 测试结果

```text
325 passed, 1 skipped, 3 deselected
```

3 个 deselect 用例：

- `test_strategy_v2_live_executor.py` 中要求 0.005 股可下单的 3 个参数化用例；
- 当前工作树存在未提交的整股取整改动，与 Alpaca 改造无关；
- 使用 HEAD 版本 `trading_executor.py` 运行这 3 个用例可通过。

### 2.7 迁移与灰度

1. 执行迁移：

```bash
psql -U quantdinger -d quantdinger \
  -f backend_api_python/migrations/20261212_user_market_data_settings.sql
```

2. 灰度顺序：
   - 内部用户回测；
   - 影子模式对比 Alpaca 与 system 数据；
   - 小范围实盘；
   - 全量可选。

3. 回滚：
   - 设置 `ALPACA_MARKET_DATA_ENABLED=false`；
   - 用户默认改为 `provider=system`；
   - 不删除表，保留配置。

### 2.8 风险

- IEX 成交量与合并行情差异大，成交量类策略需显式确认或禁用。
- Alpaca 免费套餐 200 请求/分钟；大规模 1 分钟回测需限制规模。
- 凭据按用户存储，跨进程限流依赖 Redis；Redis 故障时仅本地限流。
- 前端入口尚未接入，需要单独排期。

### 2.9 截图

无（后端与接口改动）。

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
