import json
from pathlib import Path
import subprocess
import sys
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
