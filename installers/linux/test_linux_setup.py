"""Offline Linux acceptance through the standalone artifact and real Worker init."""

import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class LinuxSetup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Never use the real home, cwd, or global temporary directory for Worker state.
        cls.area = Path(cls.enterClassContext(tempfile.TemporaryDirectory(
            prefix="linux-setup-test-", dir=os.environ.get("TMPDIR") or Path.home())))
        cls.archive = cls.area / "fixture.pyz"
        result = cls.run_python(PROJECT / "src/hermes_compute/controller/compute.py", "bundle", cls.archive)
        if result.returncode or not cls.archive.is_file():
            raise AssertionError("local Worker fixture did not build")
        cls.pin = digest(cls.archive)
        if json.loads(result.stdout)["sha256"] != cls.pin:
            raise AssertionError("fixture pin does not match the output")

    @classmethod
    def run_python(cls, target, *args, cwd=None, env=None):
        return subprocess.run(
            [sys.executable, "-IB", target, *args], cwd=cwd or cls.area, env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=12,
        )

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.area)))
        self.home = self.temp / "home with spaces"
        self.home.mkdir(mode=0o700)
        self.base = self.home / ".hermes-compute-worker"
        self.root = self.base / "worker"
        self.reg = self.base / "registration.json"
        self.package = self.temp / "setup.pyz"
        self.cwd = self.temp / "unrelated working directory"
        self.cwd.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), DISPLAY="", WAYLAND_DISPLAY="")

    def build(self, *, pin=None, out=None):
        return self.run_python(HERE / "build.py", "--worker", self.archive,
                               "--worker-sha256", pin or self.pin, "--out", out or self.package)

    def built(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, "standalone package builder did not succeed")
        self.assertIn(digest(self.package), result.stdout)

    def setup(self, *args):
        return self.run_python(self.package, *args, cwd=self.cwd, env=self.env)

    def ok(self, result, text):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(text, result.stdout)

    def test_export_from_current_installation(self):
        self.built()
        self.ok(self.setup("install", "--confirm"), "Установка проверена")
        public = self.home / "work.hc-connect"
        args = ("invite", "--address", "192.168.10.8", "--out", public)
        self.assertNotEqual(self.setup(*args).returncode, 0)
        self.assertFalse(public.exists())
        if not Path("/etc/ssh/ssh_host_ed25519_key.pub").is_file():
            self.skipTest("system SSH host public key required")
        result = self.setup(*args, "--confirm")
        self.assertEqual(result.returncode, 0, "missing installer invitation")
        self.assertEqual(result.stdout.strip(), digest(public)[:20])
        data = json.loads(public.read_bytes())
        self.assertEqual(data["computer"]["root"], str(self.root))
        self.assertNotIn(json.loads(self.reg.read_bytes())["device"]["owner"], public.read_text())
        self.assertNotEqual(self.setup(*args, "--confirm").returncode, 0)
        self.assertEqual(result.stdout.strip(), digest(public)[:20])
        self.ok(self.setup("uninstall", "--confirm"), "Установка удалена")
        self.assertFalse(self.base.exists())

    def test_standalone_lifecycle(self):
        self.built()
        with zipfile.ZipFile(self.package) as package:
            self.assertCountEqual(package.namelist(),
                                  ["__main__.py", "install_worker.py", "worker.pyz", "worker.sha256"])
            self.assertEqual(package.read("worker.pyz"), self.archive.read_bytes())
        outside = self.home / "do-not-touch"
        outside.write_bytes(b"outside")
        install = self.setup("install", "--confirm")
        self.ok(install, "Установка проверена")
        self.assertEqual(digest(self.root / "worker.pyz"), self.pin)
        self.assertEqual(stat.S_IMODE(self.base.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.reg.stat().st_mode), 0o600)
        device = json.loads(self.reg.read_bytes())["device"]
        self.assertEqual(device["routes"], [{"name": "local", "local": True}])
        self.assertEqual(json.loads((self.root / "policy.json").read_bytes())["operations"], ["pycheck"])
        check = self.setup("verify")
        self.ok(check, "Установка проверена")
        remove = self.setup("uninstall", "--confirm")
        self.ok(remove, "Установка удалена")
        for result in (install, check, remove):
            if device["owner"] in result.stdout + result.stderr:
                self.fail("setup disclosed the registration credential")
        self.assertFalse(self.base.exists())
        self.assertEqual(outside.read_bytes(), b"outside")
        self.assertEqual(list(self.cwd.iterdir()), [])

    def gui_stub(self, action, confirm_exit):
        # Only the display adapter is fake. The packaged wizard and state changes are real.
        bin_dir = self.temp / "bin"
        bin_dir.mkdir()
        logs = self.temp / "dialogs.jsonl"
        zenity = bin_dir / "zenity"
        zenity.write_text(f"#!{sys.executable} -IB\n" + '''
import json, os, sys
args = sys.argv[1:]
with open(os.environ["DIALOG_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if "--list" in args:
    print(os.environ["ACTION"])
elif "--question" in args:
    print("MESA-EGL: warning: DRI3 error", file=sys.stderr)
    sys.exit(int(os.environ["CONFIRM_EXIT"]))
''', encoding="utf-8")
        zenity.chmod(0o700)
        self.env.update(DISPLAY=":fixture", PATH=str(bin_dir), DIALOG_LOG=str(logs),
                        ACTION=action, CONFIRM_EXIT=str(confirm_exit))
        return logs

    def test_graphical_decline_does_not_install(self):
        self.built()
        logs = self.gui_stub("install", 1)
        result = self.setup()
        self.assertEqual(result.returncode, 0, "cancelling the graphical confirmation failed")
        self.assertFalse(self.base.exists())
        choice, question = map(json.loads, logs.read_text().splitlines())
        self.assertIn("--list", choice)
        self.assertIn("--height=420", choice)
        self.assertIn("Создать приглашение", choice)
        self.assertIn("--question", question)
        self.assertIn("--default-cancel", question)
        self.assertTrue(any("Установить" in arg and str(self.base) in arg for arg in question))

    def test_graphical_accept_uses_the_same_installation(self):
        self.built()
        logs = self.gui_stub("install", 0)
        self.assertEqual(self.setup().returncode, 0, "graphical install failed")
        self.ok(self.setup("verify"), "Установка проверена")
        self.env["ACTION"] = "uninstall"
        self.assertEqual(self.setup().returncode, 0, "graphical uninstall failed")
        self.assertFalse(self.base.exists())
        dialogs = list(map(json.loads, logs.read_text().splitlines()))
        self.assertEqual([args[0] for args in dialogs],
                         ["--list", "--question", "--info", "--list", "--question", "--info"])
        self.assertTrue(any("Удалить" in arg and str(self.base) in arg for arg in dialogs[4]))

    def test_without_graphical_dependencies_prints_explicit_cli(self):
        self.built()
        self.env.update(DISPLAY=":fixture", PATH=str(self.temp / "missing"))
        result = self.setup()
        self.assertEqual(result.returncode, 2)
        self.assertIn("install --confirm", result.stdout)
        self.assertIn("Графический", result.stderr)
        self.assertFalse(self.base.exists())

    def test_bad_release_pin_never_produces_a_package(self):
        result = self.build(pin="0" * 64)
        self.assertEqual(result.returncode, 2)
        self.assertIn("SHA-256 архива не совпадает", result.stderr)
        self.assertFalse(self.package.exists())

    def test_builder_never_overwrites_an_existing_output(self):
        self.package.write_bytes(b"not yours")
        self.assertEqual(self.build().returncode, 2)
        self.assertEqual(self.package.read_bytes(), b"not yours")

    def test_altered_embedded_worker_is_refused_before_local_init(self):
        self.built()
        altered = self.temp / "altered.pyz"
        with zipfile.ZipFile(self.package) as original, zipfile.ZipFile(altered, "x") as copy:
            for name in original.namelist():
                entry = original.read(name)
                copy.writestr(name, entry + b"tampered" if name == "worker.pyz" else entry)
        self.package = altered
        result = self.setup("install", "--confirm")
        self.assertEqual(result.returncode, 2)
        self.assertIn("SHA-256 встроенного Worker не совпадает", result.stderr)
        self.assertFalse(self.base.exists())

    def test_unconfirmed_mutations_leave_state_unchanged(self):
        self.built()
        self.assertEqual(self.setup("install").returncode, 2)
        self.assertFalse(self.base.exists())
        self.ok(self.setup("install", "--confirm"), "Установка проверена")
        before = digest(self.reg)
        self.assertEqual(self.setup("uninstall").returncode, 2)
        self.assertEqual(digest(self.reg), before)
        self.ok(self.setup("verify"), "Установка проверена")

    def test_does_not_adopt_core_installation_without_wizard_marker(self):
        self.built()
        self.base.mkdir(mode=0o700)
        result = self.run_python(PROJECT / "src/hermes_compute/worker/install_worker.py", "install", "--root", self.root,
                                 "--archive", self.archive, "--sha256", self.pin,
                                 "--registration-out", self.reg, "--operations", "pycheck")
        self.ok(result, "Установка проверена")
        before = digest(self.reg)
        self.assertEqual(self.setup("install", "--confirm").returncode, 2)
        self.assertEqual(self.setup("uninstall", "--confirm").returncode, 2)
        self.assertEqual(digest(self.root / "worker.pyz"), self.pin)
        self.assertEqual(digest(self.reg), before)

    def test_refuses_to_delete_while_worker_lock_is_held(self):
        self.built()
        self.ok(self.setup("install", "--confirm"), "Установка проверена")
        with (self.root / "worker.lock").open("r+b") as worker_lock:
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.setup("uninstall", "--confirm")
            self.assertEqual(result.returncode, 2)
            self.assertIn("исполнитель или другой установщик занят", result.stderr)
        self.ok(self.setup("verify"), "Установка проверена")

    def test_changed_local_registration_blocks_removal(self):
        self.built()
        self.ok(self.setup("install", "--confirm"), "Установка проверена")
        self.reg.write_bytes(b"changed")
        result = self.setup("uninstall", "--confirm")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.reg.read_bytes(), b"changed")
        self.assertEqual(digest(self.root / "worker.pyz"), self.pin)

    def test_unknown_files_inside_worker_block_removal(self):
        self.built()
        self.ok(self.setup("install", "--confirm"), "Установка проверена")
        unknown = self.root / "data" / "jobs" / "foreign"
        unknown.write_bytes(b"not yours")
        result = self.setup("uninstall", "--confirm")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(unknown.read_bytes(), b"not yours")
        self.assertEqual(digest(self.root / "worker.pyz"), self.pin)

    def test_symlink_at_destination_does_not_reach_target(self):
        self.built()
        target = self.temp / "foreign destination"
        target.mkdir(mode=0o700)
        self.base.symlink_to(target, target_is_directory=True)
        self.assertEqual(self.setup("install", "--confirm").returncode, 2)
        self.assertEqual(self.setup("uninstall", "--confirm").returncode, 2)
        self.assertTrue(self.base.is_symlink())
        self.assertEqual(list(target.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
