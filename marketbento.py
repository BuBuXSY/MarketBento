"""Public OKX perpetual ticker watcher; never authenticates or trades."""
import argparse
import csv
import json
import re
import sys
import time
from urllib.error import URLError
from urllib.request import Request, urlopen
from collections import deque
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

CRYPTO = {s + "-USDT-SWAP" for s in ("BTC", "ETH", "HYPE", "SOL", "ZEC")}
URL = "wss://ws.okx.com:8443/ws/v5/public"
CONFIRM_MAX_GAP_MS = 30_000
CONFIRM_BASELINE_SAMPLE_MS = 5_000
REST_URL = "https://www.okx.com/api/v5/market/tickers?instType=SWAP"


def number(v, *, positive=False):
    out = Decimal(str(v))
    if not out.is_finite() or out < 0 or (positive and not out):
        raise ValueError("invalid market value")
    return out


def allowlist(path):
    symbols = set(CRYPTO)
    if path:
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = csv.DictReader(f)
            if not rows.fieldnames or "inst_id" not in rows.fieldnames:
                raise ValueError("TradFi CSV needs an inst_id column")
            for row in rows:
                symbol = row.get("inst_id", "").strip()
                if not re.fullmatch(r"[A-Z0-9]{1,30}-USDT-SWAP", symbol):
                    raise ValueError("invalid instrument ID in TradFi CSV")
                symbols.add(symbol)
    if len(symbols) > 290:
        raise ValueError("limit is 290 instruments per process")
    return symbols


@dataclass(frozen=True)
class Ticker:
    inst_id: str
    ts_ms: int
    last: Decimal
    open24h: Decimal
    volume: Decimal
    bid: Decimal
    ask: Decimal

    @classmethod
    def parse(cls, row):
        ts = int(row["ts"])
        if ts <= 0:
            raise ValueError("invalid ticker timestamp")
        return cls(row["instId"], ts, number(row["last"], positive=True),
                   number(row["open24h"], positive=True), number(row["vol24h"]),
                   number(row.get("bidPx") or "0"), number(row.get("askPx") or "0"))

    def normalized(self):
        return {"schema_version": 1, "type": "ticker", "source": "OKX",
                "inst_id": self.inst_id, "ts_ms": self.ts_ms,
                "last": str(self.last), "open24h": str(self.open24h),
                "volume_contracts_24h": str(self.volume)}


