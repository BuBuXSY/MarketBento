# 📡 MarketBento

**只读监控 OKX USDT 永续价格异动。** 默认跟踪 BTC、ETH、HYPE、SOL、ZEC；也可按自己的 CSV 加入 TradFi 永续。无需交易所 API Key，不读持仓、不下单。

## ⚡ 先回放，再连实时行情

需要 Python 3.10+。以下命令从仓库根目录运行。回放仅用仓库的**合成行情**，不会联网。

```sh
python marketbento.py --replay examples/frames.jsonl --window-min 1
```

预期输出一条 `BTC-USDT-SWAP` 告警：合成成交价 **100 → 98（−2%）**。同一时间戳的另一条报价不会重复计入；缺失分钟也不会被拼成连续行情。

**实时连接自检。** 优先试 REST，不用额外装依赖；想用 WebSocket 再安装依赖。分别运行以下命令来测试，不需要两个都开启：

```sh
python marketbento.py --live --rest --once --tickers
```

```sh
python -m pip install -r requirements-live.txt
python marketbento.py --live --once --tickers
```

`--once` 是连通性检查，不是持续监控。去掉它即可持续运行。REST 每约 5 秒取一次快照，可能漏掉间隔内的异动；WebSocket 需要网络能连到 OKX 公共端点。地区和产品可用性以 OKX 为准。这两种方式都只读。

例如用 REST 持续观察，给 5 分钟内超过 ±1.5% 的异动加 10 秒确认：

```sh
python marketbento.py --live --rest --window-min 5 --min-pct 1.5 --confirm-sec 10
```

| 参数 | 作用 |
| --- | --- |
| `--window-min 5` | 比较约 5 分钟的变化；缺分钟或实际间隔偏离目标超过 20 秒，不触发 |
| `--min-pct 1.5` | 按绝对涨跌幅判断，单位为 % |
| `--max-spread-pct 0.5` | 排除盘口太宽、成交价偏离盘口中价太多的快照 |
| `--confirm-sec 10` | 同方向合格快照至少跨 10 秒；默认 `0`，达到其他条件即报 |
| `--tradfi examples/tradfi.csv` | 在默认五币之外加入 CSV 的 `inst_id` 列。用完整的 `*-USDT-SWAP` 代码，自己核对它确为目标 TradFi 合约 |
| `--tickers` | 在告警之外同时输出标准化行情 JSONL，供 [FlowBento](https://github.com/BuBuXSY/FlowBento) 使用 |

确认期间跌回阈值内、方向反转、盘口不合格、行情缺分钟、两次合格快照间隔超过 30 秒或断线，都会重置计时。确认模式选最接近目标时间的合格起点；`confirmed_for_ms` 说明**观测到的合格快照**持续多久，不证明期间每笔成交都同方向。

## 📏 指标读法

- `last` 是永续合约**最后成交价**，不是现货、指数或标记价。不会用它推断洗盘、承接或新闻原因。
- `open24h`、`volume_contracts_24h` 是滚动 24 小时口径；后者为合约张数，不是金额、主动买卖差或净流入。无新快照不代表零成交。
- `event_to_emit_ms` 估算 OKX ticker 时间到本程序处理时刻的耗时，受两边时钟差影响；离线回放为 `null`，也不等于接收端或手机的送达时间。

数据来源：[OKX 公共 WebSocket tickers](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-tickers-channel) · [OKX 公共 REST tickers](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-tickers)。

## 🔔 可选：转发到你自己的接收服务

默认只输出标准输出。先跑**不发网络请求、不写数据库**的预览：

```sh
python marketbento.py --replay examples/frames.jsonl --window-min 1 | python alertbento.py --dry-run
```

预期收到一条 `status: dry_run`。`--forward` 会转发新的实时异动；`--drain` 也会向同一地址重发队列中未过期的告警。只有 `--dry-run` 不会发出请求，也不会写数据库。把自己的 HTTPS 接收地址放在环境变量 `MARKETBENTO_WEBHOOK_URL`，可选 Bearer 令牌放在 `MARKETBENTO_WEBHOOK_TOKEN`。使用私有目录和独立的 SQLite outbox；不要提交接收地址、令牌、真实 TradFi 底表或 outbox 数据。

```sh
python marketbento.py --live --rest | python alertbento.py --forward --db alerts.sqlite3
```

如有未确认项，可在实时转发期间或停止后，使用同一个接收地址和数据库补送。

```sh
python alertbento.py --drain --db alerts.sqlite3
```

`--drain` 每批最多处理 100 条，持续补送到队列清空后返回 `0`。遇到发送失败（`retry_pending`）、其他进程正在发送（`in_flight`）或发送租约失效（`lease_lost`）时，返回 `1`，可稍后再试。租约按单条告警分配，有效期 30 秒。若发送进程异常中断，租约到期即可补送。

- 只转发未过期的实时告警，不发回放或行情行。暂时失败可补送，事件 10 分钟后过期。接收端按 `Idempotency-Key` 去重，避免处理两次。
- HTTPS 验证证书，不跟随跳转、不继承环境代理；`--local-test` 仅允许无令牌的本机回环 HTTP。
- **HTTP 2xx 只证明接收服务已确认。** `event_to_ack_ms` 是从 ticker 事件到接收端确认，`queue_to_ack_ms` 是从本地入队到确认；都不代表手机已收到、系统已响铃或消息已被用户看到。

## 🧪 验证

测试使用合成行情、临时数据库和本机回环地址上的模拟 webhook，不会向真实接收服务发送告警。

```sh
python -m unittest -v
```

**English:** MarketBento reads public OKX USDT perpetual tickers, supports offline replay, and emits JSONL price alerts. The optional relay measures receiver acknowledgement, not phone delivery. It never reads accounts or places orders.
