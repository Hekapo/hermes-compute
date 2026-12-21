import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.controller import compute


class Admission(unittest.TestCase):
    def test_ambiguous_ssh_failure_does_not_change_route(self):
        dev = {"routes": [{"name": "wired"}, {"name": "wireless"}]}
        with patch.object(
            compute, "command", return_value=[sys.executable, "-ISB", "-c", "raise SystemExit(255)"]
        ) as cmd:
            with self.assertRaises(EOFError), compute.connect(dev, None):
                self.fail("unexpected connection")
            cmd.assert_called_once_with(dev, "wired")

    def test_refusal_precedes_project_access(self):
        writer = io.BytesIO()
        for os_name in ["windows", "linux"]:
            with (
                self.subTest(os=os_name),
                patch("hermes_compute.projects.snapshot.collect", side_effect=AssertionError("project read before admission")),
            ):
                args = SimpleNamespace(operation="pycheck", project=Path("unused"), include=["a.py"])
                with self.assertRaisesRegex(ValueError, "isolation"):
                    compute.submit(
                        args,
                        {"os": os_name},
                        io.BytesIO(),
                        writer,
                        dict(operations=[], blocked=["isolation"]),
                    )
                self.assertEqual(writer.getvalue(), b"")

    def test_windows_only_accepts_a_pinned_nonexecuting_operation(self):
        from hermes_compute.worker import tasks

        self.assertTrue(hasattr(tasks, "windows_allowed"), "no native snapshot gate")
        h = "c" * 64
        for op in ("java", "pycheck"):
            self.assertTrue(tasks.windows_allowed(op, h, h))
            for pin in ("", None, "bad", "a" * 64):
                self.assertFalse(tasks.windows_allowed(op, pin, h))
        for op in ("py-test", "command", "gradle"):
            self.assertFalse(tasks.windows_allowed(op, h, h))

    def test_unapproved_snapshot_does_not_send_a_manifest(self):
        writer = io.BytesIO()
        args = SimpleNamespace(operation="pycheck", project=Path("unused"), include=["a.py"])
        with patch("hermes_compute.projects.snapshot.collect", return_value=({"a.py": "a" * 64}, {})):
            with self.assertRaisesRegex(ValueError, "snapshot"):
                compute.submit(
                    args,
                    {"os": "windows"},
                    io.BytesIO(),
                    writer,
                    dict(operations=["pycheck"], blocked=[], windows_snapshot="b" * 64),
                )
        self.assertEqual(writer.getvalue(), b"")

    def test_diagnostic_prototype_not_distributed(self):
        import zipfile

        with tempfile.TemporaryDirectory() as parent:
            path = Path(parent) / "worker.pyz"
            compute.bundle(path)
            with zipfile.ZipFile(path) as archive:
                self.assertNotIn("winbox.py", archive.namelist())
                self.assertIn("linuxbox.py", archive.namelist())
                self.assertIn("native_windows.py", archive.namelist())


if __name__ == "__main__":
    unittest.main()
