"""Exercise the Windows QA target contract without SSH or remote writes."""
import base64
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from installers.windows import pc_transfer as transfer


class TargetTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.inputs = Path(tmp) / ('HCSetup-' + 'e' * 32)
        self.inputs.mkdir()
        (self.inputs / 'inputs.sha256').write_bytes(b'')
        self.args = ['pc_transfer.py', 'readback', str(self.inputs)]
        self.run = self.enterContext(patch.object(transfer.sp, 'run'))

    def test_denies_missing_and_invalid_targets_before_ssh(self):
        for extra in ([], ['--alias', '-v', '--host', 'worker', '--user', 'tester'],
                      ['--alias', 'test-pc', '--host', 'work;er', '--user', 'tester'],
                      ['--alias', 'test-pc', '--host', 'worker', '--user', "user'"],
                      ['--alias', 'test-pc', '--host', 'worker', '--user', '..']):
            with self.subTest(extra=extra), patch.object(sys, 'argv', self.args + extra), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                transfer.main()
        self.run.assert_not_called()

    def test_explicit_target_matches_ssh_and_remote_checks(self):
        for user, host, alias in [('tester', 'BUILDER-01', 'build-new'), ('test.user', 'WS-05', 'nightly')]:
            with patch.object(sys, 'argv', self.args + ['--alias', alias, '--host', host, '--user', user]):
                transfer.main()
            cmd = self.run.call_args.args[0]
            self.assertEqual(cmd[-2], alias)
            self.assertIn('-oStrictHostKeyChecking=yes', cmd)
            script = base64.b64decode(cmd[-1].split()[-1]).decode('utf-16le')
            self.assertIn("$env:COMPUTERNAME -ne '" + host + "'", script)
            self.assertIn("$o.User -ne '" + user + "'", script)
            self.assertIn('C:\\Users\\' + user + '\\AppData\\Local', script)
            self.assertIn('Process identity mismatch', script)
