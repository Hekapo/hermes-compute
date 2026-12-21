"""Exercise the full controller and the deployed pyz as two separate processes."""

import hashlib
import json
import shutil
import subprocess as sp
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]


class Frames(unittest.TestCase):
    def test_bad_frames(self):
        from io import BytesIO

        self.assertTrue((BASE / "src/hermes_compute/common/wire.py").is_file(), "missing frame reader")
        sys.path.insert(0, str(BASE / "src"))
        from hermes_compute.common.wire import packet, read_blob

        for b in (b'{"a":2,"a":3}\n', b"[]\n", b"{}", b"{}" * 5000000):
            with self.assertRaises((ValueError, EOFError)):
                packet(BytesIO(b))
        for b, n in ((b"", 3), (b"x", True), (b"", -1), (b"x", 300_000_000)):
            with self.assertRaises((ValueError, EOFError)):
                read_blob(BytesIO(b), n, 512)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "Linux integration")
class Contract(unittest.TestCase):
    def call(self, *args, ok=True):
        p = sp.run(
            [sys.executable, "-ISB", str(BASE / "src/hermes_compute/controller/compute.py"), *map(str, args)],
            capture_output=True,
            timeout=45,
        )
        self.assertEqual(p.returncode == 0, ok, (p.stdout, p.stderr))
        return json.loads(p.stdout)

    def setUp(self):
        self.assertTrue((BASE / "src/hermes_compute/controller/compute.py").is_file(), "controller not yet implemented")
        t = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = t / "worker home"
        self.root.mkdir()
        self.cfg = t / "config.json"
        self.projects = t / "project"
        self.projects.mkdir()
        self.out = t / "collected"
        self.bundle = self.root / "worker.pyz"
        self.call("bundle", self.bundle)
        cmd = [
            sys.executable,
            "-ISB",
            str(self.bundle),
            "init",
            "--cache-mib",
            "4",
            "--operations",
            "pycheck,py-test",
        ]
        p = sp.run(cmd, capture_output=True, timeout=12)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.device = json.loads(p.stdout)["device"]
        self.device.update(id="local", routes=[dict(name="test", local=True)])
        self.cfg.write_text(json.dumps({"devices": [self.device]}))
        self.prefix = ["--config", self.cfg]
        (self.projects / "A.py").write_text("v = 1\n")
        (self.projects / "B.py").write_text("v = 2\n")
        self.common = ["run", "local", "--project", self.projects, "--output", self.out]

    def test_queue_assignment(self):
        sys.path.insert(0, str(BASE / "src"))
        import argparse

        from hermes_compute.controller import compute

        args = argparse.Namespace(
            action="run",
            route=None,
            operation="pycheck",
            project=self.projects,
            include=["A.py"],
            output=self.out,
            scheduled_attempt="a" * 32,
        )
        result = compute.request(args, self.device)
        self.assertEqual(result["attempt"], args.scheduled_attempt)
        self.assertTrue(result["clean"])
        args.scheduled_attempt = "../no"
        with self.assertRaises(ValueError):
            compute.request(args, self.device)
        self.assertFalse(list((self.root / "data/jobs").iterdir()))

    def test_delta_and_cleanup(self):
        first = self.call(
            *self.prefix, *self.common, "--operation", "pycheck", "--include", "A.py", "B.py"
        )
        self.assertTrue(first["clean"])
        self.assertEqual(first["sent_bytes"], 12)
        path = self.out / first["attempt"]
        self.assertEqual(hashlib.sha256((path / "result.zip").read_bytes()).hexdigest(), first["sha256"])
        with zipfile.ZipFile(path / "result.zip") as z:
            self.assertEqual(sorted(z.namelist()), ["A.pyc", "B.pyc"])
        (self.projects / "A.py").write_text("v = 3\n")
        second = self.call(
            *self.prefix, *self.common, "--operation", "pycheck", "--include", "A.py", "B.py"
        )
        self.assertEqual(second["sent_bytes"], 6)
        self.assertNotEqual(second["snapshot"], first["snapshot"])
        self.assertEqual(self.call(*self.prefix, "probe", "local")["attempts"], [])
        self.assertEqual(list((self.root / "data/jobs").iterdir()), [])

    def test_default_no_cache_or_disk_growth(self):
        root = self.root.parent / "fresh"
        root.mkdir()
        bundle = root / "worker.pyz"
        self.call("bundle", bundle)
        self.assertEqual(self.bundle.read_bytes(), bundle.read_bytes())
        p = sp.run([sys.executable, "-ISB", bundle, "init"], capture_output=True, timeout=10, check=True)
        self.cfg.write_text(json.dumps({"devices": [dict(json.loads(p.stdout)["device"], id="local")]}))

        def contents():
            return {
                f.relative_to(root): f.read_bytes() if f.is_file() else None for f in root.rglob("*")
            }

        before = contents()
        for _ in range(2):
            reply = self.call(*self.prefix, *self.common, "--operation", "pycheck", "--include", "A.py")
            self.assertTrue(reply["clean"])
            self.assertEqual(reply["sent_bytes"], 6)
            self.assertEqual(contents(), before)

    def test_bad_recipe_never_leaves_running_attempt(self):
        (self.projects / "note.txt").write_text("input without Python sources")
        self.call(
            *self.prefix, *self.common, "--operation", "pycheck", "--include", "note.txt", ok=False
        )
        self.assertEqual(self.call(*self.prefix, "probe", "local")["attempts"], [])
        self.assertFalse(self.out.exists())

    def test_no_launch_on_partial_transfer(self):
        self.interrupt(partial=True)
        self.assertEqual(self.call(*self.prefix, "probe", "local")["attempts"], [])
        self.assertEqual(list((self.root / "data/cache").iterdir()), [])

    def interrupt(self, partial=False):
        sys.path.insert(0, str(BASE / "src"))
        from hermes_compute.projects import snapshot
        from hermes_compute.common.wire import packet, read_blob, send

        manifest, blobs = snapshot.collect(self.projects, ["A.py"])
        key = snapshot.key(manifest)
        with sp.Popen([sys.executable, "-ISB", str(self.bundle)], stdin=sp.PIPE, stdout=sp.PIPE) as p:
            assert p.stdin is not None and p.stdout is not None
            self.assertEqual(packet(p.stdout)["owner"], self.device["owner"])
            send(
                p.stdin,
                op="run",
                owner=self.device["owner"],
                operation="pycheck",
                snapshot=key,
                manifest=manifest,
                sizes={h: len(buf) for h, buf in blobs.items()},
            )
            ready = packet(p.stdout)
            self.assertEqual(ready["kind"], "ready", ready)
            a = ready["attempt"]
            data = blobs[ready["missing"][0]]
            if partial:
                p.stdin.write(data[:2])
                p.stdin.close()
                self.assertNotEqual(p.wait(timeout=8), 0)
                return
            p.stdin.write(data)
            send(p.stdin, op="start", attempt=a)
            self.assertEqual(packet(p.stdout)["kind"], "active")
            receipt = packet(p.stdout)["receipt"]
            self.assertEqual(receipt["status"], "done")
            read_blob(p.stdout, receipt["log_size"], 131072)
            result = read_blob(p.stdout, receipt["size"], 1000000)
            p.stdin.close()
            self.assertNotEqual(p.wait(timeout=8), 0)
        folder = self.out / a
        folder.mkdir(parents=True)
        request = dict(
            device="local",
            owner=self.device["owner"],
            attempt=a,
            operation="pycheck",
            snapshot=key,
            sent_bytes=len(data),
            route="test",
        )
        (folder / "request.json").write_text(json.dumps(request))
        self.assertFalse((self.root / "data/jobs" / a / "work").exists())
        return folder, result

    def test_disconnect_before_ack_and_recover_without_rebuilding(self):
        folder, result = self.interrupt()
        (self.projects / "A.py").unlink()
        self.call(*self.prefix, *self.common, "--operation", "pycheck", "--include", "B.py", ok=False)
        self.assertEqual(self.call(*self.prefix, "sweep", "local")["pending"], [folder.name])
        retry = ["recover", "local", "--attempt", folder.name, "--output", self.out]
        state = self.root / "data/jobs" / folder.name / "state.json"
        saved = json.loads(state.read_bytes())["receipt"]
        self.assertIs(type(saved.get("worker_elapsed_ms")), int)
        self.assertGreater(saved["worker_elapsed_ms"], 0)
        recovered = self.call(*self.prefix, *retry)
        self.assertTrue(recovered["clean"])
        self.assertEqual(recovered["worker_elapsed_ms"], saved["worker_elapsed_ms"])
        self.assertEqual((self.out / folder.name / "result.zip").read_bytes(), result)
        self.assertEqual(self.call(*self.prefix, "probe", "local")["attempts"], [])
        self.call(*self.prefix, *retry, ok=False)

    def test_expired_result_cannot_be_fetched(self):
        folder, _ = self.interrupt()
        state = self.root / "data/jobs" / folder.name / "state.json"
        self.assertEqual(json.loads(state.read_bytes())["phase"], "finished")
        state.write_text(json.dumps(dict(json.loads(state.read_bytes()), expires=time.time() - 1)))
        reply = self.call(
            *self.prefix, "recover", "local", "--attempt", folder.name, "--output", self.out, ok=False
        )
        self.assertIn("expired-undelivered", reply["error"])
        self.assertFalse((folder / "result.zip").exists())
        self.assertEqual(self.call(*self.prefix, "probe", "local")["attempts"], [])

    def test_retry_after_removed_folder_before_marker_unlink(self):
        sys.path.insert(0, str(BASE / "src"))
        from hermes_compute.worker.storage import Store

        store = Store(self.root / "data", self.device["owner"], 1024**3, 1024**3, 3600, 4 * 1024**2)
        victim = store.begin("d" * 32, 0)
        victim.rmdir()
        self.assertEqual(store.attempts(), ["d" * 32])
        self.assertEqual(self.call(*self.prefix, "sweep", "local")["pending"], [])
        self.assertEqual(store.attempts(), [])

    def test_deny_and_failure(self):
        self.call(*self.prefix, *self.common, "--operation", "java", "--include", "A.py", ok=False)
        (self.projects / "A.py").write_text("invalid syntax!")
        bad = self.call(
            *self.prefix, *self.common, "--operation", "pycheck", "--include", "A.py", ok=False
        )
        self.assertEqual(bad["status"], "failed")
        self.assertTrue(bad["clean"])
        self.assertTrue((self.out / bad["attempt"] / "log.txt").is_file())
        self.assertEqual(self.call(*self.prefix, "probe", "local")["attempts"], [])

    def test_cancel(self):
        (self.projects / "test_sleep.py").write_text(
            "import time,unittest\nclass Long(unittest.TestCase):\n def test_wait(self): time.sleep(20)\n"
        )
        proc = sp.Popen(
            [
                sys.executable,
                "-ISB",
                str(BASE / "src/hermes_compute/controller/compute.py"),
                *map(str, self.prefix + self.common),
                "--operation",
                "py-test",
                "--include",
                "test_sleep.py",
            ],
            stdout=sp.PIPE,
            stderr=sp.PIPE,
        )
        try:
            for _ in range(90):
                active = list(self.out.glob("*/active.json"))
                if active or proc.poll() is not None:
                    break
                time.sleep(0.1)
            self.assertTrue(active)
            req = active[0].parent
            self.call(*self.prefix, "cancel", "local", "--attempt", req.name)
            data, err = proc.communicate(timeout=14)
            self.assertNotEqual(proc.returncode, 0)
            summary = json.loads(data)
            self.assertEqual(summary["status"], "cancelled", err)
            self.assertTrue(summary["clean"])
            self.assertEqual(list((self.root / "data/jobs").iterdir()), [])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    unittest.main()
