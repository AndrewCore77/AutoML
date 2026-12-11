import hashlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.request import urlopen
from urllib.error import HTTPError

from kapso_monitor import timing
from kapso_monitor.data import Campaign
from kapso_monitor.__main__ import make_server

ARCHIVES = Path(__file__).resolve().parents[2] / "tests/fixtures/trace"


def hashes(root):
    return {f: hashlib.sha256(f.read_bytes()).digest() for f in root.rglob("*") if f.is_file()}


class MonitorTests(unittest.TestCase):
    def test_archived_real_runs_remain_identical(self):
        for name in ("churn-codex", "trading"):
            root = ARCHIVES / name
            before = hashes(root)
            state = Campaign(root).snapshot()
            self.assertEqual(state["status"]["state"], "done")
            self.assertEqual(state["warnings"], [])
            if name == "churn-codex":
                self.assertEqual(state["nodes"][0]["score"], 0.849)
                self.assertTrue(any(r["inp"] == 617805 for r in state["runs"]))
                self.assertTrue(all(r["cost"] is None for r in state["runs"]))
            else:
                self.assertTrue(any(r["exit"] == "timeout" for r in state["runs"]))
                self.assertGreater(state["durations"]["implementation"], 0)
                self.assertEqual(state["nodes"][0]["evaluation_valid"], False)
            self.assertEqual(before, hashes(root))

    def test_live_reader_recovers_and_reports_partial_writes(self):
        with tempfile.TemporaryDirectory() as root:
            monitor = Campaign(root)
            monitor.root.mkdir()
            path = monitor.root / "status.json"
            self.assertFalse(monitor.snapshot()["status"])
            path.write_text('{"phase":"ideation","state":"running"}')
            self.assertEqual(monitor.snapshot()["status"]["phase"], "ideation")
            path.write_text("{")
            partial = monitor.snapshot()
            self.assertTrue(partial["warnings"])
            self.assertEqual(partial["status"]["phase"], "ideation")
            path.write_text('{"phase":"implementation","state":"running"}')
            with self.assertRaisesRegex(RuntimeError, "original error"):
                with timing.measure(root, "training"):
                    self.assertEqual(monitor.snapshot()["active"], ["training"])
                    raise RuntimeError("original error")
            after = monitor.snapshot()
            self.assertFalse(after["warnings"])
            self.assertFalse(after["active"])
            self.assertGreater(after["substages"]["training"], 0)

    def test_http_reads_only_selected_campaign(self):
        with make_server(ARCHIVES / "churn-codex", 0) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(base + "/api/status") as response:
                    self.assertEqual(json.load(response)["name"], "churn-codex")
                with self.assertRaises(HTTPError) as raised:
                    urlopen(base + "/.kapso/run_state.json")
                self.assertEqual(raised.exception.code, 404)
            finally:
                server.shutdown()
                thread.join()
