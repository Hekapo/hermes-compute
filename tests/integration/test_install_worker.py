"""Offline installer checks; all worker state lives inside temporary directories."""

import hashlib
import json
import os
import runpy
import signal
import stat
import subprocess as sp
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
INSTALLER = BASE / "src/hermes_compute/worker/install_worker.py"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class WorkerFixture(unittest.TestCase):
    operation = "py-test"

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="worker-installer-")))
        self.temp = temp.resolve()
        self.root = self.temp / "worker home"
        self.registration = self.temp / "private registration.json"
        self.archive = self.temp / "release.pyz"
        result = sp.run(
            [sys.executable, "-ISB", str(BASE / "src/hermes_compute/controller/compute.py"), "bundle", str(self.archive)],
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, "offline worker fixture did not build")
        self.pin = digest(self.archive)
        self.assertEqual(json.loads(result.stdout)["sha256"], self.pin)

    def cli(self, action, *arguments):
        return sp.run(
            [sys.executable, "-IB", str(INSTALLER), action, "--root", str(self.root), *arguments],
            capture_output=True,
            timeout=12,
        )

    def install(self, *, archive=None, pin=None, registration=None, extra=()):
        return self.cli("install", *self.install_args(archive, pin, registration), *extra)

    def install_args(self, archive=None, pin=None, registration=None):
        return (
            "--archive",
            str(archive or self.archive),
            "--sha256",
            pin or self.pin,
            "--registration-out",
            str(registration or self.registration),
            "--operations",
            self.operation,
            "--reserve-mib",
            "1",
        )

    def assert_private_output(self, result, owner):
        if owner.encode() in result.stdout + result.stderr:
            self.fail("installer exposed the registration credential")

    def verify(self, pin=None):
        return self.cli("verify", "--sha256", pin or self.pin)


