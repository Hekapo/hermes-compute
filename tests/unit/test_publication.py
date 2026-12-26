"""Offline public-tree checks, including negative privacy and link controls."""
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class Publication(unittest.TestCase):
    def setUp(self):
        path = ROOT / "scripts/check_repository.py"
        self.assertTrue(path.is_file(), "missing publication check")
        self.check = runpy.run_path(str(path))["inspect_tree"]
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.doc = self.root / "README.md"
        self.doc.write_text("# Начало работы\n\n[назад](#начало-работы)\n")
        self.assertFalse(self.check(self.root, {"README.md"})[0])

    def test_publication_detects_ignored_modules_without_printing_private_paths(self):
        subprocess.run(['git', 'init', '-q'], cwd=self.root, check=True)
        scripts = self.root / 'scripts'
        scripts.mkdir()
        check = scripts / 'check_repository.py'
        check.write_bytes((ROOT / 'scripts/check_repository.py').read_bytes())
        (self.root / '.gitignore').write_text('*\n!/.gitignore\n!/README.md\n')

        def verify():
            return subprocess.run([sys.executable, '-IB', str(check)], capture_output=True, text=True)

        self.assertEqual(verify().returncode, 0)
        for folder in ('src/hermes_compute/agents', 'tests/unit'):
            file = self.root / folder / 'private_local_name.py'
            file.parent.mkdir(parents=True)
            file.write_text('private_contents')
            result = verify()
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn('ignored Python', result.stderr)
            self.assertNotIn('private_', result.stdout + result.stderr)
            file.unlink()

    def test_bad_path_fragment_and_unpublished_file(self):
        (self.root / "local.md").write_text("# Unpublished\n")
        for path in ("../outside", "local.md", "./missing.md", "#missing"):
            with self.subTest(path=path):
                self.doc.write_text(f"[link]({path})\n")
                self.assertTrue(self.check(self.root, {"README.md"})[0])

    def test_private_examples_do_not_appear_in_diagnostics(self):
        for bad in ("ghp_" + "x" * 36, "/home" + "/sample-owner/app", "name" + "@mail.invalid",
                    "DESKTOP-" + "Q123ABC", "C:" + r"\Users\someone\notes",
                    "password=" + repr("sample-private-phrase"), "-----BEGIN " + "PRIVATE KEY-----"):
            with self.subTest(kind=bad[:2]):
                self.doc.write_text(bad)
                issues, _ = self.check(self.root, {"README.md"})
                self.assertTrue(issues)
                self.assertNotIn(bad, str(issues))

    def test_reject_binary_symlink_and_registration(self):
        self.doc.write_bytes(b"not text\x00")
        self.assertTrue(self.check(self.root, {"README.md"})[0])
        other = self.root / "device.hc-connect"
        other.write_text("{}")
        self.assertTrue(self.check(self.root, {other.name})[0])
        link = self.root / "link.md"
        link.symlink_to(other)
        self.assertTrue(self.check(self.root, {link.name})[0])
