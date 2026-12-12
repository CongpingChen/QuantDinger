# Alpaca 作为策略数据源：改造方案与影响范围

- 版本：v1（方案评审稿，未实施）
- 日期：2026-12-12
- 范围：美股（USStock）策略回测与实盘的数据获取
- 前置结论：Alpaca 交易/行情连接正常，但当前免费套餐仅 IEX 数据；作为策略数据源需要新增适配层与租户上下文

## 0. 已确认决策（2026-12-12）

| 决策 | 结论 |
| --- | --- |
| 是否购买 SIP 订阅 | **不购买**，仅使用 IEX |
| 实盘故障策略 | 采用 fail closed（暂停），不自动回退 system |
| 选择粒度 | 采用“请求 > 策略 > 用户 > system”四级 |
| 图表 API | 本期不切换，仅改造策略/回测链路 |

### 0.1 IEX-only 的硬约束

不购买 SIP 意味着以下约束必须写进实现，而不是只写在文档里：

1. `feed` 只允许 `iex`；请求 `sip` 或 `delayed_sip` 直接返回明确错误 `alpaca_sip_required`，禁止静默降级到 IEX。
2. 回测结果必须包含数据质量元数据：
   ```json
   "dataQuality": {
     "provider": "alpaca",
     "feed": "iex",
     "volumeScope": "iex",
     "consolidated": false,
     "warning": "IEX volume is not consolidated market volume"
   }
   ```
3. 策略日志在启动时打印一次 IEX 数据质量提示。
4. 回测/策略启用 Alpaca 数据源时要求显式确认：
   - 回测入参：`acknowledgeIexDataQuality: true`
   - 策略配置：`trading_config.market_data.accept_iex_data_quality: true`
   - 未确认时返回明确错误，避免用户误以为拿到的是全市场行情。
5. 成交量类能力不做“近似修正”：不得按比例放大 IEX 成交量，也不得混入 Yahoo 成交量。
6. 监控与告警中标记 `feed=iex`，便于区分数据口径问题与策略问题。

---

## 1. 目标与非目标

### 1.1 目标

1. 允许用户/策略**显式选择** Alpaca 作为美股策略数据源。
2. 覆盖策略所需数据：分钟线、日线、周线、最新报价（用于执行价格与新鲜度校验）。
3. 默认行为不变：未显式选择时继续使用现有 Yahoo/Nasdaq/Finnhub 链路。
4. 保证租户隔离、可复现性、限流与故障可观测。
5. 不静默混用数据源，避免同一次回测/实盘运行中数据口径漂移。

### 1.2 非目标（本期不做）

- 不做图表页 `/api/indicator/kline` 的默认数据源切换（策略链路优先，图表链路后续独立评估）。
- 不支持港股、A 股、加密的策略数据切换。
- 不做 Alpaca 公司资料、财报、新闻接入（已有 Finnhub 链路）。
- 不做数据源自动降级到其他提供方（见 9.2）。
- 不做前端页面改造（本仓库不含前端源码，只定义 API 契约）。

---

## 2. 可行性验证（已实测）

测试使用数据库中已保存的 Alpaca Paper 凭据，只读调用。

| 项目 | 结果 |
| --- | --- |
| 交易 REST 连接 | 正常，3 个 Paper 凭据均 `connect=True`，0.68–1.06s |
| 最新报价 | 正常，`data.alpaca.markets`，0.23–0.92s |
| 最新报价数据源 | 仅 IEX；`feed=sip` 返回 403 `subscription does not permit querying recent SIP data` |
| 日线历史 | `feed=iex` 正常，单标的/多标的均可 |
| 1 分钟历史 | `feed=iex` 正常，包含盘前盘后成交（观察到 21:18 UTC） |
| 1 小时 / 周线 | `feed=iex` 正常 |
| 延迟 SIP 历史 | `feed=delayed_sip` 返回 `invalid feed`，当前套餐不可用 |
| 限流 | 响应头 `X-Ratelimit-Limit: 200`，即 **200 请求/分钟** |
| 原生周期 | Minute / Hour / Day / Week / Month；无原生 3m、4h，需要聚合 |

### 2.1 关键数据质量差异（AAPL，2026-12-11）

| 指标 | Alpaca IEX | Yahoo 合并行情 | 差异 |
| --- | --- | --- | --- |
| 收盘价 | 338.50 | 338.65 | -0.15 |
| 日成交量 | 1,320,482 | 41,301,200 | **约 3.2%** |
| 1m 数据时间范围 | 含盘后至 21:18 UTC | 常规时段为主 | 需要会话过滤 |

结论：

- **价格类策略**：IEX 价格与合并行情差异较小（分币级），可接受但需记录口径。
- **成交量/流动性/相对量/VWAP 类策略**：IEX 只有约 3% 的市场成交量，**不能直接替代合并行情**；免费套餐不适合此类策略。
- **盘前盘后**：Alpaca 分钟线默认包含扩展时段，必须过滤到常规交易时段才能与现有 Yahoo 口径对齐。

---

## 3. 总体设计

### 3.1 分层

```text
策略 / 回测请求
      │
      ▼
MarketDataContext（provider, user_id, credential_id, feed, adjustment）
      │
      ▼
MarketDataProviderRouter（新增）
      ├── provider = "system" → DataSourceFactory（现状，不变）
      └── provider = "alpaca" → AlpacaMarketDataSource（新增）
                                      │
                                      ▼
                              AlpacaCredentialResolver
                              （按 user_id + credential_id 解密，内存短缓存）
```