class Watcher:
    def __init__(self, symbols, window_min, min_pct, max_spread_pct, confirm_sec=0):
        self.symbols = symbols
        self.window = window_min
        self.threshold = min_pct
        self.max_spread = max_spread_pct
        self.bins = {}
        self.last = {}
        self.alerted = {}
        self.confirm_ms = confirm_sec * 1000
        self.pending = {}
        self.confirm_history = {}

    def reset(self):
        self.bins.clear()
        self.last.clear()
        self.pending.clear()
        self.confirm_history.clear()

    def process(self, ticker, emitted_ms, replay):
        s = ticker.inst_id
        if s not in self.symbols or self.last.get(s, 0) >= ticker.ts_ms:
            return ()
        age = emitted_ms - ticker.ts_ms
        if not replay and not -2000 <= age <= 60000:
            return ()
        self.last[s] = ticker.ts_ms
        normalized = ticker.normalized()

        def reject():
            self.pending.pop(s, None)
            return (normalized,)
        if not ticker.bid or not ticker.ask or ticker.ask < ticker.bid:
            return reject()
        midpoint = (ticker.bid + ticker.ask) / 2
        if ((ticker.ask - ticker.bid) / midpoint * 100 > self.max_spread
                or abs(ticker.last / midpoint - 1) * 100 > self.max_spread):
            return reject()
        minute = ticker.ts_ms // 60000
        bins = self.bins.setdefault(s, {})
        bins[minute] = ticker
        for m in list(bins):
            if m < minute - self.window:
                del bins[m]
        if self.confirm_ms:
            # Keep one eligible sample per five seconds. Use the closest sample
            # on either side of the target, not the prior minute's final tick.
            # A close-only sample gives dense feeds a timing hole near each minute
            # boundary and prevents longer confirmations from completing.
            history = self.confirm_history.setdefault(s, deque())
            if history and history[-1].ts_ms // CONFIRM_BASELINE_SAMPLE_MS == ticker.ts_ms // CONFIRM_BASELINE_SAMPLE_MS:
                history[-1] = ticker
            else:
                history.append(ticker)
            cutoff = ticker.ts_ms - self.window * 60_000
            while len(history) > 1 and history[1].ts_ms <= cutoff:
                history.popleft()
        missing = [m for m in range(minute - self.window, minute + 1) if m not in bins]
        if missing:
            return reject()
        base = bins[minute - self.window]
        if self.confirm_ms:
            # Keep the prior-minute baseline when the oldest sample is the new
            # tick. On ties prefer the older recorded point.
            candidates = [t for t in (history[0], history[1] if len(history) > 1 else ticker)
                          if t.ts_ms < ticker.ts_ms]
            if candidates:
                base = min(candidates, key=lambda t: (abs(t.ts_ms - cutoff), t.ts_ms))
        elapsed = ticker.ts_ms - base.ts_ms
        # Keep actual elapsed time within +/- 20 seconds of the nominal window.
        if abs(elapsed - self.window * 60000) > 20000:
            return reject()
        pct = (ticker.last / base.last - 1) * 100
        if abs(pct) < self.threshold or minute <= self.alerted.get(s, -1) + self.window - 1:
            return reject()
        elapsed_confirmation = 0
        if self.confirm_ms:
            direction = 1 if pct > 0 else -1
            started, last, previous_dir = self.pending.get(s, (ticker.ts_ms, ticker.ts_ms, direction))
            if ticker.ts_ms - last > CONFIRM_MAX_GAP_MS or previous_dir != direction:
                started = ticker.ts_ms
            self.pending[s] = (started, ticker.ts_ms, direction)
            elapsed_confirmation = ticker.ts_ms - started
            if elapsed_confirmation < self.confirm_ms:
                return (normalized,)
            self.pending.pop(s, None)
        self.alerted[s] = minute
        alert = {"schema_version": 1, "type": "price_alert", "source": "OKX",
                 "inst_id": s, "ts_ms": ticker.ts_ms, "baseline_ts_ms": base.ts_ms,
                 "last": str(ticker.last), "baseline_last": str(base.last),
                 "change_pct": str(pct.quantize(Decimal("0.0001"))),
                 "window_ms": elapsed, "event_to_emit_ms": None if replay else age,
                 "mode": "replay" if replay else "live"}
        if self.confirm_ms:
            alert["confirmed_for_ms"] = elapsed_confirmation
        return (normalized, alert)


