# Alpaca 数据源前端接入说明

- 适用版本：2026-12-12 后端改动
- 适用市场：USStock
- 数据源：Alpaca IEX（当前不提供 SIP）
- 鉴权：除特别说明外均为登录用户接口，使用现有会话/Token 鉴权

---

## 1. 产品流程建议

1. 用户在「Broker Accounts」中已有 Alpaca 凭据（Paper/Live）。
2. 在「策略设置 / 账户设置」中选择数据源：
   - `System default`（Yahoo/Nasdaq/Finnhub）
   - `Alpaca IEX`
3. 选择 Alpaca 时：
   - 必须选择一个已保存的 Alpaca 凭据；
   - 必须勾选 IEX 数据质量确认；
   - 显示不可关闭的提示：IEX 成交量不是全市场成交量，成交量类策略可能失真。
4. 保存后：
   - 新启动的策略/回测使用该默认；
   - 运行中的策略不会热切换，需停止后重启。
5. 回测表单也可单次覆盖用户默认（可选）。

---

## 2. 用户默认数据源

### 2.1 查询

```http
GET /api/market/data-source
```

响应：

```json
{
  "code": 1,
  "msg": "success",
  "data": {
    "market": "USStock",
    "provider": "system",
    "credentialId": 0,
    "feed": "iex",
    "adjustment": "raw",
    "acknowledgeIexDataQuality": false
  }
}
```

字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `market` | string | 固定 `USStock` |
| `provider` | string | `system` 或 `alpaca` |
| `credentialId` | integer | Alpaca 凭据 ID；system 时为 0 |
| `feed` | string | 当前只允许 `iex` |
| `adjustment` | string | `raw` / `split` / `dividend` / `all`，默认 `raw` |
| `acknowledgeIexDataQuality` | boolean | 是否已确认 IEX 数据质量 |
| `updatedAt` | string/null | 最近更新时间（如有） |

### 2.2 保存

```http
PUT /api/market/data-source
Content-Type: application/json
```

请求：

```json
{
  "provider": "alpaca",
  "credentialId": 3,
  "feed": "iex",
  "adjustment": "raw",
  "acknowledgeIexDataQuality": true
}
```

切回系统默认：

```json
{
  "provider": "system"
}
```

成功响应：

```json
{
  "code": 1,
  "msg": "success",
  "data": {
    "market": "USStock",
    "provider": "alpaca",
    "credentialId": 3,
    "feed": "iex",
    "adjustment": "raw",
    "acknowledgeIexDataQuality": true,
    "updatedAt": "2026-12-12T08:45:35"
  }
}
```

失败响应（HTTP 400）：

```json
{
  "code": 0,
  "msg": "marketData.credentialRequired",
  "data": null
}
```

### 2.3 错误码

| `msg` | 含义 | 前端处理 |
| --- | --- | --- |
| `marketData.credentialRequired` | 未选择 Alpaca 凭据或 ID 非法 | 聚焦凭据选择 |
| `marketData.credentialUnavailable` | 凭据不存在、已删除或不属于当前用户 | 刷新 Broker Accounts 列表 |
| `marketData.unsupportedProvider` | provider 不是 system/alpaca | 重置选择 |
| `marketData.alpacaSipRequired` | 请求了 SIP 或其他 feed | 强制改回 IEX |
| `marketData.iexAcknowledgementRequired` | 未确认 IEX 数据质量 | 显示确认弹窗 |
| `marketData.unsupportedAdjustment` | 复权参数非法 | 重置为 raw |
| `marketData.settingsSaveFailed` | 数据库写入失败 | 提示稍后重试 |

---

## 3. 健康状态

```http
GET /api/market/data-source/health
```

响应：

```json
{
  "code": 1,
  "msg": "success",
  "data": [
    {
      "provider": "alpaca",
      "credentialId": 3,
      "successes": 120,
      "failures": 2,
      "rateLimited": 0,
      "lastError": "alpaca_sip_required",
      "lastLatencyMs": 312.5,
      "lastSuccessAt": 1797065000.1,
      "lastFailureAt": 1797064000.5
    }
  ]
}
```