不把 Alpaca 逻辑直接塞进 `DataSourceFactory`，原因是：

- `DataSourceFactory._sources` 是进程级单例，无法安全承载每用户凭据；
- 券商数据源需要 `user_id/credential_id` 上下文，而工厂接口没有；
- 后续若接入 IBKR 等券商数据源，可复用同一路由层。

### 3.2 Provider 选择优先级

```text
回测/运行请求参数  >  策略 trading_config  >  用户默认设置  >  system
```

- `system`：现有 Yahoo/Nasdaq/Finnhub 链路。
- `alpaca`：必须同时确定 `credential_id`。
- 多个 Alpaca 凭据时**禁止静默选择**，必须显式指定；否则返回明确错误。

### 3.3 上下文对象

```python
@dataclass(frozen=True)
class MarketDataContext:
    provider: str = "system"        # system | alpaca
    user_id: int = 0
    credential_id: int = 0
    feed: str = "iex"               # iex | sip（需订阅）
    adjustment: str = "raw"         # raw | split | all
```

该对象只包含标识，不包含密钥；密钥由 resolver 在调用时解密。

---

## 4. 适配器设计（AlpacaMarketDataSource）

新增文件：`backend_api_python/app/data_sources/alpaca_market_data.py`

### 4.1 接口实现

| 方法 | 实现 |
| --- | --- |
| `get_kline(symbol, timeframe, limit, before_time, after_time)` | `StockHistoricalDataClient.get_stock_bars(StockBarsRequest(...))`，SDK 自动分页 |
| `get_ticker(symbol)` | `StockLatestQuoteRequest` + `StockLatestTradeRequest`，`last` 取最新成交价，附 bid/ask |
| `get_tickers(symbols)` | `StockLatestTradeRequest(symbol_or_symbols=[...])` 批量；缺失再逐个兜底 |

### 4.2 周期映射

| 平台周期 | Alpaca 请求 | 处理 |
| --- | --- | --- |
| 1m | Minute × 1 | 原生 |
| 3m | Minute × 1 | 按完整 3 分钟桶聚合（复用 `_merge_complete_minute_buckets`） |
| 5m / 15m / 30m | Minute × 5/15/30 | 优先原生，失败则聚合 |
| 1H | Hour × 1 | 原生 |
| 4H | Hour × 1 或 Hour × 4 | 优先原生，失败则聚合 |
| 1D | Day × 1 | 原生，时间戳归一化到 09:30 ET |
| 1W | Week × 1 | 原生 |
| 1M | Month × 1 | 原生（与现有策略 V2 的 `1mo` 对齐） |

### 4.3 必须处理的细节

1. **会话过滤**
   - 分钟线只保留 09:30–16:00 ET（与 Yahoo `includePrePost=false` 对齐）。
   - 日线/周线使用交易所会话日期，不做扩展时段拼接。

2. **时间戳归一化**
   - Alpaca 日线时间戳为 05:00 UTC（纽约零点），Yahoo 为 14:30 UTC（开盘）。
   - 为保持策略索引与缓存兼容，日线统一归一化为会话开盘时间（09:30 ET）。
   - 周线保持周一标签，月线使用月首会话。

3. **复权**
   - 默认 `adjustment=raw`，与现有 Yahoo `auto_adjust=False` 口径一致。
   - 若后续需要 `all`，必须作为显式配置并写入回测元数据，不能与 raw 混用缓存。

4. **成交量口径**
   - 免费套餐为 IEX 成交量，**不得标注为 consolidated volume**。
   - 在回测结果、策略日志、缓存元数据中写入 `feed=iex` 与 `volume_scope=iex`。
   - 建议在回测结果中增加 `dataQuality` 段：`provider`、`feed`、`volumeScope`、`warning`。

5. **分页与批量**
   - SDK 已自动分页（`next_page_token`），无需手写循环。
   - 单请求最多 10,000 根；多标的按 50–100 个/批切分，避免单页过大。
   - 1 分钟长周期回测（如 1200 标的 × 1 年）会产生千万级行，必须先做规模上限校验，超限直接报错而不是拖垮进程。

6. **限流**
   - 官方 Basic 套餐 200 请求/分钟。
   - 新增 Redis 分布式令牌桶（key 按 `credential_id`），目标 150/分钟留余量；Redis 不可用时降级为进程内限流并告警。
   - 429 时读取 `Retry-After` 并退避；连续失败触发熔断（复用 `circuit_breaker.py`）。

7. **错误映射**
   - 403 SIP 无权限 → `region_restricted` / `provider_subscription_required`（新增明确错误码）。
   - 429 → `rate_limited`，供策略运行时显示可操作提示。
   - 凭据失效/被删除 → `credential_unavailable`，实盘直接暂停。

---

## 5. 调用链改造点