@unittest.skipUnless(sys.platform == "linux", "native Linux acceptance")
class Installer(WorkerFixture):
    def test_confirm_intended_policy_change_but_reject_core_change(self):
        self.assertEqual(self.install().returncode, 0)
        reg = digest(self.registration)
        p = self.root / "policy.json"

        def accept(*extra):
            return self.cli("accept-policy", "--sha256", self.pin, "--policy-sha256", digest(p), *extra)

        def edit(*args):
            job = sp.run(
                [sys.executable, "-ISB", self.root / "worker.pyz", *args],
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(job.returncode, 0)

        edit("protect", "--game", "DemoGame")
        self.assertNotEqual(self.verify().returncode, 0)
        self.assertNotEqual(accept().returncode, 0)
        self.assertEqual(accept("--confirm").returncode, 0, "approved policy change breaks installer")
        edit("approve-source", "testpy", "--include", "demo.py")
        self.assertEqual(accept("--confirm").returncode, 0)
        self.assertEqual(self.verify().returncode, 0)
        saved = p.read_bytes()
        p.write_bytes(json.dumps(dict(json.loads(saved), operations=["java"])).encode())
        self.assertNotEqual(accept("--confirm").returncode, 0)
        self.assertEqual(reg, digest(self.registration))
        p.write_bytes(saved)
        self.assertEqual(self.uninstall("--confirm").returncode, 0)

    def test_verifies_installation_without_touching_registration_or_policy(self):
        self.assertEqual(self.install().returncode, 0)
        before = [digest(p) for p in (self.registration, self.root / "policy.json")]
        result = self.verify()
        self.assertEqual(result.returncode, 0)
        self.assertEqual([digest(p) for p in (self.registration, self.root / "policy.json")], before)
        self.assert_private_output(result, json.loads(self.registration.read_bytes())["device"]["owner"])
        self.assertNotEqual(self.verify("0" * 64).returncode, 0)

    def test_verify_refuses_store_marker_tampering(self):
        self.assertEqual(self.install().returncode, 0)
        marker = self.root / "data" / ".owner"
        marker.write_bytes(marker.read_bytes() + b" ")
        self.assertNotEqual(self.verify().returncode, 0)

    def test_receipt_binds_store_birth_ids_as_well_as_inodes(self):
        self.assertEqual(self.install().returncode, 0)
        worker_ids = json.loads((self.root / "data" / ".owner").read_bytes())[2:]
        self.assertEqual(len(worker_ids), 4)
        self.assertTrue(all(len(entry) == 3 and entry[2] for entry in worker_ids))
        paths = ("data", "data/jobs", "data/.state", "data/cache")
        receipt = json.loads((self.root / ".install-receipt.json").read_bytes())
        self.assertEqual([receipt["directories"][path] for path in paths], worker_ids)

    def test_verify_refuses_moved_installation(self):
        self.assertEqual(self.install().returncode, 0)
        self.root = self.root.rename(self.temp / "different worker home")
        self.assertNotEqual(self.verify().returncode, 0)
        self.assertNotEqual(self.uninstall("--confirm").returncode, 0)
        self.assertEqual(digest(self.root / "worker.pyz"), self.pin)

    def test_install_rejects_root_not_accepted_by_registration_import(self):
        self.root = self.temp / "worker#home"
        self.assertNotEqual(self.install().returncode, 0)
        self.assertFalse(self.root.exists())
        self.assertFalse(self.registration.exists())

    def test_wrong_hash_does_not_execute_archive(self):
        witness = self.temp / "executed"
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr("__main__.py", f"open({str(witness)!r}, 'w').close()\n")
        self.assertNotEqual(digest(self.archive), self.pin)
        self.assertNotEqual(self.install().returncode, 0)
        self.assertFalse(witness.exists())
        self.assertFalse(self.root.exists())
        self.assertFalse(self.registration.exists())

    def test_install_does_not_issue_default_operations(self):
        result = self.cli(
            "install",
            "--archive",
            str(self.archive),
            "--sha256",
            self.pin,
            "--registration-out",
            str(self.registration),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.root.exists())

    def test_russian_status_has_utf8_even_with_legacy_stdio(self):
        result = sp.run(
            [
                sys.executable,
                "-IB",
                "-X",
                "utf8=0",
                str(INSTALLER),
                "install",
                "--root",
                str(self.root),
                *self.install_args(),
            ],
            env=dict(os.environ, LC_ALL="C"),
            capture_output=True,
            timeout=12,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("Установка проверена", result.stdout.decode("utf-8"))

    def test_hash_matching_non_zipapp_is_refused_before_install(self):
        invalid = self.temp / "wrong release.pyz"
        invalid.write_bytes(b"not a zipapp\n")
        result = self.install(archive=invalid, pin=digest(invalid))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.root.exists())
        self.assertFalse(self.registration.exists())

    def test_existing_registration_is_not_overwritten(self):
        self.registration.write_bytes(b"outside")
        self.assertNotEqual(self.install().returncode, 0)
        self.assertFalse(self.root.exists())
        self.assertEqual(self.registration.read_bytes(), b"outside")

    def release(self):
        path = self.temp / "next release.pyz"
        path.write_bytes(self.archive.read_bytes())
        with zipfile.ZipFile(path, "a") as archive:
            archive.writestr("test-release.txt", "v2\n")
        self.assertNotEqual(digest(path), self.pin)
        return path

    def update_args(self, release, old, new):
        return "--archive", str(release), "--sha256", old, "--new-sha256", new

    def test_atomically_updates_archive_without_reinitializing(self):
        self.assertEqual(self.install().returncode, 0)
        before = [digest(p) for p in (self.registration, self.root / "policy.json")]
        release = self.release()
        new_pin = digest(release)
        result = self.cli("update", *self.update_args(release, self.pin, new_pin))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(digest(self.root / "worker.pyz"), new_pin)
        self.assertNotEqual(self.verify().returncode, 0)
        self.assertEqual(self.verify(new_pin).returncode, 0)
        self.assertEqual([digest(p) for p in (self.registration, self.root / "policy.json")], before)
        self.assert_private_output(result, json.loads(self.registration.read_bytes())["device"]["owner"])

    def test_update_rejects_bad_current_or_new_hash(self):
        self.assertEqual(self.install().returncode, 0)
        release = self.release()
        bad_new = self.cli("update", *self.update_args(release, self.pin, "0" * 64))
        self.assertNotEqual(bad_new.returncode, 0)
        self.assertNotEqual(
            self.cli("update", *self.update_args(release, "0" * 64, digest(release))).returncode,
            0,
        )
        self.assertEqual(digest(self.root / "worker.pyz"), self.pin)
        self.assertEqual(self.verify().returncode, 0)

    def test_update_refuses_held_worker_lock(self):
        import fcntl

        self.assertEqual(self.install().returncode, 0)
        release = self.release()
        with (self.root / "worker.lock").open("r+b") as worker:
            fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.cli("update", *self.update_args(release, self.pin, digest(release)))
        self.assertIn("занят", result.stderr.decode())
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.verify().returncode, 0)

    def test_hash_matching_zip_without_entrypoint_does_not_replace_worker(self):
        self.assertEqual(self.install().returncode, 0)
        invalid = self.temp / "wrong release.pyz"
        with zipfile.ZipFile(invalid, "x") as archive:
            archive.writestr("other.py", "pass\n")
        result = self.cli("update", *self.update_args(invalid, self.pin, digest(invalid)))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.verify().returncode, 0)

    def uninstall(self, *arguments, pin=None):
        return self.cli("uninstall", "--sha256", pin or self.pin, *arguments)

    def test_uninstalls_only_verified_files_after_confirmation(self):
        self.assertEqual(self.install().returncode, 0)
        private_hash = digest(self.registration)
        self.assertNotEqual(self.uninstall().returncode, 0)
        self.assertEqual(self.verify().returncode, 0)
        result = self.uninstall("--confirm")
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.root.exists())
        self.assertEqual(digest(self.registration), private_hash)
        self.assertEqual(digest(self.archive), self.pin)
        self.assert_private_output(result, json.loads(self.registration.read_bytes())["device"]["owner"])

    def test_uninstall_refuses_foreign_data_before_removing_any_file(self):
        self.assertEqual(self.install().returncode, 0)
        foreign = self.root / "data" / "cache" / "outside.txt"
        foreign.write_bytes(b"not installer-owned")
        before = {p: digest(p) for p in self.root.rglob("*") if p.is_file()}
        result = self.uninstall("--confirm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("посторонние данные", result.stderr.decode())
        self.assertEqual({p: digest(p) for p in self.root.rglob("*") if p.is_file()}, before)

    def test_uninstall_refuses_hardlinked_file(self):
        self.assertEqual(self.install().returncode, 0)
        outside = self.temp / "other archive.pyz"
        os.link(self.root / "worker.pyz", outside)
        self.assertNotEqual(self.uninstall("--confirm").returncode, 0)
        self.assertEqual(digest(self.root / "worker.pyz"), self.pin)
        self.assertEqual(digest(outside), self.pin)

    def test_uninstall_refuses_held_worker_lock(self):
        import fcntl

        self.assertEqual(self.install().returncode, 0)
        with (self.root / "worker.lock").open("r+b") as worker:
            fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.uninstall("--confirm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("занят", result.stderr.decode())
        self.assertEqual(self.verify().returncode, 0)

    def test_uninstall_refuses_persisted_running_attempt_without_lock(self):
        self.assertEqual(self.install().returncode, 0)
        attempt = self.root / "data" / "jobs" / ("a" * 32)
        attempt.mkdir()
        state = attempt / "state.json"
        state.write_bytes(b'{"phase":"running"}')
        result = self.uninstall("--confirm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("незавершённые попытки", result.stderr.decode())
        self.assertTrue(state.exists())
        self.assertEqual(digest(self.root / "worker.pyz"), self.pin)

    def patched_cli(self, hook, action, *arguments):
        script = (
            "import os, runpy, signal, sys\nfrom pathlib import Path\n"
            "installer = runpy.run_path(sys.argv[1]); sys.argv = sys.argv[1:]\n"
            + hook
            + "\nsys.exit(installer['cli']())\n"
        )
        cmd = [sys.executable, "-IB", "-c", script, str(INSTALLER), action, "--root", str(self.root)]
        return sp.run([*cmd, *arguments], capture_output=True, timeout=12)

    def test_interrupted_init_never_publishes_partial_registration(self):
        partial = self.temp / "partial.pyz"
        with zipfile.ZipFile(partial, "x") as archive:
            archive.writestr(
                "__main__.py",
                """
import sys, time
from pathlib import Path
Path('data').mkdir()
sys.stdout.write('private-incomplete-frame')
sys.stdout.flush()
time.sleep(5)
""",
            )
        pin = digest(partial)
        cmd = [
            sys.executable,
            "-IB",
            str(INSTALLER),
            "install",
            "--root",
            str(self.root),
            *self.install_args(partial, pin),
        ]
        with sp.Popen(cmd, stdout=sp.PIPE, stderr=sp.PIPE) as process:
            try:
                deadline = time.monotonic() + 3
                while not (self.root / "data").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue((self.root / "data").exists(), "fixture never entered init")
                process.send_signal(signal.SIGTERM)
                out, err = process.communicate(timeout=3)
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertEqual(process.returncode, 130)
        self.assertNotIn(b"private-incomplete-frame", out + err)
        self.assertFalse(self.registration.exists())
        self.assertNotEqual(self.verify(pin).returncode, 0)
        self.assertNotEqual(self.uninstall("--confirm", pin=pin).returncode, 0)

    def test_interrupt_before_archive_replacement_preserves_old_install(self):
        self.assertEqual(self.install().returncode, 0)
        release = self.release()
        result = self.patched_cli(
            "os.replace = lambda *_: signal.raise_signal(signal.SIGINT)",
            "update",
            *self.update_args(release, self.pin, digest(release)),
        )
        self.assertEqual(result.returncode, 130)
        self.assertEqual(self.verify().returncode, 0)
        self.assertFalse(list(self.temp.glob(".compute-update-*")))

    def test_interrupt_after_archive_replacement_preserves_new_install(self):
        self.assertEqual(self.install().returncode, 0)
        release = self.release()
        new_pin = digest(release)
        result = self.patched_cli(
            "original = os.replace\n"
            "def replace(*args):\n"
            "    original(*args)\n"
            "    signal.raise_signal(signal.SIGINT)\n"
            "os.replace = replace",
            "update",
            *self.update_args(release, self.pin, new_pin),
        )
        self.assertEqual(result.returncode, 130)
        self.assertEqual(self.verify(new_pin).returncode, 0)
        self.assertFalse(list(self.temp.glob(".compute-update-*")))
        self.assertEqual(self.uninstall("--confirm", pin=new_pin).returncode, 0)

    def test_uninstall_finishes_if_interrupted_during_mutation(self):
        self.assertEqual(self.install().returncode, 0)
        result = self.patched_cli(
            "original = Path.unlink\n"
            "def unlink(path, *args, **kwargs):\n"
            "    if path.name == 'worker.pyz':\n"
            "        signal.raise_signal(signal.SIGINT)\n"
            "    return original(path, *args, **kwargs)\n"
            "Path.unlink = unlink",
            "uninstall",
            "--sha256",
            self.pin,
            "--confirm",
        )
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.root.exists())
        self.assertTrue(self.registration.is_file())

    def test_installs_real_worker_and_writes_private_registration(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, "install CLI did not initialize the real worker")
        self.assertEqual(digest(self.root / "worker.pyz"), self.pin)
        self.assertEqual(stat.S_IMODE(self.registration.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        device = json.loads(self.registration.read_bytes())["device"]
        policy = json.loads((self.root / "policy.json").read_bytes())
        self.assertTrue(device["owner"] == policy["owner"], "wrong registration credential")
        self.assertEqual(device["root"], str(self.root))
        self.assertEqual(device["routes"], [{"name": "local", "local": True}])
        self.assertEqual(policy["operations"], ["py-test"])
        self.assert_private_output(result, device["owner"])
        registry = runpy.run_path(str(BASE / "src/hermes_compute/network/routes.py"))["devices"]({"devices": [device]})
        self.assertEqual(list(registry), ["builder"])


class WindowsAclPolicy(unittest.TestCase):
    def test_only_fresh_private_output_can_normalize_windows_group_owner(self):
        rules = runpy.run_path(str(INSTALLER))
        self.assertIn("_new_windows_owner", rules)
        normalize = rules["_new_windows_owner"]
        sid = "S-1-5-21-1-2-3-1001"
        own = f"D:AI(A;ID;FA;;;{sid})"
        self.assertFalse(normalize(sid, sid, own, False))
        self.assertTrue(normalize("S-1-5-32-544", sid, own, False))
        self.assertTrue(normalize("S-1-5-32-544", sid, own + "(A;;FA;;;SY)", True))
        for owner, acl in [
            (sid + "1", own),
            ("S-1-5-32-544", own + "(A;;FR;;;BU)"),
            ("S-1-5-32-544", own + "(A;;FR;;;BA)"),
        ]:
            with self.assertRaises(rules["Refused"]):
                normalize(owner, sid, acl, False)

    def test_registration_acl_admits_only_current_sid(self):
        check = runpy.run_path(str(INSTALLER)).get("windows_private_acl", lambda *_: False)
        sid = "S-1-5-21-1-2-3-1001"
        self.assertTrue(check(f"D:P(A;OICI;FA;;;{sid})", sid, True))
        self.assertTrue(check(f"D:AI(A;ID;FA;;;{sid})", sid, True))
        self.assertFalse(check(f"D:AI(A;ID;FA;;;{sid})(A;;FR;;;BU)", sid, True))
        self.assertFalse(check(f"D:AI(A;ID;FA;;;{sid})(A;;FA;;;BA)", sid, True))
        self.assertFalse(check("D:NO_ACCESS_CONTROL", sid, True))
        self.assertTrue(check(f"D:P(A;;FA;;;{sid})(A;;FA;;;BA)", sid, False))


@unittest.skipUnless(sys.platform == "win32", "requires separate Windows NTFS acceptance")
class WindowsInstaller(WorkerFixture):
    operation = "pycheck"

    def test_private_registration_and_offline_lifecycle(self):
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.verify().returncode, 0)
        new_archive = self.temp / "next release.pyz"
        new_archive.write_bytes(self.archive.read_bytes())
        with zipfile.ZipFile(new_archive, "a") as archive:
            archive.writestr("test-release.txt", "v2\n")
        new_pin = digest(new_archive)
        self.assertEqual(
            self.cli(
                "update", "--archive", str(new_archive), "--sha256", self.pin, "--new-sha256", new_pin
            ).returncode,
            0,
        )
        self.assertEqual(self.verify(new_pin).returncode, 0)
        self.assertEqual(self.cli("uninstall", "--confirm", "--sha256", new_pin).returncode, 0)
        self.assertTrue(self.registration.is_file())
        self.assertFalse(self.root.exists())


if __name__ == "__main__":
    unittest.main()