说明：

- 计数为进程内统计，重启归零；
- 不包含任何密钥；
- `lastError` 可能是 `rate_limited`、`alpaca_sip_required`、`credential_unavailable` 等；
- 前端可用于「数据源状态」小徽标与告警，不建议高频轮询，建议 30–60 秒。

---

## 4. 回测单次覆盖

### 4.1 人类回测

```http
POST /api/backtest/jobs
```

### 4.2 Agent 回测

```http
POST /api/agent/v1/backtest/run
```

新增可选字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `dataProvider` | string | `system` 或 `alpaca`，默认 `system` |
| `dataCredentialId` | integer | `alpaca` 时必填 |
| `dataFeed` | string | 当前只允许 `iex` |
| `acknowledgeIexDataQuality` | boolean | `alpaca` 时必须为 `true` |

示例：

```json
{
  "code": "def initialize(context): ...",
  "startDate": "2025-01-01",
  "endDate": "2025-12-31",
  "dataProvider": "alpaca",
  "dataCredentialId": 3,
  "dataFeed": "iex",
  "acknowledgeIexDataQuality": true
}
```

回测结果新增（仅 alpaca）：

```json
{
  "dataProvider": "alpaca",
  "dataFeed": "iex",
  "dataQuality": {
    "provider": "alpaca",
    "feed": "iex",
    "volumeScope": "iex",
    "consolidated": false,
    "warning": "Alpaca IEX volume is not consolidated market volume; volume-based signals may be materially distorted."
  },
  "dataProvenance": {
    "provider": "alpaca",
    "feed": "iex",
    "volumeScope": "iex"
  }
}
```

前端需要在回测结果页展示 `dataQuality.warning`，尤其是成交量类指标。

---

## 5. 策略级配置

策略 `trading_config.market_data`：

```json
{
  "market_data": {
    "provider": "alpaca",
    "credential_id": 3,
    "feed": "iex",
    "adjustment": "raw",
    "accept_iex_data_quality": true
  }
}
```

优先级：

```text
回测/运行请求参数  >  策略 trading_config  >  用户默认  >  system
```

说明：

- 用户默认只在 `marketCategory=USStock` 的策略或 USStock-only 回测中生效；
- 策略显式写 `provider=system` 会覆盖用户默认；
- 运行中不热切换，修改后需停止并重启策略。

---

## 6. 前端校验建议

保存前：

1. `provider=alpaca` 时必须选择凭据；
2. 必须勾选 IEX 确认；
3. feed 固定 `iex`，不要向用户提供 SIP 选项；
4. 凭据列表只展示当前用户的 Alpaca 凭据；
5. 如果后端返回 `provider_disabled`（kill switch），提示「Alpaca 数据源当前已关闭」，并允许切回 system。

回测前：

1. 使用 Alpaca 时同样要求勾选 IEX 确认；
2. 如果策略声明了成交量类因子/指标，建议额外提示，但不要在前端做硬编码判断；
3. 回测结果页展示 `dataQuality`。

---

## 7. 当前限制

- 仅支持美股（USStock）。
- 仅支持 IEX，不支持 SIP。
- IEX 成交量不是全市场成交量。
- 用户默认设置不会影响图表页 `/api/indicator/kline`，图表仍走 system。
- 运行中策略不会自动读取新设置。
- 尚无前端入口，需要按本文档接入。

---

## 8. 联调示例

```bash
# 查询用户默认
curl -s "http://127.0.0.1:5000/api/market/data-source" \
  -H "Authorization: Bearer <token>"

# 切换为 Alpaca IEX
curl -s -X PUT "http://127.0.0.1:5000/api/market/data-source" \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "alpaca",
    "credentialId": 3,
    "feed": "iex",
    "acknowledgeIexDataQuality": true
  }'

# 健康状态
curl -s "http://127.0.0.1:5000/api/market/data-source/health" \
  -H "Authorization: Bearer <token>"
```