| 文件 | 改造内容 | 风险 |
| --- | --- | --- |
| `app/data_sources/alpaca_market_data.py` | 新增适配器 | 中 |
| `app/services/market_data_provider_router.py` | 新增路由与上下文（放在 services 层，避免 data_sources 反向依赖凭据服务） | 中 |
| `app/services/market_data_credentials.py` | 新增凭据解析（解密、归属校验、短缓存） | 高（安全） |
| `app/services/strategy_v2/market_data.py` | `load_strategy_frame` / `_load_strategy_frame_uncached` 增加 context；缓存 key 增加 provider/credential/feed；调用路由 | 高 |
| `app/services/strategy_v2/service.py` | `run()`、`fetch_frames()`、`fetch_frequency_frames()` 传递 context；结果写入 provider 元数据 | 高 |
| `app/services/strategy_runtime/timeframes.py` | `load_live_frequency_frames` 增加 context | 中 |
| `app/services/trading_executor.py` | `_live_prices`、`_execution_account_prices` 使用策略级 context | 高（实盘） |
| `app/services/kline.py` | `KlineService.get_kline/get_realtime_price` 增加可选 context，默认 system | 中 |
| `app/services/backtest_jobs.py` | 解析 `dataProvider/dataCredentialId/dataFeed` | 中 |
| `app/routes/backtest_center.py` | 入参校验、OpenAPI 文档 | 中 |
| `app/routes/agent_v1/backtests.py` | Agent 回测契约同步 | 中 |
| `app/config/settings.py`、`.env.example` | 新增开关与默认值 | 低 |
| `migrations/` | 新增用户默认数据源表 | 中 |
| `tests/` | 适配器、路由、租户、缓存、限流、回测回归 | 高 |
| `docs/agent/agent-openapi.json` | 若 Agent 回测契约变更需同步 | 中 |

### 5.1 缓存 key 必须包含

```text
provider : credential_id : feed : adjustment : market : symbol : timeframe : window
```

涉及三处缓存，全部要加：

- `strategy_v2/market_data.py` 的 `_shared_frame_key`
- `_load_strategy_frame_uncached` 的 `confirmed-candle-calendar-v3` key
- `app/services/backtest_cache.py` 的 `KlineCache` key

不加会导致：用户 A 的 Alpaca 数据被用户 B 的 system 缓存命中、IEX 与 SIP 混用、复权口径串味。

### 5.2 可复现性

- 回测结果新增：`dataProvider`、`dataFeed`、`dataCredentialId`（不含密钥）、`dataVolumeScope`。
- `MarketDataSnapshotStore` 的快照哈希已基于数据内容，天然区分 IEX/SIP；但结果元数据仍需记录来源，便于审计。
- 同一策略切换数据源后，历史回测结果不可直接比较，UI/Agent 需提示。

---

## 6. 配置与数据模型

### 6.1 用户默认数据源

新增迁移：

```sql
CREATE TABLE IF NOT EXISTS qd_user_market_data_settings (
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    market VARCHAR(32) NOT NULL,
    provider VARCHAR(32) NOT NULL DEFAULT 'system',
    credential_id INTEGER NOT NULL DEFAULT 0,
    feed VARCHAR(16) NOT NULL DEFAULT 'iex',
    adjustment VARCHAR(16) NOT NULL DEFAULT 'raw',
    accept_iex_data_quality BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (user_id, market)
);
```

### 6.2 策略级覆盖

写入 `qd_strategies_trading.trading_config`：

```json
{
  "market_data": {
    "provider": "alpaca",
    "credential_id": 4,
    "feed": "iex",
    "adjustment": "raw"
  }
}
```

### 6.3 回测/Agent 入参

```json
{
  "dataProvider": "alpaca",
  "dataCredentialId": 4,
  "dataFeed": "iex"
}
```

- 只有 `dataProvider=alpaca` 时 `dataCredentialId` 必填。
- Agent Token 的允许市场/标的校验继续生效；数据源选择不能绕过租户约束。

