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

CLI = Path(__file__).with_name("alertbento.py")


class Endpoint(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append((self.path, self.headers["Idempotency-Key"], json.loads(body)))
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
                             text=True, capture_output=True, timeout=12)
        return res, [json.loads(line) for line in res.stdout.splitlines()]

    def test_dry_run_has_no_network_or_database(self):
        res, data = self.cli("--dry-run", rows=(self.record(mode="replay"),))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(data[0]["status"], "dry_run")
        self.assertFalse(self.db.exists())
        self.assertEqual(self.server.seen, [])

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
