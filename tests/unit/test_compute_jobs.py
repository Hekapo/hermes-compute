import tempfile
import unittest
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch
from hermes_compute.controller import compute
from hermes_compute.controller import model_task
from hermes_compute.controller import dispatch


class Jobs(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.controller.compute_jobs'), 'no task spool')
        from hermes_compute.controller import compute_jobs
        self.j = compute_jobs
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()).__str__()).resolve()
        self.origin = 'a' * 64
        self.dev = dict(id='test', user='qa', host='other', os='linux', owner='f' * 32,
                        root='/tmp/qa-worker', python='/usr/bin/python3', routes=[dict(name='lan', alias='test')])
        compute.save(self.root / 'devices.json', dict(devices=[self.dev]))
        dev = dispatch.devices(dispatch.load(self.root / 'devices.json'))['test']
        compute.save(self.root / 'model-share.json', dict(device='test', revision=model_task.binding(dev),
                    model='demo', origins=[self.origin, 'b'*64]))
        self.ask = self.enterContext(patch('hermes_compute.controller.model_task.delegate', return_value=dict(answer='actual',
                    sha256=compute.digest(b'actual'), device='test', status='done', model='demo')))

    def test_submit_returns_before_execution_and_binds_origin(self):
        r = self.j.submit(self.root, self.origin, 'test request')
        self.assertEqual(r['status'], 'queued')
        self.ask.assert_not_called()
        key = r['job']
        self.assertFalse(self.j.submit(self.root, self.origin, 'test request')['launch'])
        self.j.run(self.root, key)
        self.assertEqual(self.j.result(self.root, self.origin, key)['answer'], 'actual')
        with self.assertRaises(ValueError):
            self.j.result(self.root, 'b'*64, key)
        self.j.run(self.root, key)
        self.ask.assert_called_once()
        (self.root / 'model-share.json').unlink()
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.j.result(self.root, self.origin, key)

    def test_lost_reply_is_not_replayed(self):
        self.ask.side_effect = EOFError
        key = self.j.submit(self.root, self.origin, 'no repeat')['job']
        self.j.run(self.root, key)
        self.assertEqual(self.j.result(self.root, self.origin, key)['status'], 'unknown')
        self.assertFalse(self.j.submit(self.root, self.origin, 'no repeat')['launch'])
        self.j.run(self.root, key)
        self.ask.assert_called_once()

    def test_revoke_before_start(self):
        key = self.j.submit(self.root, self.origin, 'revoked')['job']
        (self.root / 'model-share.json').unlink()
        self.j.run(self.root, key)
        self.ask.assert_not_called()
