"""Portable unit tests; Windows-only tests are a separate live acceptance gate."""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock, patch

from hermes_compute.platform import native_windows as winbox


class TreeTests(unittest.TestCase):
    def supervise(self, states, stops=(), timeout=8):
        now = [0.0]
        active, terminate = Mock(side_effect=states), Mock()
        stop = Mock(side_effect=stops or (False,) * 20)
        with (
            patch.object(winbox.time, "monotonic", lambda: now[0]),
            patch.object(winbox.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay)),
        ):
            rc = winbox._supervise(lambda: 19, active, terminate, stop, timeout)
        return rc, active.call_count, terminate, stop.call_count

    def test_root_exit_is_not_tree_exit(self):
        rc, checks, terminate, stops = self.supervise([1, 1, 0])
        self.assertEqual((rc, checks, stops), (19, 3, 2))
        terminate.assert_not_called()

    def test_stop_and_timeout_confirm_empty_tree(self):
        for stops, timeout, expected, checks in [([True], 8, 130, 3), ([], 0.2, 124, 4)]:
            with self.subTest(expected=expected):
                states = [1] * (checks - 1) + [0]
                rc, observed, terminate, _ = self.supervise(states, stops, timeout)
                self.assertEqual((rc, observed), (expected, checks))
                terminate.assert_called_once_with(expected)

    def test_callback_failure_stops_tree_and_propagates(self):
        terminate, active = Mock(), Mock(side_effect=[1, 0])
        stop = Mock(side_effect=ValueError("callback failure"))
        with self.assertRaisesRegex(ValueError, "callback failure"):
            winbox._supervise(Mock(side_effect=[None, 125]), active, terminate, stop, 10)
        terminate.assert_called_once_with(125)
        self.assertEqual(active.call_count, 2)

    def test_unconfirmed_shutdown_never_returns_cancel_code(self):
        terminate = Mock()
        with patch.object(winbox.time, "monotonic", side_effect=[0, 0, 10]):
            with self.assertRaisesRegex(winbox.IsolationUnavailable, "cannot confirm job shutdown"):
                winbox._supervise(lambda: None, lambda: 1, terminate, lambda: True, 8)
        terminate.assert_called_once_with(130)

    def test_unknown_boundary_never_dispatches_payload(self):
        self.assertTrue(hasattr(winbox.WinBox, "run"), "payload admission is absent")
        box = winbox.WinBox(Path.cwd())
        box._probe_local = Mock()
        box._launch = Mock()
        with self.assertRaises(winbox.IsolationUnavailable):
            box.run(["fixed.exe"], {}, Path("build.log"), lambda: False, 8)
        box._probe_local.assert_not_called()
        box._launch.assert_not_called()


class AdmissionTests(unittest.TestCase):
    def test_path_aliases_rejected(self):
        for value in (
            r"\log",
            r"\\server\share\log",
            r"C:\attempt\..\log",
            r"C:\attempt\log.txt:stream",
            r"C:\attempt\NUL.txt",
            r"C:\attempt\log.txt.",
        ):
            with self.subTest(path=value), self.assertRaises(winbox.IsolationUnavailable):
                winbox._local_path(PureWindowsPath(value))
        winbox._local_path(PureWindowsPath(r"C:\new attempt\log.txt"))

    @unittest.skipIf(os.name == "nt", "unsupported-platform check")
    def test_non_windows_fails_closed(self):
        self.assertIsNotNone(importlib.util.find_spec("hermes_compute.platform.native_windows"), "WinBox backend is absent")
        from hermes_compute.platform.native_windows import WinBox

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with self.assertRaises(NotImplementedError):
                with WinBox(folder):
                    self.fail("unexpected fallback")
            self.assertEqual(list(folder.iterdir()), [])


@unittest.skipUnless(
    os.name == "nt" and os.environ.get("WINBOX_TEST_ROOT"),
    "live Windows only; set WINBOX_TEST_ROOT explicitly",
)
class LiveTests(unittest.TestCase):
    def setUp(self):
        root = Path(os.environ["WINBOX_TEST_ROOT"])
        self.assertTrue(root.is_absolute())
        self.fixture = self.enterContext(tempfile.TemporaryDirectory(dir=root))
        self.folder = Path(self.fixture) / "new attempt"
        self.folder.mkdir()
        (self.folder / "existing").mkdir()
        (self.folder / "existing" / "old.txt").write_text("staged", encoding="ascii")
        self.box = self.enterContext(winbox.WinBox(self.folder))
        self.env = {
            "SystemRoot": os.environ["SystemRoot"],
            "TEMP": str(self.folder),
            "TMP": str(self.folder),
        }

    def fixed(self, script, log, stop=lambda: False, timeout=15):
        # Fixed test workload, never a project-supplied command.
        return self.box.run([sys.executable, "-IBS", "-c", script], self.env, log, stop, timeout)

    def test_local_witness_append_and_eof(self):
        self.box.probe()
        log = self.folder / "existing" / "run.log"
        log.write_text("previous\n", encoding="ascii")
        script = """from pathlib import Path
import sys
assert sys.stdin.buffer.read() == b''
p = Path('existing/old.txt')
assert p.read_text() == 'staged'
p.write_text('updated')
print('stdout', flush=True)
print('stderr', file=sys.stderr, flush=True)
raise SystemExit(17)
"""
        self.assertEqual(self.fixed(script, log), 17)
        self.assertEqual(log.read_text(encoding="ascii").splitlines(), ["previous", "stdout", "stderr"])
        self.assertEqual((self.folder / "existing" / "old.txt").read_text(encoding="ascii"), "updated")

    def test_cancel_and_timeout_stop_descendant_after_root_exit(self):
        self.box.probe()
        if sys.platform != "win32":
            self.skipTest("Windows only")
        import ctypes as c

        dll = c.WinDLL("kernel32", use_last_error=True)
        dll.OpenProcess.restype, dll.OpenProcess.argtypes = winbox.P, [winbox.D, winbox.B, winbox.D]
        script = """from pathlib import Path
import subprocess, sys, time
child = subprocess.Popen([sys.executable, '-IBS', '-c',
    \"import time; from pathlib import Path; Path('child-ready').write_text('ready'); time.sleep(120)\"])
pid = Path('child-pid.tmp')
pid.write_text(str(child.pid))
pid.rename('child-pid')
"""
        for cancel, code in ((True, 130), (False, 124)):
            with self.subTest(cancel=cancel):
                ready, pid, handle = self.folder / "child-ready", self.folder / "child-pid", None

                def stop():
                    nonlocal handle
                    if (
                        handle is None
                        and ready.exists()
                        and pid.exists()
                        and (text := pid.read_text()).isdigit()
                    ):
                        handle = dll.OpenProcess(0x100000, False, int(text))
                        if not handle:
                            raise c.WinError(c.get_last_error())
                    return cancel and handle is not None

                try:
                    self.assertEqual(self.fixed(script, Path(f"code-{code}.log"), stop, 12), code)
                    self.assertIsNotNone(handle, "descendant readiness not observed")
                    self.assertEqual(self.box._api.WaitForSingleObject(handle, 0), 0)
                finally:
                    if handle:
                        self.box._api.CloseHandle(handle)
                    ready.unlink(missing_ok=True)
                    pid.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