### 6.4 开关

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ALPACA_MARKET_DATA_ENABLED` | `true` | 总开关；设置为 `false` 时策略选择 alpaca 直接报 `provider_disabled` |
| `ALPACA_MARKET_DATA_DEFAULT_FEED` | `iex` | 默认 feed |
| `ALPACA_MARKET_DATA_MAX_REQUESTS_PER_MIN` | `150` | 分布式限流上限 |
| `ALPACA_MARKET_DATA_MAX_BARS_PER_RUN` | 待定 | 回测规模保护 |
| `ALPACA_MARKET_DATA_CACHE_TTL_SEC` | `15` | 报价缓存 |

---

## 7. 安全与租户隔离

1. **强制归属校验**：每次解析凭据都校验 `qd_exchange_credentials.user_id == context.user_id`。
2. **禁止全局密钥**：Alpaca 不使用进程级环境变量密钥，避免跨用户串用。
3. **密钥不落日志**：异常日志统一脱敏（`token=`、`APCA-API-SECRET-KEY`、请求头）；沿用并扩展现有 Finnhub 脱敏修复。
4. **缓存隔离**：缓存 key 必须含 `credential_id`；共享帧缓存不得跨用户复用。
5. **限流隔离**：按 `credential_id` 限流，避免一个用户的策略耗尽另一个账号的额度。
6. **审计**：策略日志与回测结果记录 provider/credential/feed，不记录密钥。
7. **失败关闭**：实盘凭据失效、被删除、SIP 无权限时直接暂停，不降级到 system。

---

## 8. 可靠性策略

### 8.1 实盘

- Alpaca 数据不可用 → **fail closed**：暂停新开仓与运行时平仓，保留保护单逻辑；沿用现有 `filter_execution_prices` 新鲜度校验。
- 禁止在同一次运行中从 Alpaca 切到 Yahoo，否则价格口径与回测不一致。
- 数据源切换需要停止策略后修改配置，再启动；运行中不允许热切换。

### 8.2 回测

- 只使用请求指定的 provider；失败直接返回明确错误，不静默换源。
- 结果与快照记录 provider/feed/volumeScope。
- 超规模请求（bars 数、标的数）在提交阶段拒绝，避免任务跑数小时后失败。

### 8.3 故障注入与恢复

- 429：`Retry-After` + 指数退避 + 熔断。
- 403：区分“无 SIP 权限”和“凭据无效”，给出可操作提示。
- 网络超时：重试 1–2 次；仍失败则任务失败（回测）或暂停（实盘）。
- 凭据轮换：旧 credential_id 失效后，运行中的策略暂停并在日志提示重新选择。

---

## 9. 影响范围

### 9.1 功能影响

| 方面 | 影响 |
| --- | --- |
| 默认用户 | 无变化（provider 默认 system） |
| 选择 Alpaca 的用户 | 回测结果、价格、成交量、K 线时间戳与现有链路不同 |
| 策略切换 | 需要停止/重启；运行中不允许热切换 |
| 回测对比 | 不同 provider 的结果不可直接横向比较，需标注 |
| Agent API | 新增可选字段，旧请求保持兼容 |

### 9.2 数据质量影响

- IEX 成交量约为合并行情的 3%，成交量类指标会显著失真。
- IEX 最高/最低价可能窄于合并行情，ATR、突破类信号可能不同。
- 免费套餐没有 SIP，盘前盘后与闭市报价宽价差问题仍存在。
- 若要生产级使用，建议购买 Alpaca 的 SIP 行情订阅；否则应限制为价格类策略并明确提示。

### 9.3 性能影响

- 200 请求/分钟是硬上限；多 worker 并发时必须用 Redis 限流。
- 1200 标的日线回测约需数十次分页请求，可接受。
- 1200 标的 1 分钟长区间回测不可行，需要规模上限或拒绝。
- 新增一次凭据解密（可缓存）与一次路由判断，开销可忽略。

### 9.4 运维影响

- 新增开关、限流、熔断、数据质量告警。
- 需要监控：Alpaca 429/403 比例、请求耗时、凭据解析失败、IEX 数据占比提示。
- 回测任务需要新的失败原因码与前端/Agent 提示。

### 9.5 合规影响

- Alpaca 行情数据受其订阅协议约束；内部策略使用通常允许，但再分发/对外展示需单独确认。
- IEX 数据不得标注为 consolidated/SIP 数据。

---

## 10. 测试计划

### 10.1 单元测试

- 周期映射：1m/3m/5m/15m/30m/1H/4H/1D/1W/1M。
- 会话过滤：盘前盘后剔除、午休/半日市。
- 日线时间戳归一化。
- 复权参数与缓存 key。
- 多标的批量、分页、缺失标的兜底。
- 错误映射：403/429/超时/凭据失效。
- 限流器与熔断器。
- 凭据归属校验、跨用户拒绝。
- 缓存 key 隔离：system vs alpaca、iex vs sip、credential A vs B。

### 10.2 集成测试

- 使用 Paper 凭据跑 AAPL/SPY/BRK.B 的 1D、5m 回测。
- 与 system provider 做价格容忍度对比（例如 |Δclose| ≤ 0.5%），成交量差异单独标注。
- 多标的（50/100）批量回测。
- 429 注入、超时注入、凭据删除注入。
- Agent 回测契约与 OpenAPI 对齐测试。

### 10.3 回归测试

- 默认 system 路径的全部现有测试必须保持通过。
- 现有 `test_equity_quote_freshness.py`、`test_strategy_v2_market_data.py` 等不得回归。
- 缓存命中与失效行为不变（system 路径）。

---

## 11. 分阶段实施与估时

| 阶段 | 内容 | 估时 |
| --- | --- | --- |
| P0 | 方案评审、确认 SIP/范围/降级策略 | 0.5 天 |
| P1 | 适配器 + 凭据解析 + 路由层 + 单元测试 | 3–4 天 |
| P2 | 回测链路（service/market_data/backtest_jobs/API）+ 集成测试 | 3–4 天 |
| P3 | 实盘链路（evaluator/trading_executor/新鲜度）+ 故障测试 | 3–4 天 |
| P4 | 用户设置/迁移、可观测性、文档、灰度 | 2 天 |
| 合计 | | **约 12–15 人天**（含测试与评审） |

建议按开关灰度：

1. 内部测试用户开启，仅回测；
2. 影子模式：同时拉取 Alpaca 与 system，只记录差异，不使用 Alpaca 下单；
3. 小范围实盘；
4. 全量可选。

---

## 12. 风险与待决策项

| 编号 | 决策点 | 建议 |
| --- | --- | --- |
| D1 | 是否购买 Alpaca SIP 订阅 | **已决策：不购买**，仅 IEX；成交量类策略需显式确认并标注失真风险 |
| D2 | 数据源选择粒度 | 支持请求 > 策略 > 用户 > system 四级 |
| D3 | 实盘故障是否回退 system | **不回退**，fail closed，避免口径漂移 |
| D4 | 多凭据选择 | 必须显式 `credential_id`，禁止静默选择 |
| D5 | 是否支持图表 API 切换 | 本期不做 |
| D6 | 1M 月线 | 支持 Alpaca 原生 Month；system 路径现状不完整，需单独确认 |
| D7 | 前端入口 | 本仓库不含前端，需单独排期“策略设置/回测表单”字段 |

---

## 13. 验收标准

1. 默认 system 路径零行为变化，现有测试全绿。
2. 用户可选择 Alpaca 完成日线/分钟线回测，结果包含 provider/feed 元数据。
3. 跨用户凭据不可用；缓存不串租户。
4. 429/403/超时/凭据失效均有明确错误，不静默降级。
5. 实盘 Alpaca 数据断流时策略暂停而非使用旧价下单。
6. 回测规模超限在提交阶段被拒绝。
7. 文档、OpenAPI、Agent 契约同步更新。
8. 监控面板能看到 Alpaca 请求量、错误率、限流与数据质量提示。

---

## 14. 附：本次实测证据摘要

- Alpaca Paper 凭据：3 个，均连接成功。
- 报价：`feed=iex` 200；`feed=sip` 403。
- 日线：`feed=iex` 20 行/30 天；1m：1245 行/3 天；1h：70 行/10 天；1w：52 行/1 年。
- 多标的日线：AAPL/MSFT/SPY 一次请求成功。
- 限流响应头：`X-Ratelimit-Limit: 200`。
- 成交量对比（AAPL 2026-12-11）：Alpaca IEX 1,320,482 vs Yahoo 41,301,200。

---

## 15. P1/P2 文件级实施清单

### 15.1 新增文件

| 文件 | 内容 | 关键约束 |
| --- | --- | --- |
| `app/data_sources/market_data_context.py` | `MarketDataContext` dataclass、`system_context()`、`normalize_context()` | 只放标识，不放密钥 |
| `app/data_sources/alpaca_market_data.py` | `AlpacaMarketDataSource`、`AlpacaMarketDataCredential` | IEX-only、会话过滤、分页、限流 |
| `app/services/market_data_credentials.py` | `resolve_alpaca_credential(user_id, credential_id)`、`clear_credential_cache()` | 归属校验、60s TTL、LRU 128 |
| `app/services/market_data_provider_router.py` | `get_kline` / `get_kline_with_diagnostics` / `get_ticker(s)` | 只路由，不做静默降级 |

### 15.2 修改文件与函数签名

#### `app/services/strategy_v2/market_data.py`

```python
def load_strategy_frame(
    market, symbol, timeframe, start_date, end_date, *,
    market_type=None, exchange_id=None, instrument_id=None,
    api_family=None, required_warmup_bars=0,
    data_context: MarketDataContext | None = None,
) -> pd.DataFrame

