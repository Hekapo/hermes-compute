import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "src"))


@unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "needs Linux bwrap")
class Isolation(unittest.TestCase):
    def setUp(self):
        self.assertTrue((BASE / "src/hermes_compute/platform/linuxbox.py").is_file(), "Linux isolation not implemented")
        from hermes_compute.platform.linuxbox import LinuxBox

        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        self.log = self.work / "job.log"
        self.box = self.enterContext(LinuxBox(self.work))
        self.box.probe()

    def run_py(self, code, stop=lambda: False, timeout=5):
        return self.box.run(
            ["/usr/bin/python3", "-ISB", "-c", code],
            {"HOME": "/work", "PATH": "/usr/bin"},
            self.log,
            stop,
            timeout,
        )

    def test_only_workspace(self):
        outside = self.parent / "control"
        outside.write_bytes(b"protected")
        code = """from pathlib import Path
import os, socket
assert 'HERMES_HOME' not in os.environ
assert {name for _,name in socket.if_nameindex()}=={'lo'}
assert not Path(%r).exists()
for dest in ('/usr/forbidden','/bad','/tmp/bad'):
    try: Path(dest).write_bytes(b'wrong')
    except OSError: pass
    else: raise AssertionError(dest)
Path('in').write_bytes(b'ok')
print('hello')
""" % str(outside)
        self.assertEqual(self.run_py(code), 0, self.log.read_text())
        self.assertEqual(outside.read_bytes(), b"protected")
        self.assertEqual((self.work / "in").read_bytes(), b"ok")
        self.assertIn("hello", self.log.read_text())

    def test_grandchild_cancelled(self):
        code = """import subprocess,sys,time
from pathlib import Path
subprocess.Popen([sys.executable,'-ISB','-c',"import time;from pathlib import Path;Path('live').touch();time.sleep(.7);Path('leak').touch()"])
time.sleep(10)"""
        self.assertEqual(self.run_py(code, lambda: (self.work / "live").exists()), 130)
        self.assertTrue((self.work / "live").exists())
        time.sleep(0.8)
        self.assertFalse((self.work / "leak").exists())

    def test_timeout_and_error(self):
        self.assertEqual(self.run_py("import time;time.sleep(5)", timeout=0.25), 124)
        self.assertEqual(self.run_py("raise SystemExit(17)"), 17)


if __name__ == "__main__":
    unittest.main()
