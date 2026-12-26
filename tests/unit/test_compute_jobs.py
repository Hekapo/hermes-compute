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
        value = self.j.result(self.root, self.origin, key)
        self.assertEqual(value.get('reason'), 'outcome_unconfirmed')
        self.assertIs(value.get('replay_blocked'), True)
        self.assertNotIn('answer', value)

    def test_limit_is_a_terminal_failure_not_an_unknown_outcome(self):
        key = self.j.submit(self.root, self.origin, 'large')['job']
        self.ask.side_effect = model_task.OutputLimit('model_output_limit')
        self.j.run(self.root, key)
        result = self.j.result(self.root, self.origin, key)
        self.assertEqual((result['status'], result.get('reason')), ('failed', 'model_output_limit'))
        self.assertNotIn('answer', result)
        self.assertFalse(self.j.submit(self.root, self.origin, 'large')['launch'])
        self.ask.assert_called_once()

    def test_rebinding_does_not_repeat_an_unresolved_request_or_disclose_old_output(self):
        key = self.j.submit(self.root, self.origin, 'lost')['job']
        self.ask.side_effect = EOFError
        self.j.run(self.root, key)
        with patch.object(self.j, 'grant', return_value=['test', '9'*32, 'demo']):
            same = self.j.submit(self.root, self.origin, 'lost')
            self.assertFalse(same['launch'])
            self.assertEqual((same['job'], same['status']), (key, 'unknown'))
            self.assertIs(same.get('replay_blocked'), True)
            self.assertEqual(self.j.result(self.root, self.origin, key), dict(job=key, status='unknown',
                             reason='outcome_unconfirmed', replay_blocked=True))
            with self.assertRaises(ValueError):
                self.j.result(self.root, 'b'*64, key)
            self.assertTrue(self.j.submit(self.root, 'b'*64, 'lost')['launch'])
            self.assertTrue(self.j.submit(self.root, self.origin, 'new')['launch'])
        self.ask.assert_called_once()

    def test_unconfirmed_match_precedes_local_advice_but_does_not_block_a_new_snapshot(self):
        record = dict(project='sample', origin=self.origin, task='check', snapshot='a'*64,
                      grant=['test', '1'*32, 'demo'])
        with patch.object(self.j, 'permission'):
            old = self.j._queue(self.root, record)['job']
            self.j.transition(self.root, old, 'queued', status='unknown')
            changed = dict(record, grant=['test', '2'*32, 'demo'])
            self.assertEqual(self.j._queue(self.root, changed, 1)['status'], 'unknown')
            self.assertTrue(self.j._queue(self.root, dict(changed, snapshot='b'*64))['launch'])

    def test_revoke_before_start(self):
        key = self.j.submit(self.root, self.origin, 'revoked')['job']
        (self.root / 'model-share.json').unlink()
        self.j.run(self.root, key)
        self.ask.assert_not_called()