def _load_strategy_frame_uncached(
    ..., data_context: MarketDataContext | None = None,
) -> pd.DataFrame

def _shared_frame_key(
    ..., data_context: MarketDataContext | None = None,
) -> str
```

- 缓存 key 末尾追加：`:provider:credential_id:feed:adjustment`。
- `DataSourceFactory.get_kline*` 调用替换为 `provider_router.get_kline*`。
- `data_context` 为空时等价于 `system_context()`，保证现有调用零变化。

#### `app/services/strategy_v2/service.py`

```python
def run(self, *, user_id, ..., market_data_context: MarketDataContext | None = None)
def fetch_frames(self, candidates, frequency, start_date, end_date, *, data_context=None)
def fetch_frequency_frames(self, candidates, frequencies, start_dates, end_date, *, data_context=None)
```

- `run()` 解析请求级 context；未提供时读取策略/用户默认。
- 结果增加 `dataProvider/dataFeed/dataVolumeScope/dataQuality`。

#### `app/services/strategy_runtime/timeframes.py`

```python
def load_live_frequency_frames(
    *, service, candidates, manifest, end_date,
    warn=None, warning_state=None,
    data_context: MarketDataContext | None = None,
) -> dict[str, dict[str, pd.DataFrame]]
```

#### `app/services/trading_executor.py`

```python
@staticmethod
def _live_prices(candidates, *, equity_quotes=None, data_context=None) -> dict[str, float]

