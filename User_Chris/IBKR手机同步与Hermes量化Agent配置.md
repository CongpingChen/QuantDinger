# IBKR 手机同步 + Hermes 量化 Agent 配置参考

> 最后更新：2026-12-05
> 适用环境：macOS + Docker Desktop + IB Gateway 10.53 + Tailscale + Hermes Agent v0.23.6
> 账户：`<IBKR_PAPER_ACCOUNT>`（IBKR Paper / 模拟盘）
> 相关文档：[IBKR模拟盘配置与策略参考](./IBKR模拟盘配置与策略参考.md)

---

## 目录

- [第一部分：IBKR 持仓与交易同步到手机](#第一部分ibkr-持仓与交易同步到手机)
  - [1. 核心原则](#1-核心原则)
  - [2. 整体架构](#2-整体架构)
  - [3. 手机访问 H5（Tailscale）](#3-手机访问-h5tailscale)
  - [4. H5 账户概览与持仓数据修复](#4-h5-账户概览与持仓数据修复)
  - [5. 买卖事件推送到手机（可选）](#5-买卖事件推送到手机可选)
  - [6. IBKR 连接稳定性修复](#6-ibkr-连接稳定性修复)
  - [7. 手机侧验证清单](#7-手机侧验证清单)
- [第二部分：Hermes 三 Agent 量化交易配置](#第二部分hermes-三-agent-量化交易配置)
  - [8. 角色与权限](#8-角色与权限)  
  - [9. 整体架构](#9-整体架构)
  - [10. 签发 Agent Token](#10-签发-agent-token)
  - [11. 启动 MCP 实例](#11-启动-mcp-实例)
  - [12. 配置 Hermes Profile](#12-配置-hermes-profile)
  - [13. Hermes 单网关迁移](#13-hermes-单网关迁移)
  - [14. 日常使用与工作流](#14-日常使用与工作流)
  - [15. 安全边界](#15-安全边界)
  - [16. 验证记录](#16-验证记录)
- [第三部分：运维速查](#第三部分运维速查)
  - [17. 健康检查](#17-健康检查)
  - [18. 重启与重建](#18-重启与重建)
  - [19. 凭证与轮换](#19-凭证与轮换)
  - [20. 文件与配置索引](#20-文件与配置索引)
  - [21. 注意事项与待办](#21-注意事项与待办)

---

# 第一部分：IBKR 持仓与交易同步到手机

## 1. 核心原则

**不要在手机 IBKR App 上登录同一个模拟盘账号。** IBKR 每个用户名只允许一个活跃经纪会话，手机登录会把本机 IB Gateway 挤下线。

手机看持仓、收成交通知的正确方式：

- **手机看数据** → 浏览器打开 QuantDinger 移动端 H5，经 Tailscale 访问本机；
- **手机收事件** → 企业微信/飞书/钉钉群机器人 Webhook（出站推送）；
- **IBKR 登录** → 只留本机 IB Gateway。

> 企业微信**群机器人**是单向的，只能发、不能收。要用手机"聊天改策略"，用 H5 或后续的 Agent Gateway，不要指望群机器人回传。

---

## 2. 整体架构

```
IB Gateway (macOS 宿主机, :4002)
        │ host.docker.internal:4002
        ▼
backend (Docker, :5000) ── PostgreSQL (qd_strategy_positions / 交易记录)
        │
        ├── 前端 Web  :8888
        ├── 移动端 H5 :8889  ← nginx 同源代理 /api
        └── MCP       :7800 / :7801 / :7802  → Hermes Agent

手机 ──Tailscale──▶ <TAILSCALE_IP> / <HOSTNAME>:8889
```

关键点：

- H5 不直连 IBKR，只读 backend 的 API；backend 已把 IBKR 持仓同步进 PostgreSQL。
- 手机不登录 IBKR，因此不会挤掉 Gateway。
- 推送走 Webhook，控制走 H5 或 Agent。

---

## 3. 手机访问 H5（Tailscale）

### 3.1 服务端配置

`.env`：

```ini
MOBILE_HOST=0.0.0.0
MOBILE_PORT=8889
```

重建：

```bash
cd $HOME/QuantInvest/QuantDinger
docker compose up -d mobile
```

验证本机可访问：

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8889/
curl -s -o /dev/null -w "%{http_code}\n" http://<TAILSCALE_IP>:8889/
```

### 3.2 Tailscale

```bash
tailscale status
tailscale ip -4          # <TAILSCALE_IP>
```

MagicDNS 名称：`<MAGICDNS_NAME>`

手机端：

1. 安装并打开 Tailscale，登录同一账号（`<TAILSCALE_ACCOUNT>`），连接。
2. Safari 打开：
   - `http://<TAILSCALE_IP>:8889`
   - 或 `http://<HOSTNAME>:8889`（MagicDNS）
3. 分享菜单 → **添加到主屏幕**，当 PWA 用。

### 3.3 注意事项

- **Mac 不能休眠**：H5、IB Gateway、交易 worker 都在这台机器上。用 `caffeinate -s` 或系统设置里防止自动休眠。
- Tailscale 是 WireGuard 加密隧道，H5 走 HTTP 也可以；传输本身是加密的。
- `0.0.0.0` 也会让局域网可访问（如 `<LAN_IP>:8889`）。只走 Tailscale 的话可以绑 `<TAILSCALE_IP>`，但 Tailscale 重启换 IP 时容器会起不来，默认建议保持 `0.0.0.0`。

---

## 4. H5 账户概览与持仓数据修复

### 4.1 首页"请求的资源不存在"

**现象**：手机打开 H5 首页提示「请求的资源不存在」，后端日志里 `/api/community/*` 全是 404。

**原因**：移动端 `/` 和 `/home` 都重定向到 `/market`（指标市场），而 `.env` 里 `MARKETPLACE_ENABLED=false`，后端对 `/api/community/*` 返回 404 `marketplace_disabled`；移动端把 404 统一显示成「请求的资源不存在」。

**修复**：

```ini
MARKETPLACE_ENABLED=true
```

```bash
docker compose restart backend
```

> `BILLING_ENABLED` 保持 `false` 即可。这个开关会让 H5 出现「指标市场」标签页；没有发布指标时是空列表，不报错。

### 4.2 IBKR 持仓缺成本价/现价/市值/浮盈亏

**原因**：

- 后端 IBKR `get_positions()` 只返回 `avgCost`，没有 `current_price` / `market_value` / `unrealized_pnl`；
- 原来的 `marketValue` 错算成「持仓 × 成本价」；
- 快照行没有 `currency` / `market`，H5 的货币格式化会把价格显示成 `—`。

**修复文件**：

- `backend_api_python/app/services/ibkr_trading/client.py`
  - `get_positions()` 优先用 `ib.portfolio()`，返回：
    `current_price`、`market_value`、`unrealized_pnl`、`realized_pnl`；
  - 增加 `_finite_float()`，过滤 NaN/Inf。
- `backend_api_python/app/services/live_trading/account_snapshot.py`
  - `_position_market_data()` 按 `(symbol, side)` 聚合现价/市值/浮盈亏；
  - 快照持仓增加 `currency` 和 `market`；
  - IBKR 快照增加账户汇总 `account: {equity, cash, buying_power, currency}`。

重新构建后端：

```bash
docker compose build backend
docker compose up -d backend
```

### 4.3 H5 账户概览不显示（移动端前端缺口）

**原因**：上游移动端 `CredentialDetail.vue` 只在 `account` 任务里给 `account` 赋值；IBKR 走的是 `snapshot` 分支，所以 `equity/cash/buying_power` 一直是空。

**修复**：本地重建移动端镜像，给 snapshot 分支补一行。

补丁文件：

```
$HOME/QuantInvest/QuantDinger-Mobile-local/
├── mobile-account-overview.patch
├── Dockerfile.dist
├── build.sh
└── README.md
```

补丁内容（`src/views/profile/CredentialDetail.vue`）：

```js
// snapshot 分支
account.value = data.account || null
```

重建：

```bash
cd $HOME/QuantInvest/QuantDinger-Mobile-local
./build.sh
```

脚本会：克隆 `OpenByteInc/QuantDinger-Mobile` → 应用补丁 → `pnpm build` →
用本地已有的 `ghcr.io/openbyteinc/quantdinger-mobile:latest` 作为基础镜像覆盖 `dist`
→ 生成 `quantdinger-mobile:local-patched`。

`.env` 对应配置：

```ini
MOBILE_HOST=0.0.0.0
MOBILE_IMAGE=quantdinger-mobile
MOBILE_TAG=local-patched
MOBILE_PULL_POLICY=never
```

应用：

```bash
docker compose up -d mobile
```

> Docker Hub 在当前网络下不可达，所以 `Dockerfile.dist` 复用已拉取的 GHCR 镜像，
> 只覆盖静态资源，不需要重新拉 node/nginx。

### 4.4 验证

后端直接验证：

```bash
docker compose exec -T backend python -c "
from app.services.live_trading.account_snapshot import fetch_account_snapshot as f
d=f(user_id=1, credential_id=1)
print(d.get('account'))
for p in d.get('spot_positions') or []:
    print(p['symbol'], p['entry_price'], p.get('current_price'), p.get('market_value'), p.get('unrealized_pnl'), p.get('currency'), p.get('market'))
"
```

H5 上应看到：

- 账户概览：equity / cash / buying_power；
- 持仓行：成本价、当前价、市值、浮盈亏；
- 货币显示为 USD，不再出现 `—`。

> 移动端 `/assets/*` 是 `Cache-Control: immutable`，以文件名做缓存键。本地覆盖补丁时
> **不能**直接覆盖同名 `CredentialDetail-<hash>.js`，否则手机永远使用旧缓存，表现为
> “后端有数据、手机没数据”。正确做法：补丁放到新文件名
> （本机为 `CredentialDetail-CeGAdTtv-patched.js`），并在 `index.html` 插入 import map
> 把旧 URL 重映射到新文件。`index.html` 是 `no-cache`，手机刷新即可生效。

---

## 5. 买卖事件推送到手机（可选）

### 5.1 企业微信群机器人

1. 企业微信群 → 设置 → 群机器人 → 添加 → 复制 Webhook：
   `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...`
2. 把 Webhook 写进策略的 `notification_config`。

### 5.2 策略配置示例

```json
{
  "channels": ["browser", "webhook"],
  "targets": {
    "webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxxxxxx"
  }
}
```

支持渠道（`backend_api_python/app/services/signal_notifier.py`）：

- `browser`、`email`、`phone`（Twilio）、`telegram`、`discord`、`webhook`
- `webhook` 会自动识别企业微信 / 飞书 / 钉钉 / Slack 方言

### 5.3 关键坑

`notify_signal` 在策略 `notification_config.channels` 为空时**只发 browser**，
不会回退到个人中心的 `default_channels`。所以必须逐策略显式配置。

### 5.4 当前状态

**尚未配置**：还没有提供企业微信 Webhook URL。
拿到 URL 后，写入策略 `notification_config`，再从 backend 发一条测试消息即可。

> 企业微信群机器人只能单向推送。手机上看持仓/改配置请用 H5；需要聊天式控制时再考虑 Agent Gateway。

---

## 6. IBKR 连接稳定性修复

**现象**：H5 账户快照时好时坏，日志出现：

```
Peer closed connection. clientId 9 already in use?
API connection failed: TimeoutError()
```

**原因**：每次拉快照都新建 IBKR 连接（clientId=9），但用完不 `disconnect()`；
旧会话 40 多秒才回收，下一次请求再用 9 就撞车。

**修复**：`backend_api_python/app/services/live_trading/account_snapshot.py`
的 `_fetch_equity_broker_snapshot()` 包在 `try/finally` 里，IBKR 用完必然 `disconnect()`。

**验证**：连续两次 `fetch_account_snapshot` 都能返回持仓，且日志无 `already in use`。

**补强（2026-12-05）**：H5 快照改为使用独立的只读 clientId，不再复用策略/下单凭据里的
`ibkr_client_id`：

```ini
IBKR_SNAPSHOT_CLIENT_ID=11
```

本机策略/下单会话是 `9`，快照是 `11`，互不驱逐。之前两者共用 `9` 时，任一进程持有会话，
另一边就会报 `Error 326: client id is already in use`，快照返回
`brokerAccounts.snapshotConnectionFailed`，H5 上账户概览和持仓就都是空的。

> 仍有一个小概率：两个 gunicorn worker 同一瞬间发起请求可能撞同一个 clientId。
> 快照现在会在单个 API 进程内串行；如果以后多端同时刷新还偶发，再加 Redis 跨进程锁。

---

## 7. 手机侧验证清单

```bash
# 1. Gateway 在监听
lsof -nP -iTCP:4002 -sTCP:LISTEN

# 2. 后端健康
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:5000/api/health

# 3. H5 本机 + Tailscale
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8889/
curl -s -o /dev/null -w "%{http_code}\n" http://<TAILSCALE_IP>:8889/

# 4. 手机浏览器打开
#    http://<TAILSCALE_IP>:8889 或 http://<HOSTNAME>:8889
```

如果 H5 又出现空数据：

1. 先看 IB Gateway 是否还在 4002 监听（Mac 休眠/应用退出会断）；
2. 重启 IB Gateway（`$HOME/Applications/IB Gateway 10.53/IB Gateway 10.53.app`），等 4002 起来；
3. 再看 H5 账户快照。

---

# 第二部分：Hermes 三 Agent 量化交易配置

## 8. 角色与权限

| Agent | Hermes profile | Agent Token | MCP 实例 | 能力 |
|---|---|---|---|---|
| 研究员 | `qd-research` | `hermes-research`，`R` | `127.0.0.1:7800` | 行情、研究、只读 |
| 策略工程师 | `qd-strategist` | `hermes-strategist`，`R,W,B` | `127.0.0.1:7801` | 写策略、编译、回测、建停止态部署 |
| 交易执行员 | `qd-trader` | `hermes-trader-paper`，`R,T` | `127.0.0.1:7802` | 模拟盘观测、下单、撤单、停策略、急停 |
| 管理员/编排者 | `qd_admin` | 无（不走 Agent Gateway） | — | 仓库文件编辑、终端、构建/测试、Kanban 分派与监督 |

交易 token 限制：

- `paper_only=true`
- `markets=USStock`
- `instruments=AAPL,MSFT,SPY,TSLA`
- `max_order_notional=2000`
- `max_daily_notional=1000000`
- 有效期 30 天（研究与策略 token 为 90 天）

> 限额最初设 200/500 太低：SPY 1 股约 $724，会被直接拒绝；后调整为 2000/10000，
> 2026-12-05 又按需求提高为单笔 1,000,000 / 每日 1,000,000（仅 `hermes-trader-paper`）。
> 2026-12-06 按需求改回：单笔买入 ≤ 2000 USD、单租户总买入持仓 ≤ 10000 USD，并升级为
> 部署级全局硬限制 `AGENT_GLOBAL_MAX_ORDER_NOTIONAL` / `AGENT_GLOBAL_MAX_POSITION_NOTIONAL`，
> 对所有 token、所有租户生效（paper 下单路径也校验；卖出只减仓，不受这两项限制）。

**策略 agent 不能启动部署**：Agent Gateway 没有 start 端点；创建出来的是停止态部署，
启动由人在 Web/H5 里做。交易 agent 可以停止运行中的策略。

**`qd_admin` 不持有 Agent Token，也不挂 QuantDinger MCP**：它通过终端/文件工具直接改仓库，
通过 Kanban 把一个目标拆成任务派给上面三个 profile，并跟踪/验收结果。它自己不下单，
交易动作仍只由 `qd-trader` 在 paper 范围内执行。

---

## 9. 整体架构

```
Hermes (qd-research)   ──MCP──▶ :7800 ──Agent Token R──────▶ backend /api/agent/v1
Hermes (qd-strategist) ──MCP──▶ :7801 ──Agent Token R,W,B──▶ backend /api/agent/v1
Hermes (qd-trader)     ──MCP──▶ :7802 ──Agent Token R,T────▶ backend /api/agent/v1
Hermes (qd_admin)      ──Kanban──▶ 分派任务给以上三个 profile / 直接编辑仓库
```

两层认证：

1. **客户端 → MCP**：`Authorization: Bearer <MCP 入站 token>`，只保护监听器；
2. **MCP → backend**：容器环境变量里的 Agent Token，才是真正的权限边界。

MCP 只是 `/api/agent/v1` 的瘦封装，不直连 Postgres / IBKR，也没有本地特权。

---

## 10. 签发 Agent Token

### 10.1 界面

Web 端 → 左侧 **Agent Tokens**（`/agent-tokens`）→ Issue。

### 10.2 API

```bash
curl -X POST http://localhost:5000/api/agent/v1/me/tokens \
  -H "Authorization: Bearer <用户JWT>" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "hermes-trader-paper",
    "scopes": ["R","T"],
    "markets": "USStock",
    "instruments": "AAPL,MSFT,SPY,TSLA",
    "paper_only": true,
    "rate_limit_per_min": 30,
    "expires_in_days": 30,
    "max_order_notional": 2000,
    "max_daily_notional": 1000000
  }'
```

返回的 `token` 只显示一次，立即保存。

### 10.3 Scope 说明

| Scope | 含义 |
|---|---|
| `R` | 读取 |
| `W` | 工作区写入、策略源码/部署配置 |
| `B` | 回测 |
| `N` | 通知副作用 |
| `T` | 运行时/下单/撤单/急停 |
| `C` | 凭证，仅管理员 |

实盘还需要 `paper_only=false` + `ack_live_trading_risk=true` + 服务端 `LIVE_TRADING_ENABLED=true`。

---

## 11. 启动 MCP 实例

### 11.1 Compose 服务

`docker-compose.yml` 中：

| 服务 | 容器 | 端口 | Agent Token 环境变量 |
|---|---|---|---|
| `mcp` | `quantdinger-mcp` | `7800` | `QUANTDINGER_AGENT_TOKEN` |
| `mcp-strategist` | `quantdinger-mcp-strategist` | `7801` | `QD_AGENT_TOKEN_STRATEGIST` |
| `mcp-trader` | `quantdinger-mcp-trader` | `7802` | `QD_AGENT_TOKEN_TRADER` |

入站 token：

- 研究：`QUANTDINGER_MCP_AUTH_TOKEN`
- 策略：`QD_MCP_AUTH_TOKEN_STRATEGIST`
- 交易：`QD_MCP_AUTH_TOKEN_TRADER`

### 11.2 启动

```bash
cd $HOME/QuantInvest/QuantDinger
docker compose --profile mcp up -d mcp mcp-strategist mcp-trader
docker compose ps mcp mcp-strategist mcp-trader
```

镜像：`quantdinger-mcp:local`（从 `mcp_server/` 构建；Docker Hub 不可达时可用本地
`python:3.12-slim-bookworm` 作为 `BASE_IMAGE`）。

### 11.3 验证 scopes

```bash
docker compose exec -T mcp-trader python - <<'PY'
import asyncio, os, json
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
TOKEN=os.environ.get("QUANTDINGER_MCP_AUTH_TOKEN","")
async def main():
    async with streamablehttp_client("http://127.0.0.1:7800/mcp",
            headers={"Authorization": f"Bearer {TOKEN}"}) as (r,w,_):
        async with ClientSession(r,w) as s:
            await s.initialize()
            res=await s.call_tool("whoami",{})
            print(next(getattr(c,"text","") for c in res.content if getattr(c,"text","")))
asyncio.run(main())
PY
```

预期：`scopes=["R","T"]`、`paper_only=true`、限额 1000000/1000000。

---

## 12. 配置 Hermes Profile

### 12.1 创建

```bash
hermes profile create qd-research --clone
hermes profile create qd-strategist --clone
hermes profile create qd-trader --clone
hermes profile create qd_admin --clone-from default \
  --description "QuantDinger 项目管理员与编排者：代码/文档/配置修改，创建并分派 Kanban 任务给 qd-research、qd-strategist、qd-trader，监督执行与验收"
```

### 12.2 写入 MCP 入站 token

各 profile 的 `.env`（权限 600）：

| Profile | 变量 |
|---|---|
| `qd-research` | `MCP_QUANTDINGER_RESEARCH_API_KEY` |
| `qd-strategist` | `MCP_QUANTDINGER_STRATEGIST_API_KEY` |
| `qd-trader` | `MCP_QUANTDINGER_TRADER_API_KEY` |

值来自项目 `.env` 对应的 MCP 入站 token。

### 12.3 注册 MCP

```bash
hermes -p qd-research   mcp add quantdinger-research   --url http://127.0.0.1:7800/mcp --auth header
hermes -p qd-strategist mcp add quantdinger-strategist --url http://127.0.0.1:7801/mcp --auth header
hermes -p qd-trader     mcp add quantdinger-trader     --url http://127.0.0.1:7802/mcp --auth header
```

`--auth header` 会提示认证；如果 profile 的 `.env` 已写入 `MCP_..._API_KEY`，会自动读取。
配置保存到 `~/.hermes/profiles/<profile>/config.yaml`。

验证：

```bash
hermes -p qd-research   mcp test quantdinger-research
hermes -p qd-strategist mcp test quantdinger-strategist
hermes -p qd-trader     mcp test quantdinger-trader
hermes -p qd-trader     mcp list
```

`mcp list` 中交易档应显示 `20 selected`。

### 12.4 收紧工具集（重要）

如果直接运行 `hermes -p qd-trader chat`，默认会带 `terminal` / `file` / `code_execution`，
交易 agent 就可以 `cat .env` 或 `docker exec` **绕过 Agent Token**。

三个 profile 的 `platform_toolsets` 已收紧：

```yaml
platform_toolsets:
  cli: [web, mcp-quantdinger-research]
  telegram: [web, mcp-quantdinger-research]
  discord: [web, mcp-quantdinger-research]
  whatsapp: [web, mcp-quantdinger-research]
  slack: [web, mcp-quantdinger-research]
  signal: [web, mcp-quantdinger-research]
  teams: [web, mcp-quantdinger-research]
  google_chat: [web, mcp-quantdinger-research]
```

- `qd-strategist`：`[mcp-quantdinger-strategist]`
- `qd-trader`：`[mcp-quantdinger-trader]`

### 12.5 交易档工具白名单

`~/.hermes/profiles/qd-trader/config.yaml`：

```yaml
mcp_servers:
  quantdinger-trader:
    url: http://127.0.0.1:7802/mcp
    headers:
      Authorization: Bearer ${MCP_QUANTDINGER_TRADER_API_KEY}
    enabled: true
    tools:
      include:
        - whoami
        - check_health
        - get_price
        - search_symbols
        - list_markets
        - get_account_snapshot
        - list_account_positions
        - list_strategy_positions
        - list_strategy_trades
        - list_strategy_pending_orders
        - list_trading_accounts
        - runtime_overview
        - list_strategies
        - get_strategy
        - place_quick_order
        - cancel_open_paper_orders
        - stop_strategy
        - emergency_stop_trading
        - list_paper_orders
        - list_agent_quick_trades
```

> 工具白名单只是 UX 收窄；真正的硬边界是 Agent Token 的 scopes 和限额。

### 12.6 `qd_admin`（项目管理员 / 编排者）

`qd_admin` 是第四个 profile，不参与 Agent Gateway 的 token 体系，职责有两块：

1. **项目管理员**：`cli` 平台启用了 `coding` 工具集（文件、终端、代码执行、web、skills 等），
   可以直接修改 `E:\Quant\TriUnity_Quant_Codex\QuantDinger` 下的代码、文档和配置、跑测试。
2. **编排者**：启用 `kanban` 工具集，用 `kanban_create` / `kanban_link` / `kanban_list` /
   `kanban_show` / `kanban_comment` 把任务派给 `qd-research`、`qd-strategist`、`qd-trader`，
   并跟踪、验收、返工或升级阻塞。

工具集配置（`~/.hermes/profiles/qd_admin/config.yaml`）：

```yaml
terminal:
  cwd: 'E:\Quant\TriUnity_Quant_Codex\QuantDinger'

platform_toolsets:
  cli: [coding, kanban]
  telegram: [web, kanban]
  discord: [web, kanban]
  whatsapp: [web, kanban]
  slack: [web, kanban]
  signal: [web, kanban]
```

> 本地 CLI 有文件/终端权限；消息平台只能建 Kanban 任务，不能直接改文件或执行命令，
> 避免远程消息通道获得仓库写权限。

启动与使用：

```bash
hermes -p qd_admin chat
```

示例指令：

```text
把“给 SPY 设计一个均线策略并在模拟盘验证”拆成任务：
qd-research 先做参数调研，qd-strategist 写 Strategy V2 并回测，
最后建一张 qd-trader 的监控任务；依赖关系用 parents 连起来。
```

监控：

```bash
hermes kanban list
hermes kanban show <task_id>
hermes kanban dispatch          # 手动触发一次调度（网关默认每 60s 自动调度）
hermes kanban archive <task_id>
```

worker 由 gateway dispatcher 以 `hermes -p <assignee>` 启动，各自读取自己的
`config.yaml`、`.env`、SOUL.md 和工具集；`qd-trader` worker 仍然只有 paper 的 R/T 权限。

已用三条一次性任务验证：`qd-research`、`qd-strategist`、`qd-trader` 均能被 `qd_admin`
创建并由 dispatcher 拉起，`whoami` 分别返回 `R`、`B,R,W`、`R,T`（交易单笔限额 100 万），
测试任务已归档。

---

## 13. Hermes 单网关迁移

### 13.1 问题

Hermes 的模型是「一台主机一个网关服务所有 profile」。原先 `media`、`mydoctor`
各自跑独立 launchd 网关，导致新 profile 无法被服务，CLI 报：

```
Gateway inaccessible: profile_parked
```

### 13.2 已执行的迁移

1. 保留 `default` 的 `WEIXIN_TOKEN`，从 `ecom`、`mydoctor` 的 `.env` 移除重复 token。
   修改前备份：
   - `~/.hermes/profiles/ecom/.env.bak-20261205-080411`
   - `~/.hermes/profiles/mydoctor/.env.bak-20261205-080411`
2. 移除三个新 profile 的临时 `gateway.standalone: true`。
3. 执行：

```bash
hermes gateway migrate --multiplex -y
```

结果：

- `media`、`mydoctor` 的独立 launchd 网关停止并移除；
- `default` 网关设置 `gateway.multiplex_profiles: true`；
- host gateway 统一服务 8 个 profile。

验证：

```bash
hermes gateway list
```

当前输出：

```
✓ default       — PID 57533
✓ ecom          — PID 57533
✓ media         — PID 57533
✓ mydoctor      — PID 57533
✓ qd-research   — PID 57533
✓ qd-strategist — PID 57533
✓ qd-trader     — PID 57533
✓ researcher    — PID 57533
```

> 迁移后 `media`/`mydoctor` 的 weixin 适配器不再持有自己的 token；weixin 由 `default` 持有。
> 如果需要按 profile 路由消息，在 default 的 `gateway.profile_routes` 里配置。

---

## 14. 日常使用与工作流

### 14.1 启动 agent

```bash
hermes -p qd-research chat      # 看行情、研究
hermes -p qd-strategist chat    # 写策略、编译、回测
hermes -p qd-trader chat        # 模拟盘观测、下单、撤单、停策略、急停
hermes -p qd_admin chat         # 改仓库 + 用 Kanban 分派和验收上面三个角色
```

不需要手动起 profile 网关，host gateway 会自动服务。

### 14.2 推荐工作流

```
qd_admin  拆解目标 → Kanban 建任务/连依赖 → 监督与验收
      │
      ▼
qd-research  研究 → 候选池/参数建议
      │
      ▼
qd-strategist  写 Strategy V2 → compile → save → backtest → 建停止态部署
      │
      ▼
人工在 Web/H5 启动策略（Agent 无 start 权限）
      │
      ▼
qd-trader  监控持仓/成交 → 按指令 paper 下单/撤单/停策略/急停
```

### 14.3 典型调用

研究：

```text
hermes -p qd-research -z "调用 get_price 查询 USStock 的 SPY，只回复价格。"
```

策略：

```text
hermes -p qd-strategist -z "调用 list_strategy_templates，只回复模板数量。"
```

交易：

```text
hermes -p qd-trader -z "调用 get_account_snapshot 查询 credential_id=1，只回复账户权益和持仓数量。"
```

---

## 15. 安全边界

| 边界 | 说明 |
|---|---|
| Agent Token | scopes + 白名单 + 限额 + paper_only；后端强制 |
| Hermes 工具集 | 三个业务 profile 只挂对应 MCP，无 terminal/file/code_execution；`qd_admin` 的 CLI 才有文件/终端权限，消息平台仅 `web,kanban` |
| 下单确认 | `place_quick_order` 必须 `confirm_order=true`；实盘 token 还要 `confirm_live_trading=true` |
| 限额 | 单笔 1,000,000 / 每日 1,000,000（当前交易 token） |
| 幂等 | 所有写操作必须带 `idempotency_key` |
| 急停 | `emergency_stop_trading` 撤销该租户所有 T token，并尝试撤掉 agent 发起的实盘单 |
| 秘密 | MCP 响应脱敏；Agent Token 存在项目 `.env`，MCP 入站 token 存在 profile `.env` |

**不要做**：

- 不要把项目根目录（含 `.env`）或 `/var/run/docker.sock` 交给交易 agent；
- 不要让交易 agent 同时有 T token 和 terminal/file；
- 不要把 `QUANTDINGER_MCP_AUTH_TOKEN` 当成权限 token——它只保护监听器，实际权限是 Agent Token。

---

## 16. 验证记录

2026-12-05 并发验证（三个 agent 同时跑）：

| Agent | 请求 | 结果 |
|---|---|---|
| 研究 | SPY 最新价 | 723.8954 |
| 策略 | 策略模板数量 | 12 |
| 交易 | 账户权益 + 持仓数 | <账户权益> USD，4 个持仓（AAPL/MSFT/SPY/TSLA） |

其他已验证：

- `whoami` scopes：研究 `R`、策略 `R,W,B`、交易 `R,T`；
- 策略 `compile_strategy_code` 成功；回测 2026-10-01 ~ 2026-12-01 `succeeded`；
- 交易 `get_account_snapshot` 成功；`place_quick_order` 未确认时返回确认门错误；
- 交易档 `mcp list` 显示 `20 selected`。

> 以上数值是当时快照，会随行情和账户变化。
> 没有实际下模拟盘订单，只验证到确认门。

---

# 第三部分：运维速查

## 17. 健康检查

```bash
cd $HOME/QuantInvest/QuantDinger

# Docker 服务
docker compose ps

# IB Gateway
lsof -nP -iTCP:4002 -sTCP:LISTEN

# 后端 / H5
curl -s -o /dev/null -w "backend=%{http_code}\n" http://127.0.0.1:5000/api/health
curl -s -o /dev/null -w "mobile=%{http_code}\n" http://127.0.0.1:8889/
curl -s -o /dev/null -w "tailnet=%{http_code}\n" http://<TAILSCALE_IP>:8889/

# MCP
docker compose ps mcp mcp-strategist mcp-trader

# Hermes
hermes gateway list
```

## 18. 重启与重建

```bash
# 后端（含 IBKR 快照修复）
docker compose build backend
docker compose up -d backend

# 移动端（本地 patched 镜像）
docker compose up -d mobile

# 重建移动端镜像
$HOME/QuantInvest/QuantDinger-Mobile-local/build.sh
docker compose up -d mobile

# MCP
docker compose --profile mcp up -d mcp mcp-strategist mcp-trader

# Hermes 网关
hermes gateway restart
```

## 19. 凭证与轮换

| 凭证 | 位置 |
|---|---|
| Agent Token（研究/策略/交易） | 项目 `.env`：`QUANTDINGER_AGENT_TOKEN`、`QD_AGENT_TOKEN_STRATEGIST`、`QD_AGENT_TOKEN_TRADER` |
| MCP 入站 token | 项目 `.env` + 各 profile `.env` |
| 用户 JWT | 浏览器登录态；签发 token 用 |

轮换 Agent Token：

1. 在 UI 或 API 撤销旧 token；
2. 签发新 token；
3. 更新项目 `.env`；
4. `docker compose --profile mcp up -d mcp mcp-strategist mcp-trader`。

> `.env` 含数据库密码、`SECRET_KEY`、SMTP/Twilio、各类 token，**不要提交 git**。

## 20. 文件与配置索引

| 内容 | 路径 |
|---|---|
| 后端快照/持仓增强 | `backend_api_python/app/services/live_trading/account_snapshot.py` |
| IBKR 客户端持仓取数 | `backend_api_python/app/services/ibkr_trading/client.py` |
| 通知渠道 | `backend_api_python/app/services/signal_notifier.py` |
| Compose（mobile/mcp） | `docker-compose.yml` |
| 项目环境变量 | `.env` |
| 移动端本地构建（macOS） | `$HOME/QuantInvest/QuantDinger-Mobile-local/` |
| 移动端覆盖式补丁（Windows） | `C:\Users\ta\quantdinger-mobile-patch\` |
| Hermes profiles | `~/.hermes/profiles/` 下的 `qd-research`、`qd-strategist`、`qd-trader`、`qd_admin` |
| Hermes 配置 | `~/.hermes/config.yaml` |
| MCP 包 | `mcp_server/` |

## 21. 注意事项与待办

- [ ] **企业微信推送**：需要 Webhook URL；写入策略 `notification_config` 后测试。群机器人只能单向推送。
- [ ] **模拟盘下单最终验证**：确认门已验证；需要时可让交易 agent 下 1 股 SPY paper 市价单（约 $724，在 100 万限额内）。
- [ ] **Token 到期**：研究/策略 90 天、交易 30 天，到期前轮换。
- [ ] **Mac 不休眠**：H5、IB Gateway、trading worker 都在本机。
- [ ] **IB Gateway 掉线**：重启 `IB Gateway 10.53.app`，等 4002 监听后再刷新 H5。
- [ ] **移动端上游更新**：`latest` 镜像更新后，`CredentialDetail` 的哈希会变；需要重新运行 `build.sh` 并确认补丁仍能应用。若是覆盖式补丁镜像，必须使用新文件名 + import map（见 4.4 的缓存说明），不能覆盖同名 chunk。
- [ ] **Hermes 网关**：已迁移到单 host gateway；以后新增 profile 会被自动 rescan 服务。
- [ ] **`WEIXIN_TOKEN`**：当前只在 `default`；`ecom`/`mydoctor` 需要各自 bot token 时再配置。
