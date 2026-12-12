# IBKR 模拟盘配置与策略参考

> 最后更新：2026-12-05
> 适用环境：本机 macOS + Docker Desktop + IB Gateway 10.53（原参考）；Windows 11 + Docker Desktop（当前实例，见[第 11 节](#11-windows-本机实例2026-12-05)）
> 账户：`<IBKR_PAPER_ACCOUNT>`（Paper / 模拟盘；Windows 实例为 `DUR358324`）
> 当前策略：`SPY 20-Day MA (Paper)`（id=1，running）

---

## 目录

1. [整体架构](#1-整体架构)
2. [IB Gateway 连接](#2-ib-gateway-连接)
3. [IBKR 凭据与 clientId 分配](#3-ibkr-凭据与-clientid-分配)
4. [美股数据源](#4-美股数据源)
5. [交易策略](#5-交易策略)
6. [常用运维命令](#6-常用运维命令)
7. [关键修复记录](#7-关键修复记录)
8. [故障排查速查表](#8-故障排查速查表)
9. [限制与待办](#9-限制与待办)
10. [文件索引](#10-文件索引)
11. [Windows 本机实例（2026-12-05）](#11-windows-本机实例2026-12-05)

---

## 1. 整体架构

| 组件 | 说明 |
|---|---|
| 前端 | `http://127.0.0.1:8888`（预构建镜像，不在本仓库源码） |
| 后端 API | 容器 `quantdinger-backend`，`:5000` |
| 交易 worker | 容器 `quantdinger-trading-worker-1`，执行策略、下单、持仓同步、执行流 |
| 调度/派发/评估 | `scheduler-worker`、`strategy-dispatcher-worker`、`strategy-evaluator-worker` |
| 数据库 | PostgreSQL（策略、订单、日志、调度命令） |
| Redis | 缓存 / jobs / 命令 |
| Kafka | 事件总线 |
| IB Gateway | 运行在 **宿主机 macOS**，监听 `4002`（模拟盘） |
| 容器访问宿主机 | `host.docker.internal:4002` |

启动 / 重建：

```bash
cd $HOME/QuantInvest/QuantDinger
docker compose up -d --build
```

监控栈（Grafana 3000 / Prometheus 9090 / Alertmanager 9093）：

```bash
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d
```

---

## 2. IB Gateway 连接

### 2.1 登录要求

- API 类型：**IB API**
- 交易模式：**模拟交易**
- 端口：**4002**（Paper Gateway；Live Gateway 是 4001）
- 登录用户名：优先使用 **<IBKR_PAPER_ACCOUNT> 对应的模拟账户用户名**，不要用实盘用户名在模拟模式下登录。

### 2.2 已遇到的登录问题

报错：

> 连接到服务器失败：当前的实盘交易用户有多个与之关联的模拟交易账户。请使用其中一个模拟交易用户名和对应密码登录。

原因：模拟模式用实盘用户名登录，但该实盘账户关联了多个模拟账户，IBKR 无法自动选择。

处理：

1. Client Portal → Settings → Account Configuration → **Paper Trading Account**
2. 找到 **<IBKR_PAPER_ACCOUNT>** 对应的模拟用户名
3. 在 Gateway 用该模拟用户名 + 密码登录
4. 登录后确认 Gateway 暴露的账户是 `<IBKR_PAPER_ACCOUNT>`

### 2.3 单会话限制（重要）

IBKR 每个用户名只允许一个活跃经纪会话：

- 手机 App / 网页端用同一用户名登录，会**立刻踢掉** Gateway；
- Gateway 掉线后，策略启动会报 `strategyV2.connectionFailed`；
- 每日自动重启后，如果同用户名在别处登录过，可能无法自动重登；
- 建议为手机/网页单独创建一个免费的第二用户名，Gateway 专用主用户名。

### 2.4 连接检查

```bash
# 宿主机端口
nc -z 127.0.0.1 4002 && echo OPEN

# 容器到 Gateway
docker exec quantdinger-backend python -c "
import socket
s = socket.create_connection(('host.docker.internal', 4002), timeout=5)
print('container -> 4002 OK'); s.close()"
```

---

## 3. IBKR 凭据与 clientId 分配

### 3.1 当前凭据（数据库 id=1）

| 字段 | 值 |
|---|---|
| exchange_id | `ibkr` |
| ibkr_host | `host.docker.internal` |
| ibkr_port | `4002` |
| ibkr_client_id | `9` |
| ibkr_account | `<IBKR_PAPER_ACCOUNT>` |
| 名称 | `IBKR Paper Gateway` |

查看：

```bash
docker exec quantdinger-backend python -c "
from app.services.exchange_execution import _load_credential_config
print(_load_credential_config(1, 1))"
```

> 注意：IBKR 页面上的「手动连接」是**会话级**的，不会持久化。策略下单必须依赖数据库里的这条凭据。

### 3.2 clientId 分配

| clientId | 归属 | 配置来源 | 生命周期 |
|---|---|---|---|
| 1 | 页面手动连接 | `/api/ibkr/connect` 默认值 | 按需，页面会话 |
| 7 | 凭据未指定 ID 时的兜底 | `IBKR_ORDER_CLIENT_ID`（默认 7） | 当前未使用 |
| 8 | 执行流 supervisor | `IBKR_STREAM_CLIENT_ID`（默认 8） | 常驻，stop 时断开 |
| 9 | 策略业务主会话 | 凭据 id=1 | 每次调用结束强制断开 |
| 10 | 持仓同步 | `IBKR_POSITION_SYNC_CLIENT_ID`（默认 10） | 每 30s 连接一次，用完断开 |

原则：

- 同一 clientId **不能并发**多个连接，否则报 `Error 326 clientId already in use`；
- 页面手动连接（1）不要和策略占用的 ID 混用；
- 所有创建 client 的调用必须在 `finally` 里 `disconnect()`。

### 3.3 排查某个 clientId 是否被占用

```bash
docker exec quantdinger-backend python -c "
from ib_insync import IB
ib = IB()
try:
    ib.connect('host.docker.internal', 4002, clientId=9, readonly=True, timeout=8)
    print('9 free'); ib.disconnect()
except Exception as e:
    print('9', type(e).__name__, str(e)[:80])
"
```

> clientId 8 探测超时属于正常现象：执行流 supervisor 常驻占用。

---

## 4. 美股数据源

QuantDinger 的美股数据与 IBKR 行情**相互独立**：策略信号使用 QuantDinger 自己的数据源，IBKR 行情只用于 IBKR 页面展示和执行参考。

### 4.1 数据链路

| 用途 | 优先级（从高到低） |
|---|---|
| 报价 | Finnhub → Nasdaq（stocks → etf）→ Yahoo chart → yfinance fast_info；Yahoo 批量仅作兜底 |
| K 线 | Yahoo chart → Nasdaq（日内 / 历史）→ yfinance → Finnhub（仅 1D） |

实现文件：`backend_api_python/app/data_sources/us_stock.py`

### 4.2 当前实测（2026-12-03，中国大陆网络）

| Provider | 接口 | 成功率 | 延迟 | 结论 |
|---|---|---|---|---|
| Nasdaq | 报价 | 10/10 | avg 0.43s，p95 0.56s | ✅ 稳定 |
| Nasdaq | 1D K 线 | 5/5 | avg 0.45s | ✅ 稳定 |
| Yahoo/yfinance | 报价 | 0/3 | 1–4s 后 403 | ❌ 中国大陆不可用 |
| yfinance | 批量 | 0/1 | >50s | ❌ 不可用 |
| Finnhub | 报价 | — | 0s（未初始化） | ⚠️ `.env` 的 `FINNHUB_API_KEY` 为空 |

结论：

- **Yahoo 自 2021-11-01 起封锁中国大陆**，返回 403 页面，不是偶发超时；
- 当前实际可用的是 **Nasdaq 公共接口**；
- Finnhub 只要填入免费 key 就会自动成为第一优先级，无需改代码。

### 4.3 已修复的数据问题

1. **ETF 支持**（`SPY`/`QQQ`）
   Nasdaq 公共接口对 ETF 需要 `assetclass=etf`，原代码只查 `stocks`，导致 SPY 数据为空。
   现在先查 `stocks`，无结果自动回退 `etf`。

2. **日线日期错位**
   容器时区是 `Asia/Shanghai`，Nasdaq 日期按本地时区解析会把 K 线推到前一天，导致
   `latest closed candle is not ready`。
   已固定按 **UTC** 解析日期。

3. **策略帧缓存**
   策略帧缓存键从 `confirmed-candle-calendar-v3` 升到 `v4`，避免旧的错误帧继续命中。

4. **K 线缓存时效**
   `KlineCache` 对日线 TTL 为 24h，修改数据逻辑后需等待过期或提升缓存版本号。

### 4.4 IBKR 行情现状

| 项 | 状态 |
|---|---|
| 连接 / 账户 / 持仓 / 挂单 / 成交 | ✅ 正常 |
| 历史行情 | ✅ 正常（AAPL 1D 可取） |
| 延迟报价 | ✅ 正常（15–20 分钟） |
| 实时报价 | ❌ 未订阅（错误 354 / 10167） |

如果需要 IBKR API 实时行情：

1. Client Portal（实盘账号登录）→ Settings → Account Configuration → Paper Trading Account → 勾选 **Share real-time market data subscriptions with paper trading account**（最长 24h 生效）
2. Settings → Market Data Subscriptions → 齿轮 → 签署 **Market Data API Acknowledgement**
3. 订阅实时行情（非专业）：
   - Cboe One L1 ≈ $1/月，或
   - US Securities Snapshot & Futures Value Bundle ≈ $10/月 + Add-On Streaming Bundle ≈ $4.50/月
4. 重启 IB Gateway

> 官方宣传的 Cboe One / IEX 免费非合并行情主要用于 TWS / Client Portal 展示；通过 API 使用通常仍需交易所授权和 API 确认书。

---

## 5. 交易策略

### 5.1 策略信息

| 字段 | 值 |
|---|---|
| 策略 id | `1` |
| 名称 | `SPY 20-Day MA (Paper)` |
| 源码 id / 版本 | `1` / `1` |
| 类型 | StrategyV2，单标的 |
| 市场 / 标的 | USStock / `SPY` |
| 周期 | `1d`（日线） |
| 执行模式 | `live`（路由到 IBKR 模拟盘） |
| 初始资金 | `$10,000` |
| 凭据 | ID=1（IBKR Paper Gateway） |
| 状态 | running |

### 5.2 策略源码

```python
"""SPY 20-Day Moving Average
Trades a long-only SPY regime from completed daily bars.
"""

# @param period int 20 Moving-average period range=5:100:5
# @param target_pct float 0.95 Target portfolio weight range=0.1:1.0:0.05


def initialize(context):
    g.symbol = "USStock:SPY"
    context.set_universe([g.symbol])
    context.subscribe(
        frequency="1d",
        fields=["open", "high", "low", "close", "volume"],
    )
    context.set_warmup(120)
    context.set_benchmark("USStock:SPY")


def handle_data(context, data):
    period = int(context.params.get("period", 20))
    target_pct = float(context.params.get("target_pct", 0.95))
    bars = get_history(period + 1, "1d", "close", g.symbol)
    if len(bars) < period:
        return
    price = float(bars["close"].iloc[-1])
    average = float(bars["close"].tail(period).mean())
    position = get_position(g.symbol)
    desired = target_pct if price > average else 0.0
    if desired > 0 and position.amount <= 0:
        order_target_percent(g.symbol, desired, reason="ma_long_entry", stop_loss_pct=0.05)
    elif desired == 0 and position.amount > 0:
        order_target_percent(g.symbol, 0.0, reason="ma_long_exit")
```

逻辑：收盘价高于 20 日均线时开多（目标仓位 95%，5% 止损），低于均线则清仓。

### 5.3 运行行为

- 每个交易日收盘后评估最新一根日线；
- 美股非交易时段日志会显示：
  `Equity strategy execution paused (equity_market_closed)`
- 美股交易时间（北京时间）：约 **22:30–05:00**（冬令时）/ **21:30–04:00**（夏令时）。

### 5.4 已产生的模拟成交

| 订单 | 时间（北京时间） | 内容 | 结果 |
|---|---|---|---|
| 手动测试 `AUTOTEST-PAPER-1` | 2026-12-03 22:30:08 | BUY 1 AAPL 市价 | 成交 @ $348.10 |
| 策略单 pending id=4 | 2026-12-03 22:54:19 | BUY 12 SPY 市价 | 成交 @ $735.19，均价成本 735.27 |
| 手动测试 `PAPER-GW-TEST-1` | 2026-12-04 21:12 | BUY 1 AAPL 市价 | 已提交后撤销 |

当前模拟持仓（截至 2026-12-04）：AAPL 252、MSFT 182、TSLA 224、**SPY 12**。

### 5.5 策略启动链路

```
策略部署（StrategyV2，status=stopped）
  → update_strategy_status(id, 'running')
  → StrategyCommandClient.start_strategy(id)       # 写入 qd_strategy_commands
  → trading-worker 领取命令
  → 预检（IBKR 连接、账户）
  → 获取日线历史（数据源）
  → 评估 handle_data
  → 生成 order intent
  → pending_order_worker 下单
  → 成交后写 strategy_order_fills / 持仓
```

### 5.6 策略源码保存位置

**源码不在仓库文件里，而是保存在 PostgreSQL。**

| 表 | 作用 |
|---|---|
| `qd_script_sources` | 当前源码与元数据（id=1，name、description、code、asset_type、status、metadata） |
| `qd_script_source_versions` | 不可变的版本快照（id=1，source_id=1，version_no=1，code、param_schema、metadata） |
| `qd_strategies_trading` | 部署记录，`source_version_id=1` 固定引用一个版本 |

当前策略的关联关系：

```
qd_strategies_trading.id = 1
  ├─ source_version_id = 1
  └─ trading_config:
       ├─ script_source_id = 1
       ├─ script_source_version_id = 1
       └─ strategy_manifest（部署时编译的清单快照）
          ↓
qd_script_source_versions.id = 1  → code（真正被运行时加载的源码）
```

说明：

- 每次保存/修改源码会新增一条 `qd_script_source_versions` 记录；
- **已部署策略固定使用其 `source_version_id`**，修改源码不会自动影响运行中的策略，需要重新部署以绑定新版本；
- 运行时通过 `_load_source()` 从 `qd_script_source_versions` 读取代码，再用 `inspect_strategy_v2` 编译 manifest。

查看源码：

```bash
# 版本列表
docker exec quantdinger-backend python -c "
from app.utils.db import get_db_connection
with get_db_connection() as db:
    cur = db.cursor()
    cur.execute('SELECT id, source_id, version_no, length(code) AS code_len, created_at FROM qd_script_source_versions ORDER BY id')
    print(cur.fetchall())
    cur.close()"

# 打印当前部署版本的全部代码
docker exec quantdinger-backend python -c "
from app.services.script_source import get_script_source_service
v = get_script_source_service().get_version(1, user_id=1)
print(v['code'])"
```

修改源码流程：

1. 在 Strategy IDE 编辑并保存（生成新版本）；
2. 重新部署/保存部署，使 `qd_strategies_trading.source_version_id` 指向新版本；
3. 重启策略（或由 worker handoff）使新代码进入 runtime。

### 5.7 调用过程与触发机制

#### 启动与运行时初始化

```
POST /api/strategies/1/start
  → qd_strategies_trading.status = running
  → StrategyCommandClient.start_strategy(1)
      → qd_strategy_commands 插入 start 命令（durable，可重试）
  → trading-worker 的 TradingWorker 领取命令（命令租约）
  → executor.start_strategy(1)
      → _load_strategy()        读取 qd_strategies_trading
      → _load_source()          从 qd_script_source_versions 读取 code
      → inspect_strategy_v2()   编译 manifest（markets / instruments / warmup）
      → 解析标的 + 预热历史（SPY 120 根日线）
      → 获取 runtime lease（qd_strategy_runtime_leases，带 fencing token）
      → 进入 _run_strategy_loop()
```

运行时租约：

- owner 是 worker 进程 ID，心跳约每 30 秒续约；
- `runtime_guard` 每次执行前校验 fencing token，防止旧 worker 继续下单；
- worker 重启时日志会出现 `Strategy runtime handoff requested`，新 worker 接管。

#### 触发方式选择

运行时启动时会根据策略配置计算 `trigger`：

| 条件 | trigger |
|---|---|
| 日线 + USStock/HKStock + live + 无 schedule 回调 | **`runtime_poll`**（本策略） |
| 支持 bar close 事件（非日线权益、无 daily policy） | `bar_close_event` |
| 源码声明了 schedule 回调（daily/weekly/monthly） | `wall_clock_schedule` |

日志中可直接确认：

```
Strategy runtime ready: instruments=1, timeframe=1d, mode=live, trigger=runtime_poll
```

#### `runtime_poll` 的具体行为（当前策略）

- 轮询间隔：`trading_config.data_poll_seconds`，默认 **5 秒**（范围 1–30）；
- 每次轮询比较“最近一个已完成的交易会话”（`equity_daily_execution_session`）与
  `last_signal_bar_token`；
- **只有出现新的已收盘日线时才触发评估**，所以日线策略每天最多评估一次，
  不是每 5 秒重算；
- 首次启动时 `initial_frames_pending=True`，会用最近一个已完成会话立即评估一次
  （这就是 2026-12-03 22:54 启动后马上买入 12 股 SPY 的原因）；
- 非交易时段会记录：
  `Equity strategy execution paused (equity_market_closed)`，
  开盘后恢复信号与保护单评估。

评估成功后日志：

```
Daily signal evaluated: session=2026-12-02, instruments=1, intents=1, broker=ibkr
Order queued: open_long SPY quantity=12.92 pending_id=4 ...
Trade executed: open_long SPY filled=12.000000 @ 735.190000 (exchange=ibkr)
```

#### 事件驱动路径（其他策略）

当满足 `event_driven_bars` 条件时：

- 进程内：`BarCloseClock` 订阅 `BarStreamKey`，收盘事件唤醒对应策略的循环
  （`bar_event_pending`）；
- 分布式：`STRATEGY_EXTERNAL_BAR_TRIGGERS_ENABLED=true` 时由分布式 host 消费 Kafka 事件；
- Kafka 链路：

```
MarketBarClosedV1
  → strategy-dispatcher-worker    （映射到策略分片，生成评估批次）
  → StrategyEvaluationBatchV1
  → strategy-evaluator-worker     （分片 fencing，唤醒对应 runtime）
  → trading-worker 执行 handle_data / 下单
```

#### 下单执行

```
handle_data / signal 评估
  → StrategyV2OrderGateway.submit()
      → 幂等键（run + strategy + client_order_id）
      → strategy_order_intents
      → pending_orders
  → pending_order_worker（每 1s 轮询）
      → create_client（IBKR clientId 9，finally 断开）
      → IBKRClient.place_market_order / place_limit_order / place_bracket_order
      → 成交回写 strategy_order_fills / 持仓 / 通知
```

#### 重启与容错

- worker 启动时 `restore_running_strategies()` 会重新拉起所有 `status=running` 的策略；
- 命令与租约都在数据库里，worker 崩溃后新实例可续接；
- `qd_strategy_commands` 支持重试；运行时租约和 fencing token 防止重复执行；
- 策略因异常自动停止时会写 `Auto-stopped (...)` 日志，需检查对应错误。

---

## 6. 常用运维命令

### 6.1 查看策略状态与日志

```bash
docker exec quantdinger-backend python -c "
from app.utils.db import get_db_connection
with get_db_connection() as db:
    cur = db.cursor()
    cur.execute('SELECT id, status FROM qd_strategies_trading WHERE id=1')
    print('strategy:', cur.fetchone())
    cur.execute('SELECT owner_id, heartbeat_at, lease_expires_at FROM qd_strategy_runtime_leases')
    print('lease:', cur.fetchall())
    cur.execute('SELECT id, status, amount, filled, avg_price, last_error FROM pending_orders ORDER BY id DESC LIMIT 5')
    print('orders:', cur.fetchall())
    cur.execute('SELECT level, message, timestamp FROM qd_strategy_logs WHERE strategy_id=1 ORDER BY id DESC LIMIT 20')
    for r in cur.fetchall():
        print(r['timestamp'], r['level'], r['message'][:180])
    cur.close()
"
```

### 6.2 启动策略

```bash
docker exec quantdinger-backend python -c "
from app.services.strategy import get_strategy_service
from app.services.strategy_command_client import StrategyCommandClient
svc = get_strategy_service()
c = StrategyCommandClient()
svc.update_strategy_status(1, 'running', user_id=1)
print('queued:', c.start_strategy(1))
print('wait:', c.wait_strategy_running(1, timeout=40))
print('lease:', c.is_running(1))
"
```

### 6.3 停止策略

```bash
# 只停止，保留持仓
docker exec quantdinger-backend python -c "
from app.services.strategy_command_client import StrategyCommandClient
c = StrategyCommandClient()
print(c.stop_strategy_with_policy(1, close_positions=False))"

# 停止并平仓
docker exec quantdinger-backend python -c "
from app.services.strategy_command_client import StrategyCommandClient
c = StrategyCommandClient()
print(c.stop_strategy_with_policy(1, close_positions=True))"
```

### 6.4 验证 IBKR 连接与账户

```bash
docker exec quantdinger-backend python -c "
from app.services.exchange_execution import _load_credential_config
from app.services.live_trading.factory import create_ibkr_client
cfg = _load_credential_config(1, 1)
c = create_ibkr_client(cfg)
try:
    print(c.get_connection_status())
    print('positions:', [(p.get('symbol'), p.get('quantity')) for p in c.get_positions()])
    print('quote:', c.get_quote('SPY'))
finally:
    c.disconnect()
"
```

### 6.5 测试一笔模拟单（1 股 AAPL，市价）

```bash
docker exec quantdinger-backend python -c "
from app.services.exchange_execution import _load_credential_config
from app.services.live_trading.factory import create_ibkr_client
cfg = _load_credential_config(1, 1)
c = create_ibkr_client(cfg)
try:
    r = c.place_market_order('AAPL', 'buy', 1, 'USStock', client_order_id='MANUAL-TEST')
    print(r.success, r.order_id, r.status, r.message)
    c._ib.sleep(2)
    s = c.get_order_status(r.order_id)
    print(s.status, s.filled, s.avg_price)
    if s.status not in ('Filled', 'Cancelled', 'Inactive'):
        print('cancel:', c.cancel_order(r.order_id))
finally:
    c.disconnect()
"
```

> 美股开盘前市价单会停在 `PreSubmitted`（DAY 单），开盘后成交；不需要时记得撤销。

### 6.6 服务与日志

```bash
docker compose ps
docker logs --tail 100 quantdinger-trading-worker-1
docker logs --tail 100 quantdinger-backend
```

---

## 7. 关键修复记录

| 日期 | 问题 | 修复 |
|---|---|---|
| 12-03 | 模拟单被拒：`10243 不能通过 API 下达小数股委托单` | IBKR 适配器对股票数量**向下取整为整数股**（`IBKRClient._normalize_stock_quantity`） |
| 12-03 | 已成交订单查询 `filled=0 / avgFillPrice=0` | 从 `reqExecutions()` 按 orderId/permId/orderRef 反查成交 |
| 12-03 | 策略反复被 `position_sync_client` 自动停止 | 持仓同步使用独立 clientId 10，且**每轮强制 disconnect**；兜底对账路径同样处理 |
| 12-03 | SPY（ETF）无 K 线数据 | Nasdaq `assetclass=stocks → etf` 回退 |
| 12-03 | 日线日期错位（容器 TZ 导致） | Nasdaq 历史日期固定按 UTC 解析 |
| 12-03 | 策略帧缓存命中旧错误数据 | 缓存版本 v3 → v4 |
| 12-03 | 美股报价先走 yfinance 导致 30s 超时 | 批量报价改为 Finnhub/Nasdaq 优先，Yahoo 批量仅兜底 |
| 12-04 | pending order worker / 凭据测试接口创建 client 后不断开，导致 326 和策略被停 | 按调用边界跟踪 client，在 `finally` 中统一 disconnect |

涉及文件：

- `backend_api_python/app/data_sources/us_stock.py`
- `backend_api_python/app/services/strategy_v2/market_data.py`
- `backend_api_python/app/services/pending_order_position_sync.py`
- `backend_api_python/app/services/pending_order_worker.py`
- `backend_api_python/app/services/ibkr_trading/client.py`
- `backend_api_python/app/services/strategy.py`
- `backend_api_python/app/routes/credentials.py`

测试：

- `backend_api_python/tests/test_ibkr_order_status.py`
- `backend_api_python/tests/test_equity_quote_freshness.py`
- `backend_api_python/tests/test_pending_order_worker_live_sync.py`

---

## 8. 故障排查速查表

| 现象 | 可能原因 | 处理 |
|---|---|---|
| `Error 326 clientId already in use` | 同一 clientId 有残留会话 | 检查 3.2 的分配；重启 trading worker 释放会话 |
| `Error 10243 不能通过 API 下达小数股委托单` | 数量为小数 | 已由适配器取整；若仍出现，检查是否绕过适配器 |
| `Error 10349 委托单生效时间设置为 DAY` | 提示性信息，不是失败 | 忽略 |
| `Error 2110 TWS 与服务器连接中断` | Gateway 掉线 / 网络 | 重新登录 Gateway；检查是否被手机/网页踢下线 |
| `Error 354 / 10167 未订阅市场数据` | 无实时行情权限 | 使用延迟数据；按 4.4 订阅 |
| `strategyV2.connectionFailed` | Gateway 未监听（登录界面）、clientId 冲突、账户错误 | 先 `nc -z 127.0.0.1 4002`，再探测 clientId |
| Gateway 登录报「有多个关联模拟账户」 | 实盘用户名在模拟模式登录 | 改用 <IBKR_PAPER_ACCOUNT> 的模拟用户名 |
| yfinance 超时 / `HTTP 403` | Yahoo 封锁中国大陆 | 使用 Nasdaq/Finnhub；已自动回退 |
| `latest closed candle is not ready` | 日线未收盘 / 日期错位 / 缓存旧帧 | 等待收盘；确认时区和缓存版本 |
| 前端点击无反应 | 浏览器缓存旧版前端 | `Cmd+Shift+R` 清缓存 |

---

## 9. 限制与待办

1. **仅用于模拟盘**：当前账户是 `<IBKR_PAPER_ACCOUNT>`（Paper）。实盘需切换 Gateway 端口 4001 并使用实盘账户，务必先做风险评估。
2. **IBKR 实时行情未订阅**：目前只有延迟行情。
3. **Finnhub 未配置**：`.env` 的 `FINNHUB_API_KEY` 为空；填入免费 key 后报价会自动优先走 Finnhub。
4. **单用户名登录限制**：手机/网页与 Gateway 不能同时使用同一用户名。
5. **策略只有一个日线标的**：如需多标的或日内策略，需新增 StrategyV2 源码并重新回测/部署。
6. **加密账户快照路径**仍有少量未 disconnect 的调用（无 clientId 会话数限制），不影响 IBKR。
7. `AGENT_LIVE_TRADING_ENABLED=false`：AI Agent 通道的 live 单仍为纸面模式；普通策略自动交易不受影响。

---

## 10. 文件索引

| 内容 | 路径 |
|---|---|
| 本文件 | `User_Chris/IBKR模拟盘配置与策略参考.md` |
| 美股数据源 | `backend_api_python/app/data_sources/us_stock.py` |
| IBKR 客户端 | `backend_api_python/app/services/ibkr_trading/client.py` |
| IBKR 路由 | `backend_api_python/app/routes/ibkr.py` |
| 交易工厂（clientId） | `backend_api_python/app/services/live_trading/factory.py` |
| 持仓同步 | `backend_api_python/app/services/pending_order_position_sync.py` |
| 挂单 worker | `backend_api_python/app/services/pending_order_worker.py` |
| 策略运行时数据 | `backend_api_python/app/services/strategy_v2/market_data.py` |
| 策略服务 | `backend_api_python/app/services/strategy.py` |
| 凭据接口 | `backend_api_python/app/routes/credentials.py` |
| 策略开发指南 | `docs/trading/STRATEGY_DEV_GUIDE.md` |
| 实盘安全说明 | `docs/trading/LIVE_TRADING_SAFETY.md` |

---

## 11. Windows 本机实例（2026-12-05）

> 本节记录 Windows 11 + Docker Desktop 上的实际落地状态，与前面的 macOS 参考并存。
> 仓库路径：`e:\Quant\TriUnity_Quant_Codex\QuantDinger`。

### 11.1 环境与账户

| 项 | 值 |
|---|---|
| 宿主机 | Windows 11 Pro for Workstations |
| Shell / Docker | Git Bash + Docker Desktop |
| IB Gateway | 宿主机运行，监听 `4002` |
| 容器访问 | `host.docker.internal:4002` ✅ |
| 模拟账户 | `DUR358324`（NetLiquidation ≈ $1,001,674） |
| 仓库路径 | `e:\Quant\TriUnity_Quant_Codex\QuantDinger` |
| 构建区域 | `.env` 中 `BUILD_REGION=cn`（直连 PyPI 会 TLS 重置） |

### 11.2 已写入的凭据与策略

| 对象 | 值 |
|---|---|
| 凭据 id | `1` |
| 名称 | `IBKR Paper Gateway` |
| exchange_id | `ibkr` |
| ibkr_host | `host.docker.internal` |
| ibkr_port | `4002` |
| ibkr_client_id | `9` |
| ibkr_account | `DUR358324` |
| 源码 id / 版本 | `1` / `1` |
| 策略 id | `1` |
| 策略名 | `SPY 20-Day MA (Paper)` |
| 状态 | running |
| 执行模式 | live → IBKR 模拟盘 |
| 初始资金 | `$10,000` |
| 参数 | `period=20`，`target_pct=0.95` |

启动后日志：

```
Strategy runtime ready: instruments=1, timeframe=1d, mode=live, trigger=runtime_poll
Equity strategy execution paused (equity_market_closed); protection and signals will be re-evaluated during regular trading hours.
```

当前信号（2026-12-04 收盘）：SPY `728.08` < SMA20 `734.08`，目标仓位为 0，启动不会下单。

### 11.3 clientId 分配（Windows 实例）

| clientId | 归属 | 来源 |
|---|---|---|
| 1 | 页面手动连接 | `/api/ibkr/connect` 默认 |
| 7 | 凭据未指定 ID 时兜底 | `IBKR_ORDER_CLIENT_ID` |
| 8 | 执行流 supervisor | `IBKR_STREAM_CLIENT_ID` |
| 9 | 策略业务主会话 | 凭据 id=1 |
| 10 | 持仓同步 | `IBKR_POSITION_SYNC_CLIENT_ID`（本实例已修复） |

### 11.4 本实例补的代码修复

本仓库基线缺少第 7 节的部分修复，已补齐：

1. **持仓同步独立 clientId + 每轮断连**
   `backend_api_python/app/services/pending_order_position_sync.py`
   - 持仓同步改用 clientId `10`（`IBKR_POSITION_SYNC_CLIENT_ID`，默认 10）；
   - 每个策略每轮结束在 `finally` 中 `disconnect()`。

2. **下单与成交同步断连**
   `backend_api_python/app/services/pending_order_worker.py`
   - IBKR 下单执行后断开；
   - 成交/费用同步结束时断开。

3. **SPY 数据回退与日期**
   `backend_api_python/app/data_sources/us_stock.py`
   - Nasdaq 历史数据增加 `assetclass=stocks → etf` 回退（SPY/QQQ）；
   - Nasdaq 日期固定按 UTC 解析，避免容器时区把 K 线推到前一天。

4. **小数股取整**
   本仓库已由策略运行时 `_round_to_lot`（美股 `lot_size=1.0`）向下取整，无需额外移植 `_normalize_stock_quantity`。

5. **IBKR 延迟报价回退**
   `backend_api_python/app/services/ibkr_trading/client.py`
   - 未订阅实时行情时，`get_quote()` 先按实时请求；若返回为空（IBKR 用 `NaN` 表示缺失），自动切换 `reqMarketDataType(3)` 重试一次，返回延迟报价；
   - 修复后 SPY/AAPL/MSFT/TSLA/QQQ 均可取到延迟 `last/close/high/low/volume`，与 QuantDinger 数据源一致。

实测结果：

- 修复前同 clientId 第二次连接报 `Error 326 clientId already in use`；
- 修复后 clientId 9/10 可共存，`disconnect()` 后立即可重连；
- worker 日志可见 clientId=10 连接后约 1 秒内 `IBKR disconnected`；
- 相关后端测试 172 个通过（IBKR 订单状态、挂单同步、持仓同步、行情新鲜度、策略行情）；
- Nasdaq 回退可直接取到 SPY 日线，2026-12-04 收盘 `728.08` 与 Yahoo 一致。

> 代码改动尚未提交。后端源码是烤进镜像的，改动需重建后生效：
> `docker compose build backend && docker compose up -d`。

### 11.5 Windows 下的验证命令

```bash
# 宿主端口（PowerShell，Git Bash 下 nc 不一定可用）
powershell -NoProfile -Command "Test-NetConnection -ComputerName 127.0.0.1 -Port 4002 -InformationLevel Quiet"

# 容器到 Gateway
docker exec quantdinger-backend python -c "
import socket
s = socket.create_connection(('host.docker.internal', 4002), timeout=5)
print('container -> 4002 OK'); s.close()"

# 读取账户（只读探测）
docker exec quantdinger-backend python -c "
from ib_insync import IB
ib = IB()
ib.connect('host.docker.internal', 4002, clientId=99, readonly=True, timeout=10)
print('accounts:', ib.managedAccounts())
print(ib.accountSummary('NetLiquidation'))
ib.disconnect()"

# 后端 / 前端健康
curl -s -o /dev/null -w "backend=%{http_code}\n" http://127.0.0.1:5000/api/health
curl -s -o /dev/null -w "frontend=%{http_code}\n" http://127.0.0.1:8888/
```

> Git Bash 会把 `docker exec ... /app/...` 里的绝对路径转换成 Windows 路径；需要容器内绝对路径时加 `MSYS_NO_PATHCONV=1`。

### 11.6 Windows 实例限制

- `FINNHUB_API_KEY` 为空；填入免费 key 后报价会自动优先走 Finnhub。
- IBKR 实时行情未订阅；休市时段报价可能为空，策略信号不依赖 IBKR 行情。
- 本机 Yahoo 目前可用；Nasdaq ETF 回退已补，SPY 具备双数据通道。
- 仍为单个日线标的；多标的或日内策略需另建源码并重新回测/部署。
- 策略进程与 Gateway 都在本机，需保持本机不休眠。

---

*本文件用于个人运维参考，不包含任何密钥或密码。*