@classmethod
def _execution_account_prices(
    cls, candidates, exchange_config, client_holder, *,
    equity_quotes=None, data_context=None,
) -> dict[str, float]
```

- 在 `run_strategy()` 内解析一次 context：

```python
context = resolve_market_data_context(
    user_id=user_id,
    source="strategy",
    strategy_config=trading_config,
)
```

- 传递给：
  - `load_live_frequency_frames(...)`（约 line 859）
  - 初始 `load_strategy_frame(...)`（约 line 803）
  - `runtime_prices()` / `_execution_account_prices(...)`（约 line 920）
- 其他 `_live_prices` 调用点（约 2370、3381、3441）逐一确认是否有 user/strategy 上下文；没有上下文的保持 system。

#### `app/services/backtest_jobs.py`

```python
context = build_market_data_context(
    user_id=int(payload.get("__user_id") or 1),
    payload=payload,
    strategy_config=payload.get("marketData") or {},
)
run_id, result = service.run(..., market_data_context=context)
```

- 校验：`dataProvider=alpaca` 时 `dataCredentialId` 必填、归属正确、`acknowledgeIexDataQuality=true`。
- `dataProvider` 缺省为 `system`，旧请求完全兼容。

#### `app/routes/backtest_center.py`、`app/routes/agent_v1/backtests.py`

- 透传 `dataProvider/dataCredentialId/dataFeed/acknowledgeIexDataQuality`。
- Agent OpenAPI 与对齐测试同步更新。
- 错误码：`marketData.credentialRequired`、`marketData.credentialUnavailable`、`marketData.alpacaSipRequired`、`marketData.iexAcknowledgementRequired`。

#### 配置与迁移

- `app/config/settings.py` + `.env.example`：
  - `ALPACA_MARKET_DATA_ENABLED=false`
  - `ALPACA_MARKET_DATA_DEFAULT_FEED=iex`
  - `ALPACA_MARKET_DATA_MAX_REQUESTS_PER_MIN=150`
  - `ALPACA_MARKET_DATA_CACHE_TTL_SEC=15`
- 新迁移 `migrations/20261212_user_market_data_settings.sql`；同时更新 `migrations/init.sql` 供全新安装使用。

### 15.3 明确不改的文件

- `app/routes/kline.py`、`app/services/kline.py`：图表 API 保持 system，不受影响。
- `app/services/ai_chat.py`、`app/services/fast_analysis.py`、`app/services/market_data_collector.py`：保持 system。
- `app/services/strategy_evolution/evaluator.py`：未传 context 时自动使用 system。

### 15.4 PR 拆分

| PR | 内容 | 可独立合并 |
| --- | --- | --- |
| PR1 | context + Alpaca 适配器 + 凭据解析 + 单测 | 是（无调用方改动） |
| PR2 | provider router + 回测链路 + 回测测试 | 是（默认 system） |
| PR3 | 实盘链路 + 故障/新鲜度测试 | 是（默认 system） |
| PR4 | 用户设置迁移、配置、Agent/OpenAPI、文档 | 是 |

每个 PR 都保持 `ALPACA_MARKET_DATA_ENABLED=false` 时不改变现有行为。

---

## 16. 测试用例清单

### 16.1 适配器与路由

| 测试 | 断言 |
| --- | --- |
| `test_timeframe_mapping` | 1m/3m/5m/15m/30m/1H/4H/1D/1W/1M 映射正确，3m/4H 聚合结果正确 |
| `test_regular_session_filter` | 盘前/盘后 bar 被剔除，半日市不误删 |
| `test_daily_label_normalization` | 日线时间戳归一化为 09:30 ET，周线为周一 |
| `test_iex_only_rejects_sip` | `feed=sip/delayed_sip` 返回 `alpaca_sip_required`，不降级 |
| `test_bars_pagination` | 触发 `next_page_token` 时能取全量 |
| `test_multi_symbol_chunking` | 50/100 标的切分正确，缺失标的逐个兜底 |
| `test_volume_scope_metadata` | 结果固定 `volumeScope=iex`、`consolidated=false` |
| `test_rate_limit_429` | 读取 `Retry-After`、退避、熔断 |
| `test_credential_error_mapping` | 401/403/超时映射为稳定错误码 |

### 16.2 租户与缓存

| 测试 | 断言 |
| --- | --- |
| `test_default_system_unchanged` | 不传 context 时沿用 `DataSourceFactory` |
| `test_provider_precedence` | 请求 > 策略 > 用户 > system |
| `test_credential_ownership_required` | 用户 A 不能使用用户 B 的 credential_id |
| `test_credential_cache_ttl` | 60s 内复用，过期后重新解密 |
| `test_cache_key_isolated` | provider/credential/feed/adjustment 不同则缓存不命中 |
| `test_no_cross_user_frame_cache` | 共享帧缓存不跨用户 |

### 16.3 回测

| 测试 | 断言 |
| --- | --- |
| `test_backtest_alpaca_iex_metadata` | 结果包含 `dataQuality` 且 `feed=iex` |
| `test_backtest_requires_ack` | 未传 `acknowledgeIexDataQuality` 时返回明确错误 |
| `test_backtest_no_fallback` | Alpaca 失败时不回退 system，任务失败 |
| `test_backtest_scale_guard` | 超 bars/标的限制在提交阶段拒绝 |
| `test_agent_backtest_contract` | Agent 旧请求兼容，新字段通过对齐测试 |

### 16.4 实盘

| 测试 | 断言 |
| --- | --- |
| `test_live_context_threaded` | context 传入 frames 与 `_live_prices` |
| `test_live_fail_closed` | Alpaca 失败时暂停，不使用旧价或 system 价 |
| `test_live_no_midrun_switch` | 运行中不允许切换 provider |
| `test_live_freshness` | IEX 时间戳参与现有 16 分钟新鲜度校验 |

### 16.5 回归

- `pytest tests/test_equity_quote_freshness.py tests/test_us_stock_intraday_window.py -q`
- `pytest tests/test_strategy_v2_market_data.py -q`
- `pytest tests/test_ai_agent_contract_alignment.py -q`（若 Agent 契约变更）

---

## 17. IEX-only 验收清单

1. 任何 `feed=sip` 请求都被拒绝，错误码可被前端/Agent 识别。
2. 回测结果、策略日志、监控都带 `feed=iex`。
3. 未确认 IEX 数据质量时不能启用 Alpaca 数据源。
4. 成交量类指标在 UI/Agent 提示中明确标注“非全市场成交量”。
5. 默认 system 路径的所有现有测试保持通过。

---

## 18. PR1 实施记录（2026-12-12）

### 18.1 已完成

| 文件 | 状态 |
| --- | --- |
| `app/data_sources/market_data_context.py` | 新增 |
| `app/data_sources/alpaca_market_data.py` | 新增 |
| `app/services/market_data_credentials.py` | 新增 |
| `tests/test_market_data_context.py` | 新增，8 项 |
| `tests/test_market_data_credentials.py` | 新增，8 项 |
| `tests/test_alpaca_market_data.py` | 新增，20 项 |

未修改任何现有调用方；现有 system 路径零行为变化。

### 18.2 测试结果

- 新增单元测试：**36 passed**
- 相关回归测试：`test_strategy_v2_market_data.py`、`test_equity_quote_freshness.py`、`test_us_stock_intraday_window.py` 共 **84 passed**
- 真实 Alpaca 只读联调（credential id=3）：
  - 1m/3m/5m/15m/30m/1H/4H/1D/1W/1M 均返回数据；
  - 1m 最后一根为 `20:59 UTC`，盘后 bar 已被过滤；
  - 日线标签归一化为 `14:30 UTC`（09:30 ET）；
  - 周线为周一 `05:00 UTC`，月线为月首 `05:00 UTC`；
  - 最新报价 `last=339.27`、`quote_source=alpaca:iex`。

### 18.3 PR1 已知行为

- `3m` 与 `4H` 使用 Alpaca 原生周期，无需聚合。
- `get_ticker` 使用最新成交价，可能包含盘后成交（本次 21:18 UTC）；如需仅常规时段，应改用 1m bar 过滤。
- `get_ticker` 暂不计算 `change/changePercent/previousClose`，实盘只依赖 `last/quote_time`。
- 不支持周期（如 `2H`）返回 `unsupported_timeframe`，不会静默降级为日线。
- `feed=sip/delayed_sip` 由 `MarketDataContext` 拒绝，错误码 `marketData.alpacaSipRequired`。
- 限流默认 150 请求/分钟（`ALPACA_MARKET_DATA_MAX_REQUESTS_PER_MIN`）；PR1 为进程内限流，Redis 分布式限流留到 PR2/PR4。

### 18.4 下一步（PR2）

1. 新增 `provider_router.py`，把 context 接入 `load_strategy_frame`。
2. 三处缓存 key 增加 provider/credential/feed/adjustment。
3. 回测入参与结果元数据（`dataProvider/dataFeed/dataQuality`）。
4. Agent/Backtest OpenAPI 契约与对齐测试。

> 以上 PR2 内容已于同日完成，记录见第 19 节。

---

## 19. PR2 实施记录（2026-12-12）

### 19.1 已完成

| 文件 | 改动 |
| --- | --- |
| `app/services/market_data_provider_router.py` | 新增：system 委托 `DataSourceFactory`；alpaca 走适配器；无静默降级 |
| `app/services/strategy_v2/market_data.py` | `load_strategy_frame` / `_load_strategy_frame_uncached` / `_shared_frame_key` 增加 `data_context`；缓存 key 加 provider/credential/feed/adjustment |
| `app/services/strategy_v2/service.py` | `run` / `fetch_frames` / `fetch_frequency_frames` 透传 context；alpaca 结果写入 `dataProvider/dataFeed/dataQuality` |
| `app/services/backtest_jobs.py` | 新增 `validate_backtest_market_data` / `build_market_data_context`；`run_backtest_job` 传入 context |
| `app/routes/backtest_center.py` | 校验与透传 `dataProvider/dataCredentialId/dataFeed/acknowledgeIexDataQuality`；新增公开错误码 |
| `app/routes/agent_v1/backtests.py` | 字段白名单与提交前校验 |
| `docs/agent/agent-openapi.json` | `BacktestRequest` 增加 4 个可选字段 |

### 19.2 测试结果

- 新增 PR1+PR2 单元测试：**51 passed**
- 相关回归：`test_strategy_v2_market_data.py`、`test_equity_quote_freshness.py`、`test_us_stock_intraday_window.py`、`test_backtest_cache.py` 共 **88 passed**
- Agent 契约对齐测试：**9 passed**
- 真实链路集成：
  - 通过 `load_strategy_frame(..., data_context=alpaca)` 成功加载 AAPL 日线 29 行；
  - 缓存复用耗时约 1ms；
  - 同一窗口的 system 路径独立加载，不受 Alpaca 缓存影响。

### 19.3 PR2 行为约定

- 不传 `dataProvider` 时仍走 system，现有回测请求完全兼容。
- `dataProvider=alpaca` 时必须同时提供：
  - `dataCredentialId`（属于当前用户）
  - `acknowledgeIexDataQuality=true`
  - `dataFeed=iex`（其他值报 `marketData.alpacaSipRequired`）
- 缓存 key 已隔离 `system` 与 `alpaca:<credential>:iex:raw`，不会串租户或串数据源。
- 回测结果仅在 alpaca 模式下增加 `dataProvider/dataFeed/dataQuality`，system 结果结构不变。
- 实盘链路（`load_live_frequency_frames`、`trading_executor`）尚未接入 context，留到 PR3。

### 19.4 下一步（PR3）

1. `load_live_frequency_frames` 增加 context。
2. `trading_executor` 从策略 `trading_config.market_data` 解析 context，传给 frames 与 `_live_prices`。
3. 实盘 fail-closed、新鲜度与“运行中禁止切换 provider”测试。
4. 网格等其它 `_live_prices` 调用点逐一覆盖。

> PR3 已于同日完成，记录见第 20 节。

---

## 20. PR3 实施记录（2026-12-12）

### 20.1 已完成

| 文件 | 改动 |
| --- | --- |
| `app/services/market_data_settings.py` | 新增：从策略 `trading_config.market_data` 解析 provider、credential、feed、IEX 确认；非法配置直接抛错，不回退 system |
| `app/services/strategy_runtime/timeframes.py` | `load_live_frequency_frames` 增加 `data_context`，仅在 alpaca 时向服务传入 |
| `app/services/trading_executor.py` | 启动时解析一次 context；传入实时 frames、`_live_prices`、`_execution_account_prices`、日线价格、网格初始价与 REST 兜底 |
| 兼容性处理 | 仅在 alpaca 时向价格/帧函数传 `data_context`，避免破坏现有测试与自定义 monkeypatch |
| `tests/test_market_data_settings.py` | 新增 6 项 |
| `tests/test_trading_executor_live_market_data.py` | 新增 4 项 |

### 20.2 实盘行为

- 策略启动时解析一次 provider；运行中修改配置不会热切换，必须停止后重启。
- `dataProvider=alpaca` 配置不合法（缺 credential、未确认 IEX、请求 SIP）时：
  - 写入策略错误日志；
  - 直接抛出，策略不进入价格/下单循环（fail closed）。
- Alpaca 数据不可用时：
  - 帧加载抛 `MarketDataUnavailableError`，策略暂停；
  - `_live_prices` 捕获错误后返回空价格，现有新鲜度保护阻止开仓/平仓；
  - 不会回退到 Yahoo/Nasdaq/Finnhub。
- 现有 system 路径零变化。

### 20.3 测试结果

- PR3 新增单元测试：**10 passed**
- PR1–PR3 汇总：**309 passed, 1 skipped**
- 另有 3 个 `test_strategy_v2_live_executor.py` 用例被 **deselect**：
  - 它们断言 0.005 股可下单；
  - 当前工作树已有一处未提交的整股取整改动（`_target_amount` 对 `USStock:` 取 floor），会把这些用例判为不通过；
  - 该失败与 PR1–PR3 无关，用 HEAD 版本的 `trading_executor.py` 运行同样 3 个用例可通过。
- Kafka 连接告警来自测试环境未启动 broker，不影响结果。

### 20.4 下一步（PR4）

1. 用户级默认数据源表与迁移（`qd_user_market_data_settings`）。
2. 开关与默认值写入 `.env.example` / settings。
3. Redis 分布式限流（按 credential_id）。
4. 监控指标与数据质量告警。
5. 文档、Agent 契约和前端字段说明。

---

## 21. PR4 实施记录（2026-12-12）

### 21.1 已完成

| 文件 | 改动 |
| --- | --- |
| `migrations/20261212_user_market_data_settings.sql` | 新增用户默认数据源表 |
| `migrations/init.sql` | 同步 canonical schema |
| `app/services/market_data_settings.py` | 用户设置读取/保存、凭据归属校验、用户默认 → 策略优先级 |
| `app/services/strategy_v2/service.py` | 回测未显式指定 provider 时，USStock-only 策略读取用户默认 |
| `app/services/trading_executor.py` | 实盘解析策略级配置时支持按 `market_category` 回退用户默认 |
| `app/data_sources/alpaca_rate_limit.py` | Redis 令牌桶，按 credential_id 跨进程限流；Redis 不可用时降级本地限流 |
| `app/data_sources/alpaca_market_data.py` | 接入分布式限流；`MIN_INTERVAL_SEC` 留空时按每分钟上限推导 |
| `app/services/market_data_health.py` | 成功/失败/限流计数、最后错误与延迟 |
| `app/services/market_data_provider_router.py` | `ALPACA_MARKET_DATA_ENABLED` kill switch；记录 provider 健康 |
| `app/routes/market.py` | `GET/PUT /api/market/data-source`、`GET /api/market/data-source/health` |
| `.env.example`、`backend_api_python/env.example` | 新增 Alpaca 数据源开关与限流参数 |
| `app/routes/settings.py` | Advanced 设置键加入 Alpaca 参数 |

### 21.2 数据迁移

已在本机 PostgreSQL 执行：

```bash
docker exec -i quantdinger-db psql -U quantdinger -d quantdinger \
  < backend_api_python/migrations/20261212_user_market_data_settings.sql