def consume(frame, watcher, replay, tickers):
    if not isinstance(frame, dict):
        return
    if frame.get("event") == "error":
        raise RuntimeError(f"OKX subscription error code {frame.get('code', 'unknown')}")
    if frame.get("arg", {}).get("channel") != "tickers":
        return
    for row in frame.get("data", []):
        try:
            ticker = Ticker.parse(row)
            records = watcher.process(ticker, time.time_ns() // 1000000, replay)
        except (AttributeError, TypeError, ValueError, KeyError, InvalidOperation):
            continue
        for record in records:
            if record["type"] != "ticker" or tickers:
                print(json.dumps(record, separators=(",", ":")), flush=True)


def live(watcher, tickers, once):
    try:
        from websockets.sync.client import connect
        from websockets.exceptions import WebSocketException
    except ImportError as e:
        raise RuntimeError("Live mode requires: python -m pip install -r requirements-live.txt") from e
    delay = 1
    while True:
        watcher.reset()
        try:
            with connect(URL, open_timeout=10, close_timeout=3, max_size=2**20) as ws:
                symbols = sorted(watcher.symbols)
                for i in range(0, len(symbols), 25):
                    args = [{"channel": "tickers", "instId": s} for s in symbols[i:i + 25]]
                    ws.send(json.dumps({"op": "subscribe", "args": args}))
                while True:
                    try:
                        msg = ws.recv(timeout=20)
                    except TimeoutError:
                        ws.send("ping")
                        msg = ws.recv(timeout=8)
                    if msg == "pong":
                        continue
                    frame = json.loads(msg)
                    consume(frame, watcher, False, tickers)
                    if frame.get("data"):
                        delay = 1
                        if once:
                            return
        except (OSError, EOFError, WebSocketException, json.JSONDecodeError) as exc:
            if once:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                error = f"HTTP {status}" if status else type(exc).__name__
                raise RuntimeError(f"Live WebSocket failed: {error}") from exc
            print(f"Stream interrupted ({type(exc).__name__}); reconnect in {delay}s", file=sys.stderr)
            time.sleep(delay)
            delay = min(delay * 2, 60)


def live_rest(watcher, tickers, once):
    delay = 5
    request = Request(REST_URL, headers={"User-Agent": "MarketBento/0.1",
                                         "Accept": "application/json"})
    while True:
        try:
            with urlopen(request, timeout=10) as response:
                payload = json.loads(response.read(2**21))
            if payload.get("code") != "0" or not isinstance(payload.get("data"), list):
                raise RuntimeError("Invalid OKX market snapshot")
            rows = [row for row in payload["data"] if row.get("instId") in watcher.symbols]
            if not rows:
                raise RuntimeError("Public REST returned no requested tickers")
            consume({"arg": {"channel": "tickers"}, "data": rows}, watcher, False, tickers)
            if once:
                return
            delay = 5
        except (OSError, ValueError, RuntimeError) as exc:
            watcher.reset()
            if once:
                if isinstance(exc, URLError):
                    reason = getattr(exc, "code", None) or type(exc.reason).__name__
                else:
                    reason = str(exc)
                raise RuntimeError(f"Live REST failed: {reason}") from exc
            delay = min(delay * 2, 60)
            print(f"REST snapshot failed ({type(exc).__name__}); retry in {delay}s", file=sys.stderr)
        time.sleep(delay)



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--replay", metavar="OKX_FRAMES_JSONL")
    parser.add_argument("--rest", action="store_true", help="use official public REST snapshots every 5s instead of WebSocket")
    parser.add_argument("--once", action="store_true", help="live connectivity smoke test: first ticker frame then exit")
    parser.add_argument("--tradfi", metavar="CSV", help="explicit TradFi USDT-SWAP allowlist, with inst_id header")
    parser.add_argument("--window-min", type=int, default=5)
    parser.add_argument("--min-pct", default="1.5")
    parser.add_argument("--max-spread-pct", default="0.5")
    parser.add_argument("--confirm-sec", type=int, default=0, help="require qualifying snapshots spanning N seconds; default 0")
    parser.add_argument("--tickers", action="store_true", help="also print normalized market rows for FlowBento")
    args = parser.parse_args()
    if not 1 <= args.window_min <= 60 or ((args.once or args.rest) and not args.live):
        parser.error("window must be 1–60 minutes; --once and --rest are live only")
    if not 0 <= args.confirm_sec <= 120:
        parser.error("--confirm-sec must be 0–120")
    try:
        watcher = Watcher(allowlist(args.tradfi), args.window_min,
                          number(args.min_pct, positive=True), number(args.max_spread_pct, positive=True), args.confirm_sec)
        if args.live:
            (live_rest if args.rest else live)(watcher, args.tickers, args.once)
        else:
            with open(args.replay, encoding="utf-8") as inp:
                for line in inp:
                    if line.strip():
                        consume(json.loads(line), watcher, True, args.tickers)
    except (OSError, ValueError, RuntimeError, InvalidOperation) as e:
        parser.exit(1, f"MarketBento: {e}\n")
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
