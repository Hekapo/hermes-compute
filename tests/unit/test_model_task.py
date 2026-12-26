import io
import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.controller import dispatch as d
from hermes_compute.worker import worker_main as worker
from hermes_compute.common.wire import digest


class ModelTask(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(worker, 'model_request'), 'no isolated local model operation')
        from hermes_compute.controller import model_task
        self.m = model_task
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.model = dict(model='local-test', port=8000)
        self.origin = 'a' * 64
        self.dev = dict(id='test', user='qa', host='other', os='linux', owner='f' * 32,
                        root='/tmp/qa-worker', python='/usr/bin/python3', routes=[dict(name='lan', alias='test')])
        d.compute.save(self.root / 'devices.json', dict(devices=[self.dev]))
        self.dev = d.devices(d.load(self.root / 'devices.json'))['test']
        self.grant = dict(device='test', revision=d.fleet.revision(self.dev), model='local-test', origins=[self.origin])
        self.policy = self.root / 'model-share.json'
        d.compute.save(self.policy, self.grant)
        self.calls = 0
        self.sample: dict = dict(connection=dict(route='lan', blocked=[]), attempts=[], reasons=[], resources={},
                           local_model=dict(name='local-test', available=True))
        for target, result in [('hermes_compute.controller.compute.probe_workers', ({'test': self.sample}, {})),
                               ('hermes_compute.platform.meters.reasons', []), ('hermes_compute.common.profiles.reasons', [])]:
            mock = patch(target, return_value=result)
            mock.start()
            self.addCleanup(mock.stop)

    def test_safe_profile_changes_keep_grant_without_relaxing_runtime_checks(self):
        dev: dict = dict(self.dev, profile=dict(cpu_max=51, protect_game=True, protect_model=True))
        self.assertEqual(self.m.binding(dev), self.m.binding(self.dev))
        self.assertEqual(self.m.permitted(self.root, {'test': dev}, self.origin)[0], dev)
        paused = dict(dev, profile=dict(dev['profile'], holds=['compute']))
        with self.assertRaisesRegex(self.m.AdmissionDenied, 'model_device_disabled'):
            self.m.permitted(self.root, {'test': paused}, self.origin)
        for change in (dict(host='different'), dict(owner='b'*32), dict(user='other'),
                       dict(routes=[dict(name='lan', alias='elsewhere')]),
                       dict(profile=dict(route_links={'lan': 'eth0'}))):
            with self.assertRaisesRegex(self.m.AdmissionDenied, 'model_grant_changed'):
                self.m.permitted(self.root, {'test': dict(dev, **change)}, self.origin)
        profile: dict = dict(mode='compute-agent', peer=dict(address='100.100.100.100', port=5000,
                       recipes={'review':'f'*64}), protect_game=False, protect_model=False)
        dual = dict(self.dev, profile=profile)
        self.assertEqual(self.m.binding(dual), d.fleet.revision(dual))
        self.assertEqual(self.m.binding(dual), self.m.binding(dict(dual, profile=dict(profile, holds=['agent'], gpu_max=60))))
        self.assertNotEqual(self.m.binding(dual), self.m.binding(dict(dual, profile=dict(profile, peer=dict(profile['peer'], port=5001)))))

    def test_completed_frame_survives_transport_close_error_without_replay(self):
        answer = 'verified answer'
        frame = dict(kind='model-answer', answer=answer, sha256=digest(answer.encode()),
                     request=digest(b'hello'), model='local-test')
        sent = io.BytesIO()
        @contextmanager
        def connect(*args):
            ready = dict(kind='model-ready', model='local-test')
            yield sent, io.BytesIO((json.dumps(ready)+'\n'+json.dumps(frame)+'\n').encode()), {}
            raise BrokenPipeError('lost after the answer')
        with patch.object(d.compute, 'connect', connect):
            for _ in range(2):
                try:
                    result = self.m.delegate(self.root, self.origin, 'hello')
                except BrokenPipeError:
                    self.fail('verified frame lost during teardown')
                self.assertEqual(result['answer'], answer)
            self.assertEqual(sent.getvalue().count(b'"task"'), 1)

    def test_limit_no_tools_no_redirect(self):
        m = self.m
        for cfg in [dict(self.model, port=True), dict(self.model, host='other'), dict(self.model, model='../x')]:
            with self.assertRaises(ValueError):
                m.validate(cfg)
        for text in ['', ' ', '\x00', 'ы' * 9000]:
            with self.assertRaises(ValueError):
                m.check_task(text)
        with patch.object(m, 'http_json', return_value={'choices': [dict(finish_reason='stop', message={'content': 'answer'})]}) as request:
            self.assertEqual(m.complete(self.model, 'a problem'), 'answer')
            self.assertNotIn('tools', request.call_args.args[2])
            for choice in [dict(finish_reason='length', message={'content': 'cut'}),
                           dict(finish_reason='stop', message={'content': 'x', 'tool_calls': [{}]}),
                           dict(finish_reason='stop', message={'content': 'x' * 70000})]:
                request.return_value = {'choices': [choice]}
                with self.assertRaises(ValueError):
                    m.complete(self.model, 'a problem')

    def test_text_output_budget_and_truncation_are_explicit(self):
        choice = dict(finish_reason='stop', message={'content': 'ok'})
        with patch.object(self.m, 'http_json', return_value={'choices': [choice]}) as request:
            self.assertEqual(self.m.complete(self.model, 'hello'), 'ok')
            self.assertEqual(request.call_args.args[2]['max_tokens'], 8192)
            self.m.complete(dict(self.model, max_tokens=4096), 'hello')
            self.assertEqual(request.call_args.args[2]['max_tokens'], 4096)
            for value in (True, 0, -1, 16385, '8192'):
                with self.assertRaises(ValueError):
                    self.m.validate(dict(self.model, max_tokens=value))
            choice.update(finish_reason='length', message={'content': 'partial'})
            with self.assertRaisesRegex(ValueError, 'model_output_limit'):
                self.m.complete(self.model, 'hello')

    def test_worker_limit_frame_is_bound_to_request_and_never_accepted_as_an_answer(self):
        from contextlib import nullcontext
        data = io.BytesIO()
        policy = dict(local_model=self.model)
        with patch.object(worker, 'exclusive', return_value=nullcontext()), \
                patch.object(worker, 'regular', return_value=json.dumps(policy).encode()), \
                patch.object(worker, 'resource_sample', return_value=({}, [])), \
                patch.object(worker, 'OUT', data), patch.object(worker, 'IN', io.BytesIO(b'{"task":"hello"}\n')), \
                patch.object(self.m, 'available', return_value=True), \
                patch.object(self.m, 'http_json', return_value={'choices': [dict(finish_reason='length', message={'content':'partial'})]}):
            from unittest.mock import Mock
            worker.model_request(Mock(attempts=lambda: []), policy, dict(op='model-task', owner='a'*32, model='local-test'))
        frames = data.getvalue().splitlines()
        self.assertEqual(json.loads(frames[1]), dict(kind='model-error', model='local-test',
                         request=digest(b'hello'), reason='model_output_limit'))
        self.assertNotIn(b'partial', data.getvalue())
        sent = io.BytesIO()

        @contextmanager
        def connect(*args):
            yield sent, io.BytesIO(data.getvalue()), {}

        with patch.object(d.compute, 'connect', connect):
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, 'model_output_limit'):
                    self.m.delegate(self.root, self.origin, 'hello')
            self.assertEqual(sent.getvalue().count(b'"task"'), 1)
            with self.assertRaisesRegex(ValueError, 'wrong model receipt'):
                self.m.ask(self.dev, 'lan', 'local-test', 'different', lambda: None)
        record, = (self.root / 'model-jobs').glob('*.json')
        self.assertEqual(d.load(record)['status'], 'failed')
        self.assertNotIn('answer', d.load(record))

    def execute(self, task='hello', **kwargs):
        def ask(dev, route, model, text, before_send):
            before_send()
            self.calls += 1
            if kwargs.get('fail'):
                raise EOFError
            if kwargs.get('revoke'):
                self.policy.unlink()
            return 'answer'
        with patch.object(self.m, 'ask', side_effect=ask):
            return self.m.delegate(self.root, self.origin, task)

    def test_same_chat_dedup_and_revoke(self):
        a = self.execute()
        self.assertEqual(a['answer'], 'answer')
        self.assertEqual(a['sha256'], digest(b'answer'))
        self.assertEqual(a, self.execute())
        self.assertEqual(self.calls, 1)
        with self.assertRaises(ValueError):
            self.m.delegate(self.root, 'b' * 64, 'hello')
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.execute('new', revoke=True)
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.execute()

    def test_owner_model_access_is_per_origin_and_rechecked_after_send(self):
        from hermes_compute.controller import owner_access

        profile_policy = self.root / 'profile-access.json'
        d.compute.save(profile_policy, dict(profile='default', source='desktop', recipes=[], model=True))
        first = owner_access.identify(self.root, 'default', 'new-chat', 'desktop')
        second = owner_access.identify(self.root, 'default', 'another-chat', 'desktop')
        foreign = owner_access.identify(self.root, 'other', 'new-chat', 'desktop')
        legacy = self.origin
        self.assertTrue(owner_access.allowed(self.root, first, 'model'))
        self.assertFalse(owner_access.allowed(self.root, foreign, 'model'))
        self.assertFalse(owner_access.allowed(self.root, legacy, 'model'))
        try:
            self.m.permitted(self.root, {'test': self.dev}, first)
        except ValueError as exc:
            self.fail(f'confirmed Desktop owner cannot use the existing model grant: {exc}')

        self.origin = first
        first_result = self.execute()
        self.assertEqual(self.execute(), first_result)
        self.origin = second
        self.assertNotEqual(self.execute()['id'], first_result['id'])
        self.assertEqual(self.calls, 2)

        def finish_after_revocation(dev, route, model, text, before_send):
            before_send()
            d.fleet._publish(profile_policy, d.fleet._read(profile_policy, private=True),
                             dict(profile='default', source='desktop', recipes=[], model=False))
            return 'must not be published'

        with patch.object(self.m, 'ask', side_effect=finish_after_revocation):
            with self.assertRaises(ValueError):
                self.m.delegate(self.root, second, 'already sent')
        self.assertFalse(owner_access.allowed(self.root, first, 'model'))
        for origin in (first, second, foreign):
            with self.assertRaises(ValueError):
                self.m.delegate(self.root, origin, 'hello')
        self.origin = legacy
        self.assertEqual(self.execute()['status'], 'done')

    def test_inventory_uses_reported_identity_never_grants_new_models(self):
        m = self.m
        self.assertTrue(hasattr(m, 'discover'), 'missing live inventory')
        listing = {'data': [{'id': 'new-name'}, {'id': 'other'}, {'id': 'other'}, {'id': '../unsafe'}]}
        with patch.object(m, 'http_json', return_value=listing):
            state = m.discover(self.model)
            self.assertEqual(state['names'], ['new-name', 'other'])
            self.assertFalse(state['approved'])
            self.assertFalse(m.available(self.model))
        with patch.object(m, 'http_json', side_effect=TimeoutError):
            self.assertEqual(m.discover(self.model)['state'], 'unknown')
        with patch.object(m, 'http_json', return_value={'data': []}):
            self.assertEqual(m.discover(self.model)['state'], 'empty')
        with patch.object(m, 'http_json', side_effect=ConnectionRefusedError):
            self.assertEqual(m.discover(self.model)['state'], 'offline')

    def test_work_evidence_changes_and_no_signal_is_not_idle(self):
        m = self.m
        self.assertTrue(hasattr(m, 'discover'), 'missing model activity')
        for values, busy in [([1, 5], True), ([3, 3], None), ([3, 1], None), ([True, 5], None)]:
            feed = [{'data': [{'id': 'local-test'}]}, *[dict(routed_weight_total=v) for v in values]]
            with patch.object(m, 'http_json', side_effect=feed), patch('time.sleep'):
                self.assertIs(m.discover(self.model)['busy'], busy)
        self.sample['model_inventory'] = dict(names=['local-test'], state='online', approved=True, busy=True)
        with self.assertRaises(ValueError):
            self.execute()
        self.assertEqual(self.calls, 0)

    def test_refuse_busy_wrong_model_or_lost_reply(self):
        self.sample['local_model']['name'] = 'another'
        with self.assertRaises(ValueError):
            self.execute()
        self.sample['local_model']['name'] = 'local-test'
        self.sample['attempts'] = ['busy']
        with self.assertRaises(ValueError):
            self.execute()
        self.assertEqual(self.calls, 0)
        self.sample['attempts'] = []
        with self.assertRaises(EOFError):
            self.execute(fail=True)
        record, = (self.root / 'model-jobs').glob('*.json')
        self.assertEqual(d.load(record)['status'], 'unknown')
        with self.assertRaisesRegex(ValueError, 'outcome_unconfirmed'):
            self.execute()
        self.assertEqual(self.calls, 1)

    def test_old_binding_still_blocks_lost_text_but_cannot_supply_a_result(self):
        revision = '9'*32
        key = digest(json.dumps([self.origin, revision, 'local-test', 'hello']).encode())
        folder = self.root / 'model-jobs'
        folder.mkdir(mode=0o700)
        d.compute.save(folder / (key + '.json'), dict(id=key, model='local-test', device='test',
                       revision=revision, status='unknown', reason='outcome_unconfirmed'))
        with self.assertRaisesRegex(ValueError, 'outcome_unconfirmed'):
            self.execute()
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.execute('other')['status'], 'done')

    def test_failure_before_worker_readiness_does_not_create_send_marker(self):
        @contextmanager
        def refusal(*args):
            yield io.BytesIO(), io.BytesIO(b'{"kind":"error"}\n'), {}

        with patch.object(d.compute, 'connect', refusal):
            with self.assertRaisesRegex(self.m.AdmissionDenied, 'model_handshake_failed'):
                self.m.delegate(self.root, self.origin, 'hello')
        with patch.object(self.m, 'ask', side_effect=EOFError):
            with self.assertRaisesRegex(self.m.AdmissionDenied, 'model_handshake_failed'):
                self.m.delegate(self.root, self.origin, 'hello')
        self.assertFalse(list((self.root / 'model-jobs').glob('*.json')))

    def test_worker_refuses_unknown_fields_and_wrong_model(self):
        policy = dict(local_model=self.model)
        for extra in [dict(host='other'), dict(model='another'), dict(port=9001), dict(task='premature')]:
            request: dict = dict(op='model-task', owner='a' * 32, model='local-test')
            request.update(extra)
            with self.assertRaises(ValueError):
                worker.model_request(None, policy, request)

    def test_no_disclosure_before_worker_readiness(self):
        @contextmanager
        def connect(*a, **k):
            yield sent, io.BytesIO(b'{"kind":"model-ready","model":"wrong"}\n'), {}
        sent = io.BytesIO()
        with patch.object(d.compute, 'connect', connect), self.assertRaises(ValueError):
            self.m.ask(self.dev, 'lan', 'local-test', 'private-test', lambda: self.fail('unexpected transfer'))
        self.assertNotIn(b'private-test', sent.getvalue())
