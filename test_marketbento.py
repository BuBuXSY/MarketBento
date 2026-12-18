import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).parent


def cli(*args):
    return subprocess.run([sys.executable, "marketbento.py", *args], cwd=BASE,
                          capture_output=True, encoding="utf-8")


class TestCLI(unittest.TestCase):
    def test_replay_dedup_gap_and_latency(self):
        r = cli("--replay", "examples/frames.jsonl", "--window-min", "1", "--tickers")
        self.assertEqual(r.returncode, 0, r.stderr)
        records = [json.loads(line) for line in r.stdout.splitlines()]
        alerts = [row for row in records if row["type"] == "price_alert"]
        self.assertEqual(len(records), 4)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["change_pct"], "-2.0000")
        self.assertIsNone(alerts[0]["event_to_emit_ms"])
        self.assertEqual(alerts[0]["window_ms"], 60000)

    def test_alert_only_default(self):
        r = cli("--replay", "examples/frames.jsonl", "--window-min", "1",
                 "--tradfi", "examples/tradfi.csv")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 1)
        self.assertEqual(json.loads(r.stdout)["type"], "price_alert")

    def test_invalid_window(self):
        r = cli("--replay", "examples/frames.jsonl", "--window-min", "0")
        self.assertEqual(r.returncode, 2)


    def replay_confirm(self, series, seconds=10):
        start = 1735842480000
        def frame(ms, price):
            ticker = {"instId": "BTC-USDT-SWAP", "ts": str(start + ms),
                      "last": str(price), "bidPx": str(price), "askPx": str(price),
                      "open24h": "100", "vol24h": "1234"}
            return json.dumps({"arg": {"channel": "tickers"}, "data": [ticker]})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "frames.jsonl"
            path.write_text("\n".join(frame(ms, price) for ms, price in series), encoding="utf-8")
            r = cli("--replay", str(path), "--window-min", "1", "--confirm-sec", str(seconds))
        self.assertEqual(r.returncode, 0, r.stderr)
        return [json.loads(line) for line in r.stdout.splitlines()]

    def test_confirmed_break_ignores_duplicate_and_resets_on_recovery(self):
        alerts = self.replay_confirm([(10000, 100), (66000, 97), (66000, 97),
                                      (70000, 100), (71000, 98), (81000, 98)])
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["confirmed_for_ms"], 10000)
        self.assertEqual(alerts[0]["ts_ms"], 1735842561000)

    def test_opposite_direction_starts_new_confirmation(self):
        alerts = self.replay_confirm([(10000, 100), (60000, 97),
                                      (65000, 103), (70000, 103)])
        self.assertEqual(alerts, [])

    def test_confirmation_cannot_bridge_thirty_second_snapshot_gap(self):
        alerts = self.replay_confirm([(19000, 100), (60000, 97), (95000, 97)])
        self.assertEqual(alerts, [])


    def test_long_confirmation_remains_possible_across_dense_minute_boundaries(self):
        series = [(i * 1000, f"{100 + i * 0.04:.2f}") for i in range(240)]
        for seconds in (30, 120):
            with self.subTest(seconds=seconds):
                alerts = self.replay_confirm(series, seconds)
                self.assertTrue(alerts)
                self.assertGreaterEqual(alerts[0]["confirmed_for_ms"], seconds * 1000)
                self.assertLessEqual(abs(alerts[0]["window_ms"] - 60000), 5000)
