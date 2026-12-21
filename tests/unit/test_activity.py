import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "src"))
from hermes_compute.controller import compute  # noqa: E402
from hermes_compute.platform import meters  # noqa: E402


class Activity(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux process witness")
    def test_worker_owner_only_and_no_process_names_in_telemetry(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        box = root / "worker.pyz"
        compute.bundle(box)

        def remote(*args, body=None):
            return subprocess.run(
                [sys.executable, "-ISB", box, *args], input=body, capture_output=True, timeout=10
            )

        init = remote("init")
        self.assertEqual(init.returncode, 0)
        device = json.loads(init.stdout)["device"]
        probe = json.dumps(dict(op="probe", owner=device["owner"])).encode() + b"\n"

        def check():
            r = remote(body=probe)
            self.assertEqual(r.returncode, 0)
            return json.loads(r.stdout.splitlines()[1])

        self.assertNotIn("game_active", check()["resources"])
        name = Path("/proc/self/comm").read_text().strip()
        enabled = remote("protect", "--game", name, "--model", "hc-inactive-42")
        self.assertEqual(enabled.returncode, 0, "worker has no protection switch")
        self.assertNotIn("hc-inactive-42", enabled.stdout.decode())
        row = check()
        self.assertIn("game_active", row["reasons"])
        self.assertIs(row["resources"]["game_active"], True)
        self.assertIs(row["resources"]["model_active"], False)
        self.assertNotIn("hc-inactive-42", str(row))
        before = (root / "policy.json").read_bytes()
        for rejected in (
            ["protect"],
            ["protect", "--game", "bad;name"],
            ["protect", "--game", "*.exe"],
            ["protect", "--clear", "--model", "other"],
        ):
            self.assertNotEqual(remote(*rejected).returncode, 0)
            self.assertEqual(before, (root / "policy.json").read_bytes())
        self.assertNotEqual(
            remote(
                body=json.dumps(dict(op="protect", owner=device["owner"])).encode() + b"\n"
            ).returncode,
            0,
        )
        self.assertEqual(before, (root / "policy.json").read_bytes())
        self.assertEqual(remote("protect", "--clear").returncode, 0)
        self.assertNotIn("game_active", check()["resources"])
        self.assertFalse(list((root / "data/jobs").iterdir()))

    def test_activity_unknown_is_not_idle(self):
        self.assertTrue(hasattr(meters, "protected_activity"), "activity checks absent")
        with (
            patch.object(meters.sys, "platform", "win32"),
            patch.object(meters, "_system_dir", return_value=Path("/system")),
            patch.object(meters.subprocess, "run", side_effect=OSError()),
        ):
            self.assertEqual(
                meters.protected_activity({"game": ["test"]}), ({"game_active": None}, ["game_unknown"])
            )
        with self.assertRaises(ValueError):
            meters.protected_activity({"game": ["bad\nname"]})


if __name__ == "__main__":
    unittest.main()
