# 📡 MarketBento

Read-only OKX USDT perpetual ticker watcher / 只读 OKX USDT 永续价格异动监控。默认只含 BTC、ETH、HYPE、SOL、ZEC，可选显式 TradFi 标的输入。

## ⚡ 示例 / Quickstart

Python 3.10+; 从仓库根目录运行。示例均为合成数据。

```sh
python marketbento.py --replay examples/frames.jsonl --window-min 1 --tickers
python -m pip install -r requirements-live.txt
python marketbento.py --live --once --tickers
python marketbento.py --live --rest --once --tickers
python marketbento.py --live --tradfi examples/tradfi.csv
python -m unittest -v
```

| 参数 | 用途 |
| --- | --- |
| `--window-min 5` | 比较分钟窗，缺一分钟不触发 |
| `--min-pct 1.5` | 双向绝对涨跌阈值 (%) |
| `--max-spread-pct 0.5` | 排除过宽的盘口及偏离中价的成交 (%) |
| `--tradfi` | CSV `inst_id` 列，自行填写已核实为 TradFi 的完整 USDT-SWAP 代码 |
| `--confirm-sec 10` | 同方向连续合格快照至少跨 10 秒才预警；默认 `0` 立即判断 |
| `--tickers` | 同时输出标准化 JSONL 供 FlowBento 消费 |

## 📏 指标及限制 / Scope

- Uses [OKX public WebSocket tickers](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-tickers-channel), without credentials or trading endpoints. 香港/美国等地区端点和产品可用性可能不同；当前固定全球公共端点，不绕过地区限制。若当前网络无法建立 WebSocket，可显式选 `--live --rest`，每 5 秒使用 [官方公共 REST ticker 快照](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-tickers)，不需要安装 WebSocket 依赖。轮询可能漏掉两次请求间的异动。
- 默认输出 `price_alert` JSONL 到标准输出。按合约丢弃重复/逆序事件时间戳；盘口过滤后取每分钟最新快照，只比较连续有样本且实际间隔距目标不超过 20 秒的窗；断线重置窗口，不跨缺口拼接。
- 可选确认模式遇到跌回阈值内、转向、盘口过滤、缺分钟或断线会重置；两次合格快照相隔 >30 秒也会重置。确认模式基线优先找目标时间前后最近的合格快照，避免密集报价在分钟交界处重置。记录 `confirmed_for_ms`；它验证的是快照持续性，不是连续成交或低流动性的保证。
- `event_to_emit_ms` 近似交易所 ticker 时间到本进程处理时钟的差值（回放为 null）。它包含时钟误差，**不是**推送到手机的时延。本项目不会发邮件、Webhook、通知或闹钟。
- `--tickers` 下，`type=ticker` 行包含 `schema_version=1, source=OKX, inst_id, ts_ms, last, open24h, volume_contracts_24h`。这是滚动 24 小时合约张数，不是短时量能、主动买卖、净流入或报价金额。
- 只用合约最后成交价；不判断洗盘、承接、新闻原因，不应直接用于下单。市况平静时可能没有 tick，缺口不表示零成交。
- Keep your actual allowlist/market logs local if they reveal trading interests.

## 🔔 可选告警转发 / Opt-in webhook relay

默认不推送。先完整回放确认输出，不发网络请求：

```sh
python marketbento.py --replay examples/frames.jsonl --window-min 1 | python alertbento.py --dry-run
```

仅在你配置好自己的接收服务后，把 HTTPS URL 放入环境变量
`MARKETBENTO_WEBHOOK_URL`，可选 Bearer 令牌放入 `MARKETBENTO_WEBHOOK_TOKEN`。
不要把令牌、接收地址或数据库提交到仓库。使用私有本地目录存数据库：

```sh
python marketbento.py --live --rest | python alertbento.py --forward --db alerts.sqlite3
python alertbento.py --drain --db alerts.sqlite3
```

- 只转发实时 OKX 异动，不转发回放、报价行或过期告警。10 分钟后不再重试旧信号。
- SQLite 保存未获确认的事件。重复事件不自动重发；短暂失败后用 `--drain` 补送。
  接收端应按 `Idempotency-Key` 去重：对方可能已处理，但确认包未返回。每个接收地址用独立数据库。
- 接收端返回 HTTP 2xx 才记为已接收。记录请求耗时和事件到确认的耗时；后者受时钟偏差影响，
  **不是 iPhone 到达时间或系统闹钟**。此工具不会安装任何手机通知或改动现有提醒。
- HTTPS 强制验证、不跟随跳转、不继承环境代理；`--local-test` 只允许无令牌的回环 HTTP。
- Forwarding is explicitly opt-in. The JSON POST uses a stable Idempotency-Key; a 2xx measures
  receiver acknowledgement only, not device delivery. Run drain for retries; treat old signals as expired.
