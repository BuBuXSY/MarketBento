from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from alertbento import alert
from marketbento import Ticker, Watcher

CLI = Path(__file__).with_name("alertbento.py")


class Endpoint(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append((self.path, self.headers["Idempotency-Key"], json.loads(body)))
        if self.headers["Idempotency-Key"] == self.server.hold_key:
            self.server.started.set()
            self.server.release.wait(timeout=8)
        self.send_response(self.server.reply)
        if self.server.reply == 307:
            self.send_header("Location", "/unexpected-redirect")
        self.end_headers()

    def log_message(self, *args):
        pass


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name, "outbox.sqlite3")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        self.server.seen, self.server.reply = [], 204
        self.server.hold_key = None
        self.server.started, self.server.release = threading.Event(), threading.Event()
        worker = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/alerts"
        self.ts = time.time_ns() // 1_000_000

    def record(self, **changes):
        return dict(dict(type="price_alert", schema_version=1, source="OKX", inst_id="BTC-USDT-SWAP",
                         ts_ms=self.ts, baseline_ts_ms=self.ts - 60_000, window_ms=60_000,
                         last="98000", baseline_last="100000", change_pct="-2", mode="live",
                         event_to_emit_ms=40), **changes)

    def cli(self, *args, rows=(), url=None, token=None):
        env = dict(os.environ, MARKETBENTO_WEBHOOK_URL=url or self.url)
        env.pop("MARKETBENTO_WEBHOOK_TOKEN", None)
        if token:
            env["MARKETBENTO_WEBHOOK_TOKEN"] = token
        cmd = [sys.executable, str(CLI), *args, "--db", str(self.db)]
        res = subprocess.run(cmd, env=env, input="".join(json.dumps(row) + "\n" for row in rows),
                             text=True, capture_output=True, timeout=30)
        return res, [json.loads(line) for line in res.stdout.splitlines()]

    def test_dry_run_has_no_network_or_database(self):
        res, data = self.cli("--dry-run", rows=(self.record(mode="replay"),))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(data[0]["status"], "dry_run")
        self.assertFalse(self.db.exists())
        self.assertEqual(self.server.seen, [])

    def test_watcher_exponent_prices_and_following_alert(self):
        symbol = "TINY-USDT-SWAP"
        watcher = Watcher({symbol}, window_min=1, min_pct=1, max_spread_pct=1)
        for ts, price in ((self.ts - 60_000, "0.00000010"), (self.ts, "0.00000012")):
            ticker = Ticker.parse(dict(instId=symbol, ts=ts, last=price, bidPx=price,
                                       askPx=price, open24h=price, vol24h="1"))
            records = watcher.process(ticker, ts, replay=False)
        _, tiny = records
        res, data = self.cli("--forward", "--local-test", rows=(tiny, self.record()))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([item["status"] for item in data], ["receiver_accepted"] * 2)
        body = self.server.seen[0][2]
        self.assertEqual((body["last"], body["baseline_last"]), ("1.2E-7", "1.0E-7"))
        self.assertEqual(self.server.seen[1][2]["inst_id"], "BTC-USDT-SWAP")

    def test_number_validation(self):
        row = self.record(last="1e+2", baseline_last="2E2", change_pct="-5e1")
        self.assertEqual(alert(row)["change_pct"], "-5e1")
        for field, value in (("last", "0e-7"), ("baseline_last", "-1e-7"),
                             ("change_pct", "-1E+2"), ("change_pct", "-101"),
                             ("last", "NaN"), ("last", "Infinity"), ("last", "1e-"),
                             ("last", " 1"), ("last", "1_0"), ("last", "1" * 41),
                             ("last", 1.2)):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                alert(self.record(**{field: value}))

    def test_duplicate_suppressed_across_runs(self):
        row = self.record(extra_private="ignored")
        first, data = self.cli("--forward", "--local-test", rows=(row, {"type": "ticker"}, row))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual([i["status"] for i in data], ["receiver_accepted", "duplicate"])
        self.assertFalse(data[0]["device_delivery_verified"])
        self.assertGreaterEqual(data[0]["queue_to_ack_ms"], 0)
        path, key, body = self.server.seen[0]
        self.assertEqual((path, key), ("/alerts", body["alert_id"]))
        self.assertNotIn("extra_private", body)
        second, data = self.cli("--forward", "--local-test", rows=(row,))
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(data[0]["status"], "duplicate")
        self.assertEqual(len(self.server.seen), 1)

    def test_retry_after_503(self):
        self.server.reply = 503
        res, data = self.cli("--forward", "--local-test", rows=(self.record(),))
        self.assertEqual((res.returncode, data[0]["status"]), (1, "retry_pending"))
        self.server.reply = 204
        res, data = self.cli("--drain", "--local-test")
        self.assertEqual((res.returncode, data[0]["status"]), (0, "receiver_accepted"))
        self.assertEqual(self.server.seen[0][1], self.server.seen[1][1])
        res, data = self.cli("--drain", "--local-test")
        self.assertEqual((res.returncode, data, len(self.server.seen)), (0, [], 2))

    def test_drain_retries_all_batches_once(self):
        self.server.reply = 503
        rows = [self.record(ts_ms=ts, baseline_ts_ms=ts - 60_000)
                for ts in range(self.ts, self.ts - 101, -1)]
        res, pending = self.cli("--forward", "--local-test", rows=rows)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual(len(pending), 101)
        self.server.seen.clear()
        self.server.reply = 204
        res, data = self.cli("--drain", "--local-test")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.server.seen), 101)
        self.assertEqual([key for _, key, _ in self.server.seen],
                         [item["alert_id"] for item in reversed(pending)])
        self.assertEqual([item["status"] for item in data], ["receiver_accepted"] * 101)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT state, count(*) FROM alerts GROUP BY state").fetchall(),
                             [("accepted", 101)])

    def test_drain_stops_on_failure_and_can_resume(self):
        self.server.reply = 503
        rows = (self.record(), self.record(inst_id="ETH-USDT-SWAP"))
        res, _ = self.cli("--forward", "--local-test", rows=rows)
        self.assertEqual(res.returncode, 1)
        res, data = self.cli("--drain", "--local-test")
        self.assertEqual((res.returncode, [item["status"] for item in data]), (1, ["retry_pending"]))
        self.server.reply = 204
        res, data = self.cli("--drain", "--local-test")
        self.assertEqual((res.returncode, len(data)), (0, 2))

    @contextmanager
    def paused_retry(self):
        self.server.reply = 503
        res, pending = self.cli("--forward", "--local-test", rows=(self.record(),))
        self.assertEqual(res.returncode, 1)
        self.server.hold_key = pending[0]["alert_id"]
        self.server.reply = 204
        with ThreadPoolExecutor(max_workers=1) as workers:
            retry = workers.submit(self.cli, "--drain", "--local-test")
            try:
                self.assertTrue(self.server.started.wait(timeout=5))
                yield retry
                self.assertFalse(retry.done())
            finally:
                self.server.release.set()

    def test_live_forward_commits_while_retry_is_waiting_for_response(self):
        with self.paused_retry() as retry:
            res, data = self.cli("--forward", "--local-test", rows=(self.record(inst_id="ETH-USDT-SWAP"),))
            self.assertEqual(res.returncode, 0, res.stderr)
            with sqlite3.connect(self.db) as db:
                state = db.execute("SELECT state FROM alerts WHERE id=?", (data[0]["alert_id"],)).fetchone()
            self.assertEqual(state, ("accepted",))
            self.assertFalse(retry.done())
            # A competing drainer must not send the held key a second time.
            res, data = self.cli("--drain", "--local-test")
            self.assertEqual(res.returncode, 1)
            self.assertEqual(data, [{"alert_id": self.server.hold_key, "status": "in_flight"}])
        res, data = retry.result()
        self.assertEqual((res.returncode, len(data)), (0, 1))
        self.assertEqual(len(self.server.seen), 3)

    def test_late_ack_cannot_clear_a_replacement_lease(self):
        with self.paused_retry() as retry:
            with sqlite3.connect(self.db) as db:
                db.execute("UPDATE senders SET lease_until=? WHERE id=?", (self.ts + 90_000, self.server.hold_key))
        res, data = retry.result()
        self.assertEqual((res.returncode, data[0]["status"]), (1, "lease_lost"))
        with sqlite3.connect(self.db) as db:
            row = db.execute("SELECT state, lease_until FROM alerts JOIN senders USING (id)").fetchone()
        self.assertEqual(row, ("pending", self.ts + 90_000))

    def test_drain_recovers_abandoned_lease_without_blocking_other_keys(self):
        self.server.reply = 503
        rows = (self.record(), self.record(inst_id="ETH-USDT-SWAP"))
        res, pending = self.cli("--forward", "--local-test", rows=rows)
        self.assertEqual(res.returncode, 1)
        held, available = [item["alert_id"] for item in pending]
        # Simulate a sender that stopped after claiming an alert, then expire its lease.
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO senders VALUES (?,?)", (held, self.ts + 30_000))
        self.server.reply = 204
        self.server.seen.clear()
        res, data = self.cli("--drain", "--local-test")
        self.assertEqual(res.returncode, 1)
        self.assertEqual([item["status"] for item in data], ["receiver_accepted", "in_flight"])
        self.assertEqual([key for _, key, _ in self.server.seen], [available])
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE senders SET lease_until=? WHERE id=?", (self.ts - 1, held))
        res, data = self.cli("--drain", "--local-test")
        self.assertEqual((res.returncode, len(data)), (0, 1))
        self.assertEqual([key for _, key, _ in self.server.seen], [available, held])

    def test_redirect_not_followed_and_endpoint_change_rejected(self):
        self.server.reply = 307
        res, data = self.cli("--forward", "--local-test", rows=(self.record(),))
        self.assertEqual((res.returncode, data[0]["http_status"]), (1, 307))
        res, data = self.cli("--drain", "--local-test", url=self.url + "other")
        self.assertEqual((res.returncode, data, len(self.server.seen)), (2, [], 1))

    def test_forward_rejects_replay_old_inputs_and_token_over_http(self):
        old = self.ts - 700_000
        rows = (self.record(mode="replay"), self.record(ts_ms=old, baseline_ts_ms=old - 60000))
        res, data = self.cli("--forward", "--local-test", rows=rows)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([i["status"] for i in data], ["ignored_replay_or_stale"] * 2)
        res, data = self.cli("--forward", "--local-test", token="placeholder", rows=(self.record(),))
        self.assertEqual((res.returncode, data, self.server.seen), (2, [], []))
        self.assertNotIn("placeholder", res.stderr)

    def test_retry_expires_old_queued_event(self):
        self.server.reply = 503
        res, _ = self.cli("--forward", "--local-test", rows=(self.record(),))
        self.assertEqual(res.returncode, 1)
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE alerts SET ts=?", (self.ts - 900_000,))
        res, data = self.cli("--drain", "--local-test")
        self.assertEqual((res.returncode, data[0]["status"], len(self.server.seen)), (0, "expired", 1))


if __name__ == "__main__":
    unittest.main()
