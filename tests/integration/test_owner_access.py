import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

CODE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CODE / "src"))
from hermes_compute.controller import dispatch as d

spec = importlib.util.spec_from_file_location("compute_chat", CODE / "plugins/hermes-compute/__init__.py")
assert spec and spec.loader
chat = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chat)
register = chat.register


class OwnerAccess(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.policy = self.root / 'profile-access.json'
        self.pin = 'c' * 64
        rule = dict(operation='java', snapshot=self.pin, include=['Example.java'],
                    project=str(self.root.with_name('offline-project')), devices=['build'])
        d.compute.save(self.root / 'recipes.json', {'pinned': rule, 'not-listed': rule, 'unlinked': rule})
        grant = dict(profile='default', session='legacy', operation='java', snapshot=self.pin)
        d.compute.save(self.root / 'catalog-chats.json', {'pinned': grant, 'not-listed': grant})
        self.dev = dict(id='build', host='offline-build', os='linux', owner='a' * 32, user='qa',
                        root='/srv/build', python='/usr/bin/python3', routes=[dict(name='lan', alias='offline')])
        d.compute.save(self.root / 'devices.json', dict(devices=[self.dev]))
        config = dict(controller=str(CODE / 'src/hermes_compute/controller/dispatch.py'), root=str(self.root), enable_tools=True,
                      enable_chat_catalog=True, enable_chat_builds=True)
        tools = {}
        register(SimpleNamespace(get_config=config.get, register_command=lambda *a, **k: None,
                                 register_tool=lambda **k: tools.update({k['name']: k['handler']})))
        self.catalog = tools['compute_catalog']

    def enable(self, *, recipes=('pinned', 'unlinked'), model=False):
        d.compute.save(self.policy, dict(profile='default', source='desktop', recipes=list(recipes), model=model))

    def call_catalog(self, session, profile='default', source='desktop', **args):
        values = dict(HERMES_SESSION_PROFILE=profile, HERMES_SESSION_ID=session, HERMES_SESSION_SOURCE=source)
        with patch.dict(sys.modules, {'gateway.session_context': SimpleNamespace(bound_session_env=values.get)}):
            return json.loads(self.catalog(args))

    @staticmethod
    def origin(session, profile='default'):
        return hashlib.sha256(json.dumps([profile, session]).encode()).hexdigest()

    def enroll(self):
        self.enable(recipes=('pinned',))
        self.assertIn('projects', self.call_catalog('second'))
        return self.origin('second')

    def test_text_tools_distinguish_chat_denial_from_stale_device_grant(self):
        self.enable(model=False)
        share = self.root / 'model-share.json'
        d.compute.save(share, dict(device='build', revision='0' * 32, model='demo', origins=[]))
        config = dict(controller=str(CODE / 'src/hermes_compute/controller/dispatch.py'),
                      root=str(self.root), enable_tools=True, enable_chat_reviews=True)
        tools = {}
        register(SimpleNamespace(get_config=config.get, register_command=lambda *a, **k: None,
                                 register_tool=lambda **k: tools.update({k['name']: k['handler']})))
        fields = dict(HERMES_SESSION_PROFILE='default', HERMES_SESSION_ID='saved', HERMES_SESSION_SOURCE='desktop')
        with patch.dict(sys.modules, {'gateway.session_context': SimpleNamespace(bound_session_env=fields.get)}), \
                patch.object(chat, '_launch_job') as launch:
            for enabled, reason in [(False, 'operation_not_allowed_for_chat'), (True, 'model_grant_changed')]:
                self.policy.unlink()
                self.enable(model=enabled)
                for name in ('compute_start', 'compute_delegate'):
                    with self.subTest(name=name, reason=reason):
                        reply = json.loads(tools[name]({'task': 'private test input'}))
                        self.assertEqual(reply.get('reason'), reason, reply)
                        self.assertEqual(set(reply), {'error', 'reason'})
                        self.assertNotIn('private test input', str(reply))
            launch.assert_not_called()
            self.assertFalse((self.root / 'model-jobs').exists())

    def test_owner_catalog_in_two_chats_then_policy_revoked(self):
        self.assertEqual(self.call_catalog('second'), {'projects': []})
        self.enable()
        first = self.call_catalog('legacy')
        self.assertEqual([x['recipe'] for x in first['projects']], ['not-listed', 'pinned'])
        second = self.call_catalog('second')
        self.assertEqual([x['recipe'] for x in second['projects']], ['pinned'])
        self.assertEqual(self.call_catalog('second', profile='other'), {'projects': []})
        self.assertIn('error', self.call_catalog('second', source='telegram'))
        self.assertIn('error', self.call_catalog('second', origin='a' * 64))
        with patch.dict(os.environ, {'HERMES_SESSION_ID': 'second', 'HERMES_SESSION_PROFILE': 'default',
                                     'HERMES_SESSION_SOURCE': 'desktop'}):
            self.assertIn('error', self.call_catalog(None))
        self.policy.unlink()
        self.assertEqual(self.call_catalog('second'), {'projects': []})
        self.assertEqual(self.call_catalog('legacy'), first)

    def test_owner_catalog_includes_previously_disclosed_dynamic_recipe(self):
        rules_path = self.root / 'recipes.json'
        rules = d.load(rules_path)
        rules['rolling'] = dict(rules['pinned'], operation='auto', include=['item.py'], snapshot='current')
        d.fleet._publish(rules_path, d.fleet._read(rules_path), rules)
        grants_path = self.root / 'catalog-chats.json'
        grants = d.load(grants_path)
        grants['rolling'] = dict(profile='default', session='legacy', operation='pycheck')
        d.fleet._publish(grants_path, d.fleet._read(grants_path), grants)
        visible = dict(recipe='rolling', operation='pycheck', executor='worker', tool='compute_auto', allowed_devices=1)
        self.assertIn(visible, self.call_catalog('legacy')['projects'])
        self.assertEqual(self.call_catalog('second'), {'projects': []})
        self.enable(recipes=('rolling',))
        # The project path does not exist: listing must not read the project.
        self.assertEqual(self.call_catalog('second'), {'projects': [visible]})

    def test_build_keeps_legacy_queue_key_and_scopes_new_chat(self):
        second = self.enroll()
        legacy = self.origin('legacy')
        _, key = d.recipe(self.root, 'pinned')
        rows = {}
        board = Mock()

        def enqueue(recipe, snapshot, key, *, origin, scoped=False):
            task = 't_00000002' if scoped else 't_00000001'
            row = dict(task_id=task, recipe=recipe, snapshot=snapshot, key=key, status='ready')
            rows.setdefault(task, (origin, row))
            return task

        def get(task, *, origin=None):
            owner, row = rows[task]
            if origin is not None and owner != origin:
                raise ValueError('different review origin')
            return row

        board.enqueue.side_effect = enqueue
        board.get.side_effect = get
        first = d.chat_build(self.root, board, 'pinned', legacy)
        board.enqueue.assert_called_once_with('pinned', self.pin, key, origin=legacy)
        own = d.chat_build(self.root, board, 'pinned', second)
        board.enqueue.assert_called_with('pinned', self.pin, key, origin=second, scoped=True)
        self.assertNotEqual(first['task_id'], own['task_id'])
        self.assertEqual(d.chat_build(self.root, board, 'pinned', second), own)
        with self.assertRaisesRegex(ValueError, 'different review origin'):
            d._chat_state(self.root, board, 'pinned', second, build=True, task=first['task_id'])
        self.policy.unlink()
        with self.assertRaisesRegex(ValueError, 'unapproved chat'):
            d._chat_state(self.root, board, 'pinned', second, build=True, task=own['task_id'])
        self.assertEqual(d.chat_build(self.root, board, 'pinned', legacy), first)

    def test_queued_build_rechecks_owner_access_before_reservation(self):
        origin = self.enroll()
        dev = d.devices(d.load(self.root / 'devices.json'))['build']
        rule, key = d.recipe(self.root, 'pinned')
        board = Mock()
        task = 't_00000003'
        row = dict(task_id=task, recipe='pinned', key=key, snapshot=self.pin)
        claim = dict(row, origin=origin, attempt='b' * 32)
        self.assertTrue(d._chat_scope(self.root, origin, 'pinned', rule, key))
        self.policy.unlink()
        with patch.object(d, '_reserve') as reserve, patch.object(d, '_execute') as execute:
            result = d._run_assignment(self.root, board, row, claim, rule, 'build', dev, set())
        self.assertEqual(result, dict(status='blocked', task_id=task))
        board.block.assert_called_once_with(claim, 'reconcile_required')
        reserve.assert_not_called()
        execute.assert_not_called()

    def test_explicit_chat_revocation_takes_priority_over_profile(self):
        origin = self.enroll()
        initial = d.chat_access(self.root, origin)
        pinned = next(row for row in initial['projects'] if row['recipe'] == 'pinned')
        self.assertTrue(pinned['enabled'])
        d.chat_access(self.root, origin, dict(recipe='pinned', revision=initial['revision'], enabled=False))
        self.assertEqual(self.call_catalog('second'), {'projects': []})
        self.assertIn('pinned', [x['recipe'] for x in self.call_catalog('legacy')['projects']])

    def test_invalid_policy_or_receipt_never_extends_access(self):
        from hermes_compute.controller import owner_access

        enrolled = self.enroll()
        cap = 'recipe:pinned'
        self.assertFalse(owner_access.allowed(self.root, self.origin('never-bound'), cap))
        self.assertFalse(owner_access.allowed(self.root, enrolled, 'pinned'))
        self.assertFalse(owner_access.allowed(self.root, enrolled, 'model'))
        self.assertFalse(owner_access.allowed(self.root, '../pinned', cap))
        with self.assertRaises(ValueError):
            owner_access.identify(self.root, 'default', 'invalid\nchat', 'desktop')
        with self.assertRaises(ValueError):
            owner_access.identify(self.root, 'default', 'non-desktop', 'telegram')
        self.assertTrue(owner_access.allowed(self.root, enrolled, cap))
        self.policy.chmod(0o644)
        self.assertFalse(owner_access.allowed(self.root, enrolled, cap))
        self.policy.chmod(0o600)
        receipt = self.root / 'profile-origins' / (enrolled + '.json')
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('second', receipt.read_text())
        receipt.rename(receipt.with_suffix('.saved'))
        receipt.symlink_to(receipt.with_suffix('.saved'))
        self.assertFalse(owner_access.allowed(self.root, enrolled, cap))


if __name__ == '__main__':
    unittest.main()
