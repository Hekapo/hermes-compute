"""Exercise the isolated source entry point, not just imported functions."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[2]


class CommandLine(unittest.TestCase):
    def cli(self, *args, status=0):
        launcher = ROOT / "scripts/hermes-compute.py"
        self.assertTrue(launcher.is_file(), "missing source launcher")
        result = subprocess.run([sys.executable, "-ISB", launcher, *args],
                                cwd=self.tmp, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, status, result.stderr)
        return result.stdout

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_flat_release_entry_points_without_package_path(self):
        dest = self.tmp / 'release'
        subprocess.run([sys.executable, '-IB', ROOT / 'scripts/build_release.py', dest, '--no-smoke'],
                       check=True, cwd=self.tmp, capture_output=True, timeout=15)
        for name in ('model_task', 'compute_jobs', 'model_probe'):
            with self.subTest(name=name):
                args = ['--help'] if name == 'model_probe' else [str(self.tmp)]
                result = subprocess.run([sys.executable, '-IB', dest / (name + '.py'), *args],
                                        input=b'{}', cwd=self.tmp, capture_output=True, timeout=5)
                self.assertEqual(result.stderr, b'')
                if name == 'model_probe':
                    self.assertEqual(result.returncode, 0)
                    self.assertIn(b'usage:', result.stdout)
                else:
                    self.assertEqual(result.returncode, 1)
                    self.assertIn('error', json.loads(result.stdout))

    def test_isolated_bundles(self):
        for command, count in (("bundle", 21), ("bundle-receiver", 4)):
            path = self.tmp / (command + ".pyz")
            info = json.loads(self.cli(command, path))
            self.assertEqual(info["bundle"], str(path))
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(len(archive.namelist()), count)
                self.assertIn("__main__.py", archive.namelist())
                self.assertIsNone(archive.testzip())
            before = path.read_bytes()
            self.cli(command, path, status=2)
            self.assertEqual(path.read_bytes(), before)

    def test_help_and_legacy_commands(self):
        self.assertIn(b"devices", self.cli())
        for cmd in ("worker install", "worker status", "controller start", "projects list",
                    "devices", "compute.py", "fleet.py", "dispatch.py", "projects.py", "install_worker.py"):
            with self.subTest(command=cmd):
                self.assertIn(b"usage:", self.cli(*cmd.split(), "--help"))
        self.cli("not-a-command", status=2)

    def test_local_inventory(self):
        self.tmp.chmod(0o700)
        registry = self.tmp / "devices.json"
        registry.write_text('{"devices": []}')
        registry.chmod(0o600)
        self.assertEqual(json.loads(self.cli("devices", "--config", registry)), [])
        policy = self.tmp / "collaboration.json"
        policy.write_text('{"sample": {"root": "hidden"}}')
        policy.chmod(0o600)
        self.assertEqual(json.loads(self.cli("projects", "list", "--root", self.tmp)), ["sample"])
