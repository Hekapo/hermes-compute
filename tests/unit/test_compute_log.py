import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "src"))
from hermes_compute.common import compute_log as log  # noqa: E402
from hermes_compute.controller import dispatch  # noqa: E402


class Diagnostics(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.logs = self.root / "logs"

    def entries(self):
        return [
            json.loads(line)
            for path in sorted(self.logs.glob("compute-*.jsonl"))
            for line in path.read_text().splitlines()
        ]

    def test_limit_age_and_unrelated_files(self):
        self.assertEqual((log.LIMIT, log.AGE), (50_000_000, 14 * 86400))
        now = int(time.time())
        self.logs.mkdir(mode=0o700)
        other = self.logs / "my-file.jsonl"
        other.write_text("keep")
        with patch.object(log, "SEGMENT", 240), patch.object(log, "LIMIT", 480):
            for i in range(24):
                log.record(self.root, "probe", TimeoutError(), device=f"pc{i}")
                self.assertLessEqual(sum(p.stat().st_size for p in self.logs.glob("compute-*")), 480)
        events = self.entries()
        self.assertLess(len(events), 24)
        self.assertEqual(events[-1]["device"], "pc23")
        with patch.object(log.time, "time", return_value=now + log.AGE + 2):
            stop = threading.Event()
            stop.set()
            dispatch.watch(self.root, None, stop, 10, parallelism=2)
        self.assertEqual(self.entries(), [])
        self.assertEqual(other.read_text(), "keep")

    def test_parallel_records_are_private_and_complete(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda i: log.record(self.root, "probe", device=f"pc{i}"), range(48)))
        self.assertCountEqual([e["device"] for e in self.entries()], [f"pc{i}" for i in range(48)])
        self.assertEqual(self.logs.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in self.logs.iterdir()))

    def test_symlinks_hardlinks_and_write_failures_do_not_escape_or_raise(self):
        other = self.root / "other"
        other.mkdir(mode=0o700)
        self.logs.symlink_to(other)
        log.record(self.root, "probe", PermissionError())
        self.assertFalse(list(other.iterdir()))
        self.logs.unlink()
        self.logs.mkdir(mode=0o700)
        original = other / "original"
        original.write_text("unchanged")
        original.chmod(0o600)
        (self.logs / "compute-1000000000-000000.jsonl").symlink_to(original)
        os.link(original, self.logs / "compute-1000000001-000000.jsonl")
        with patch.object(log.os, "write", side_effect=OSError(28, "disk full")):
            log.record(self.root, "finish", ValueError("bad frame"))
        self.assertEqual(original.read_text(), "unchanged")
        self.assertEqual(original.stat().st_nlink, 2)
        self.assertTrue((self.logs / "compute-1000000000-000000.jsonl").is_symlink())

    def test_cli_failure_has_safe_context_and_unchanged_response(self):
        (self.root / "recipes.json").write_text("{}")
        register = "register broken --project /private-marker --include x.py --devices pc".split()
        for tool, args, expected in (
            ("dispatch.py", register, "ValueError"),
            ("fleet.py", ["check", "pc", "private-marker"], "refused"),
        ):
            p = subprocess.run(
                [sys.executable, "-IB", BASE / "src/hermes_compute/controller" / tool, "--root", self.root, *args],
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(p.returncode, 2)
            self.assertEqual(json.loads(p.stdout), {"error": expected})
            self.assertEqual(p.stderr, b"")
        events = self.entries()
        self.assertEqual([x["stage"] for x in events], ["register", "check"])
        self.assertNotIn("private-marker", str(events))
        self.assertNotIn(str(self.root), str(events))

    def test_only_safe_fields_and_known_reasons(self):
        sample = dict(
            connection=dict(connect_ms=123, host="private-marker"),
            resources=dict(cpu_pct=8, gpu_pct=4, ac_power=True, disk_free=4096, token="private-marker"),
        )
        log.record(self.root, "probe", ValueError("unexpected private-marker"), sample=sample)
        log.record(self.root, "execute", ValueError("cleanup not confirmed"))
        first, second = self.entries()
        self.assertEqual(first["connect_ms"], 123)
        self.assertEqual(first["cpu_pct"], 8)
        self.assertNotIn("private-marker", str(first))
        self.assertEqual(second["reason"], "cleanup not confirmed")


if __name__ == "__main__":
    unittest.main()
