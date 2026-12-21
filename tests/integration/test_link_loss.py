"""Cut the worker's actual stdio link while isolated Python code runs; never start external SSH."""

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "src"))
from hermes_compute.controller import compute  # noqa: E402
from hermes_compute.common.wire import packet  # noqa: E402


class LinkLoss(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "Linux sandbox")
    def test_transfer_loss_during_job_and_restart_of_controller(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        wk = root / "isolated"
        wk.mkdir()
        box = wk / "worker.pyz"
        compute.bundle(box)
        cli = [sys.executable, "-ISB", box]
        result = subprocess.run(
            [*cli, "init", "--operations", "py-test"], check=True, capture_output=True, timeout=8
        )
        dev = json.loads(result.stdout)["device"]
        project = root / "project"
        project.mkdir()
        out = root / "result"
        attempt = "c" * 32
        source = project / "test_one.py"
        source.write_text(
            "import unittest,time,pathlib\nclass Run(unittest.TestCase):\n def test_one(self):\n  pathlib.Path('running.proof').touch(exist_ok=False)\n  time.sleep(1.0)\n  print('FINISHED_ONCE')\n"
        )
        args = SimpleNamespace(
            operation="py-test",
            project=project,
            include=[source.name],
            output=out,
            scheduled_attempt=attempt,
        )
        job = wk / "data/jobs" / attempt
        folder = out / attempt

        def cut(reader, writer, where, request):
            self.assertEqual(where, folder)
            self.assertEqual(request["attempt"], attempt)
            until = time.monotonic() + 5
            while time.monotonic() < until and not (job / "work/running.proof").exists():
                time.sleep(0.02)
            self.assertTrue((job / "work/running.proof").is_file())
            self.assertEqual(json.loads((job / "state.json").read_bytes())["phase"], "running")
            self.assertFalse((job / "receipt.json").exists())
            writer.close()
            reader.close()
            raise EOFError("cut active transfer")

        with subprocess.Popen(
            cli, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as p:
            assert p.stdin and p.stdout
            hello = packet(p.stdout)
            compute.validate_peer(dev, hello)
            with (
                patch.object(compute, "confirm", side_effect=cut),
                self.assertRaisesRegex(EOFError, "cut active"),
            ):
                compute.submit(args, dev, p.stdout, p.stdin, dict(hello, route="local"))
            self.assertNotEqual(p.wait(timeout=10), 0)
        self.assertEqual(json.loads((job / "state.json").read_bytes())["phase"], "finished")
        self.assertFalse((job / "work").exists())
        source.unlink()
        config = root / "devices.json"
        config.write_text(json.dumps(dict(devices=[dev])))
        cmd = [
            sys.executable,
            "-IB",
            BASE / "src/hermes_compute/controller/compute.py",
            "--config",
            config,
            "recover",
            dev["id"],
            "--attempt",
            attempt,
            "--output",
            out,
        ]
        request = folder / "request.json"
        saved = request.read_bytes()
        data = json.loads(saved)
        self.assertEqual(data["route"], "local")
        with patch.object(
            compute, "connect", side_effect=AssertionError("unexpected contact")
        ) as connect:
            request_args = SimpleNamespace(action="recover", output=out, attempt=attempt, route=None)
            with self.assertRaises(ValueError):
                compute.request(request_args, dict(dev, root=dev["root"] + "-other"))
            with self.assertRaises(ValueError):
                compute.request(SimpleNamespace(**{**vars(request_args), "route": "alternative"}), dev)
            connect.assert_not_called()
        request.write_text(json.dumps(dict(data, route="other")))
        failed = subprocess.run(cmd, capture_output=True, timeout=10)
        self.assertNotEqual(failed.returncode, 0, "restored through a different route")
        self.assertTrue(job.exists())
        request.write_bytes(saved)
        retrieved = subprocess.run(cmd, capture_output=True, timeout=10, check=True)
        done = json.loads(retrieved.stdout)
        self.assertEqual(done["attempt"], attempt)
        self.assertTrue(done["clean"])
        self.assertEqual(done["status"], "done")
        self.assertEqual((folder / "test-report.txt").read_bytes().count(b"FINISHED_ONCE"), 1)
        self.assertFalse(list((wk / "data/jobs").iterdir()))
        self.assertFalse(list((wk / "data/.state").iterdir()))
        self.assertNotEqual(subprocess.run(cmd, capture_output=True, timeout=10).returncode, 0)


if __name__ == "__main__":
    unittest.main()
