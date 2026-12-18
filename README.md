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
| `--tickers` | 同时输出标准化 JSONL 供 FlowBento 消费 |

## 📏 指标及限制 / Scope

- Uses [OKX public WebSocket tickers](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-tickers-channel), without credentials or trading endpoints. 香港/美国等地区端点和产品可用性可能不同；当前固定全球公共端点，不绕过地区限制。若当前网络无法建立 WebSocket，可显式选 `--live --rest`，每 5 秒使用 [官方公共 REST ticker 快照](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-tickers)，不需要安装 WebSocket 依赖。轮询可能漏掉两次请求间的异动。
- 默认输出 `price_alert` JSONL 到标准输出。按合约丢弃重复/逆序事件时间戳；盘口过滤后取每分钟最新快照，只比较连续有样本且实际间隔距目标不超过 20 秒的窗；断线重置窗口，不跨缺口拼接。
- `event_to_emit_ms` 近似交易所 ticker 时间到本进程处理时钟的差值（回放为 null）。它包含时钟误差，**不是**推送到手机的时延。本项目不会发邮件、Webhook、通知或闹钟。
- `--tickers` 下，`type=ticker` 行包含 `schema_version=1, source=OKX, inst_id, ts_ms, last, open24h, volume_contracts_24h`。这是滚动 24 小时合约张数，不是短时量能、主动买卖、净流入或报价金额。
- 只用合约最后成交价；不判断洗盘、承接、新闻原因，不应直接用于下单。市况平静时可能没有 tick，缺口不表示零成交。
- Keep your actual allowlist/market logs local if they reveal trading interests.