```

表已创建；测试写入的用户记录已删除，当前 `qd_user_market_data_settings` 为空。

### 21.3 行为

- 用户默认只在 **USStock-only** 回测、或策略 `market_category=USStock` 时生效。
- 优先级：显式请求/策略配置 > 用户默认 > system。
- 策略显式写 `provider=system` 会覆盖用户默认。
- 用户默认写入时校验：
  - credential 属于当前用户；
  - 必须确认 IEX 数据质量；
  - 只允许 `feed=iex`。
- `ALPACA_MARKET_DATA_ENABLED=false` 时，所有 Alpaca 数据请求返回 `provider_disabled`。
- Redis 限流失败开放（仅本地限流），避免 Redis 故障阻断交易。

### 21.4 测试

- PR4 新增单元测试：**14 passed**
- PR1–PR4 汇总：**325 passed, 1 skipped, 3 deselected**
- 3 个 deselect 仍为此前说明的整股取整用例，与 Alpaca 改造无关。
- 真实数据库验证：
  - 用户默认保存/读取/解析正常；
  - 迁移表可正常读写；
  - 测试数据已清理。

### 21.5 剩余事项

1. 前端「策略设置 / 账户设置」入口需要在独立仓库接入 `/api/market/data-source`。
2. 若后续购买 SIP，需要扩展 `MarketDataContext` 的允许 feed 与权限错误映射。
3. 可考虑把 `dataQuality` 提示接入前端回测结果页与策略日志页。
