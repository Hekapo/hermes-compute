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

    def test_lost_text_notification_reads_only_the_bound_completed_answer(self):
        key = self.j.submit(self.root, self.origin, 'text')['job']
        self.ask.side_effect = EOFError
        self.j.run(self.root, key)
        row = self.j.read(self.root, key)[2]
        device, revision, model = row['grant']
        sig = compute.digest(json.dumps([self.origin, revision, model, 'text']).encode())
        directory = self.root / 'model-jobs'
        directory.mkdir(mode=0o700, exist_ok=True)
        receipt = directory / (sig + '.json')
        compute.save(receipt, dict(id=sig, device=device, model=model, status='done', answer='saved',
                                   sha256=compute.digest(b'saved')))
        out = self.j.result(self.root, self.origin, key)
        self.assertEqual((out['status'], out.get('answer')), ('recovered', 'saved'))
        self.assertFalse(self.j.submit(self.root, self.origin, 'text')['launch'])
        receipt.write_bytes(receipt.read_bytes().replace(b'saved', b'other'))
        self.assertEqual(self.j.result(self.root, self.origin, key)['status'], 'unknown')
        self.ask.assert_called_once()

    def test_recover_project_after_wire_loss_without_another_generation(self):
        import socket
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import contextmanager, ExitStack
        from hermes_compute.projects import project_wire as wire, project_dispatch as pd
        from hermes_compute.common.wire import packet
        from hermes_compute.agents import project_agent
        code, store = self.root / 'code', self.root / 'worker'
        code.mkdir(); store.mkdir()
        for part in ('Results', 'Projects', 'Workspaces', 'Cache', 'System'):
            (store / part).mkdir()
        (code / 'demo.py').write_bytes(b'ok = True')
        rule = dict(root=str(code), identity=[code.stat().st_dev, code.stat().st_ino], include=['demo.py'],
                    model='demo', devices={'test': self.j.grant(self.root, self.origin)[1]})
        compute.save(self.root / 'collaboration.json', {'demo': rule})
        settings = dict(reserve=0, projects={'demo': ['demo.py']})
        jobs, operations = [], []
        def generate(*args, **kwargs):
            jobs.append(args[4])
            return dict(answer='inspected', calls=1, events=[['read', 'demo.py']], model='demo', attempt=args[4])

        @contextmanager
        def connect(*args):
            with ExitStack() as stack:
                left, right = socket.socketpair()
                for sock in (left, right):
                    stack.callback(sock.close); sock.settimeout(4)
                pool = stack.enter_context(ThreadPoolExecutor(1))
                def peer():
                    with right.makefile('rwb') as stream:
                        request = packet(stream); operations.append(request['op'])
                        def send_result(writer, **fields):
                            if request['op'] == 'project-agent' and fields['kind'] == 'project-result':
                                raise EOFError('lost before delivery')
                            send(writer, **fields)
                        from hermes_compute.common.wire import send
                        try:
                            with patch.object(wire, 'send', send_result):
                                wire.serve(stream, stream, request, settings, dict(model='demo'), lambda: None)
                        finally:
                            right.shutdown(socket.SHUT_WR)
                future = pool.submit(peer)
                with left.makefile('rwb') as stream:
                    try:
                        yield stream, stream, {}
                    finally:
                        left.shutdown(socket.SHUT_WR)
                        future.result(timeout=6)
        with ExitStack() as stack:
            stub = lambda obj, method, **kw: stack.enter_context(patch.object(obj, method, **kw))
            stub(wire, 'settings_root', return_value=store)
            stub(project_agent, 'run', side_effect=generate)
            stub(compute, 'connect', side_effect=connect)
            stub(compute, 'probe_workers', return_value=({'test': dict(connection=dict(route='lan'))}, {}))
            stub(compute, 'available_route', return_value='lan')
            stub(pd, 'select', return_value='test')
            job = self.j.submit(self.root, self.origin, 'inspect', project='demo')['job']
            self.j.run(self.root, job)
            self.assertEqual(len(jobs), 1)
            self.assertEqual(len(list((store / 'Results').iterdir())), 1)
            with self.assertRaises(ValueError):
                self.j.result(self.root, 'b'*64, job)
            self.assertEqual(operations, ['project-agent'])
            path, = (store / 'Results').iterdir()
            before = path.read_bytes()
            path.write_bytes(before.replace(b'inspected', b'tampered!'))
            self.assertEqual(self.j.result(self.root, self.origin, job)['status'], 'unknown')
            self.assertTrue(path.exists())
            path.write_bytes(before)
            with patch.dict(settings, reserve=1):
                self.assertEqual(self.j.result(self.root, self.origin, job)['status'], 'unknown')
            self.assertEqual(path.read_bytes(), before)
            result = self.j.result(self.root, self.origin, job)
            self.assertEqual(result['status'], 'recovered')
            self.assertEqual(result['answer'], 'inspected')
            self.assertTrue(result['clean'])
            self.assertNotIn('digest', result)
            self.assertEqual(self.j.result(self.root, self.origin, job), result)
            self.assertFalse(list((store / 'Results').iterdir()))
            self.assertEqual(operations, ['project-agent'] + ['project-recover'] * 3)
            with self.assertRaises(ValueError):
                self.j.merge(self.root, self.origin, job, 'a'*64)
            checkpoint = self.j.folder(self.root) / (job + '.receipt')
            checkpoint.write_bytes(checkpoint.read_bytes().replace(b'inspected', b'tampered!'))
            self.assertEqual(self.j.result(self.root, self.origin, job)['status'], 'unknown')
            self.assertEqual(len(jobs), 1)
            self.assertFalse(self.j.submit(self.root, self.origin, 'inspect', project='demo')['launch'])

    def test_quota_moves_only_terminal_history_and_archived_keys_stay_idempotent(self):
        first = self.j.submit(self.root, self.origin, 'first')['job']
        self.j.run(self.root, first)
        folder = self.j.folder(self.root)
        compute.save(folder / (first + '.receipt'), dict(test=True))
        unknown = self.j.submit(self.root, self.origin, 'unresolved')['job']
        self.j.transition(self.root, unknown, 'queued', status='unknown')
        question = self.j.submit(self.root, self.origin, 'ask')['job']
        self.j.transition(self.root, question, 'queued', status='needs_decision')
        queued = self.j.submit(self.root, self.origin, 'waiting')['job']
        grant = self.j.grant(self.root, self.origin)
        for i in range(1020):
            name = format(i, '064x')
            item = dict(job=name, status='failed', reason='model_output_limit', finished=i+10**20,
                        origin=self.origin, project='', grant=grant)
            path = folder / (name + '.json')
            path.write_text(json.dumps(item)); path.chmod(0o600)
        self.assertEqual(len(list(folder.glob('*.json'))), 1024)
        try:
            new = self.j.submit(self.root, self.origin, 'new')
        except ValueError as exc:
            self.fail(str(exc))
        self.assertTrue(new['launch'])
        self.assertLess(len(list(folder.glob('*.json'))), 1024)
        self.assertFalse((folder / (first + '.json')).exists())
        self.assertTrue((folder / 'archive' / (first + '.receipt')).is_file())
        self.assertEqual(len(list((folder / 'archive').glob('*.json'))), 256)
        self.assertEqual(len(list(folder.glob('*.json'))), 769)
        for keep in (unknown, question, queued, new['job']):
            self.assertTrue((folder / (keep + '.json')).is_file())
        self.assertEqual(self.j.result(self.root, self.origin, first)['answer'], 'actual')
        self.assertFalse(self.j.submit(self.root, self.origin, 'first')['launch'])
        self.assertFalse(self.j.submit(self.root, self.origin, 'unresolved')['launch'])
        with self.assertRaises(ValueError):
            self.j.result(self.root, 'b'*64, first)
        self.j.run(self.root, first)
        self.ask.assert_called_once()

    def test_revoke_before_start(self):
        key = self.j.submit(self.root, self.origin, 'revoked')['job']
        (self.root / 'model-share.json').unlink()
        self.j.run(self.root, key)
        self.ask.assert_not_called()
