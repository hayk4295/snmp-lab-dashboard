import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent


class DashboardCLI(unittest.TestCase):
    def cli(self, *args, **kwargs):
        return subprocess.run(
            [sys.executable, "-B", str(HERE / "dashboard.py"), *map(str, args)],
            cwd=HERE, check=False, text=True, capture_output=True, **kwargs,
        )

    def fixture(self, *args):
        return self.cli(HERE / "counters.example.csv", *args)

    def make(self, *rows, raw=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "counter.csv"
        if raw is not None:
            path.write_text(raw, encoding="utf-8")
        else:
            with (HERE / "counters.example.csv").open(encoding="utf-8") as sample:
                header = sample.readline().rstrip()
            with path.open("w", encoding="utf-8", newline="") as stream:
                stream.write(header + "\n")
                csv.writer(stream).writerows(rows)
        return path

    def report(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def interface(self, result):
        return self.report(result)["interfaces"][0]

    def row(self, minute, *, name="port", speed=100_000_000, bits=32,
            uptime=100_000, marker=0, inbound=100, outbound=100, stamp=None):
        return (stamp or f"2026-12-15T10:{minute:02}:00Z", "node", name, speed,
                bits, uptime, marker, inbound, outbound)

    def test_text_fixture_marks_high_wrap_and_gaps(self):
        result = self.fixture()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("80,000,000.00 bps (80.00%) [wrap estimate] [HIGH]", result.stdout)
        self.assertIn("10,000,000.00 bps (10.00%)", result.stdout)
        self.assertIn("n/a (counter_discontinuity)", result.stdout)
        self.assertIn("n/a (gap)", result.stdout)

    def test_json_fixture_keeps_directional_missing_data(self):
        report = self.report(self.fixture("--format", "json"))
        port9 = report["interfaces"][2]
        self.assertEqual(port9["history"][1]["out"]["status"], "missing_counter")
        self.assertIsNone(port9["history"][1]["out"]["rate_bps"])
        self.assertEqual(port9["history"][1]["in"]["status"], "ok")
        self.assertEqual(port9["latest"]["in"]["status"], "gap")

    def test_relaxed_gap_and_threshold(self):
        report = self.report(self.fixture(
            "--format", "json", "--warn-pct", "85.5", "--max-gap", "240",
        ))
        port7, _, port9 = report["interfaces"]
        self.assertFalse(port7["latest"]["in"]["above_threshold"])
        self.assertEqual(port9["latest"]["in"]["rate_bps"], 333333.33)

    def test_timestamp_order_and_utc_normalization(self):
        path = self.make(self.row(1, inbound=850, stamp="2026-12-15T14:01:00+04:00"),
                         self.row(0))
        out = self.interface(self.cli(path, "--format", "json"))
        self.assertEqual(out["latest"]["timestamp"], "2026-12-15T10:01:00Z")
        self.assertEqual(out["latest"]["in"]["rate_bps"], 100.0)

    def test_duplicate_rejected_even_with_different_offsets(self):
        path = self.make(self.row(0), self.row(0, stamp="2026-12-15T14:00:00+04:00"))
        result = self.cli(path, "--format", "json")
        self.assertEqual(result.returncode, 2)
        self.assertIn("duplicate timestamp", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_unmarked_reset_is_not_reported_as_wrap(self):
        path = self.make(self.row(0, inbound=10_000), self.row(1, inbound=40))
        latest = self.interface(self.cli(path, "--format", "json"))["latest"]
        self.assertEqual(latest["in"]["status"], "exceeds_link_speed")

    def test_uptime_decrease_never_generates_rate(self):
        path = self.make(self.row(0), self.row(1, uptime=2, inbound=200))
        latest = self.interface(self.cli(path, "--format", "json"))["latest"]
        self.assertEqual(latest["in"]["status"], "uptime_decreased")
        self.assertIsNone(latest["out"]["utilization_pct"])

    def test_capacity_above_modulus_is_ambiguous_even_without_decrease(self):
        path = self.make(self.row(0, speed=1_000_000_000),
                         self.row(1, speed=1_000_000_000, inbound=200))
        latest = self.interface(self.cli(path, "--format", "json"))["latest"]
        self.assertEqual(latest["in"]["status"], "rollover_ambiguous")

    def test_counter_does_not_bridge_missing_rows(self):
        path = self.make(self.row(0), self.row(1, inbound=""), self.row(2, inbound=1000))
        history = self.interface(self.cli(path, "--format", "json"))["history"]
        self.assertEqual([r["in"]["status"] for r in history],
                         ["baseline", "missing_counter", "missing_counter"])
        self.assertEqual(history[2]["out"]["rate_bps"], 0.0)

    def test_configuration_change_and_missing_continuity(self):
        path = self.make(self.row(0, marker=""), self.row(1), self.row(2, bits=64))
        history = self.interface(self.cli(path, "--format", "json"))["history"]
        self.assertEqual(history[1]["in"]["status"], "missing_continuity")
        self.assertEqual(history[2]["in"]["status"], "configuration_changed")

    def test_html_escapes_interface_label(self):
        path = self.make(self.row(0, name="<script>alert(1)</script>"))
        result = self.cli(path, "--format", "html")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", result.stdout)
        self.assertNotIn("<script>", result.stdout)
        self.assertIn("<table>", result.stdout)

    def test_bad_input_fails_cleanly(self):
        invalid_rows = [
            self.row(0, inbound=2**32),
            self.row(0, stamp="2026-12-15T10:00:00"),
            self.row(0, speed=0),
        ]
        for row in invalid_rows:
            with self.subTest(row=row):
                result = self.cli(self.make(row))
                self.assertEqual(result.returncode, 2)
                self.assertIn("CSV row ending at line 2", result.stderr)
                self.assertEqual(result.stdout, "")
        result = self.cli(self.make(raw="timestamp,device\n"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("CSV header", result.stderr)

    def test_bad_threshold_fails_cleanly(self):
        for threshold in ("0", "101", "nan", "1/2", "1e-10000000"):
            with self.subTest(threshold=threshold):
                result = self.fixture("--warn-pct", threshold)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("--warn-pct", result.stderr)


if __name__ == "__main__":
    unittest.main()
