import tempfile
import unittest
import importlib.util
from pathlib import Path
from unittest.mock import patch

from hermes_compute.controller import compute
from hermes_compute.worker import worker_main


class ProjectDispatch(unittest.TestCase):
    def test_worker_error_is_not_a_missing_result_key(self):
        import io
        from hermes_compute.repository import repo_context
        reader = io.BytesIO(b'{"kind":"error","reason":"ValueError"}\n')
        with self.assertRaisesRegex(ValueError, 'worker_error'):
            repo_context.Context.receive(None, reader, io.BytesIO(), lambda: None, 'a'*32)

    def test_worker_error_never_echoes_arbitrary_details(self):
        import io
        from hermes_compute.repository import repo_context
        reader = io.BytesIO(b'{"kind":"error","reason":"private detail"}\n')
        with self.assertRaisesRegex(ValueError, '^worker_error$'):
            repo_context.Context.receive(None, reader, io.BytesIO(), lambda: None, 'a'*32)

    def test_idle_sync_coalesces_changes_and_never_queries_inactive_projects(self):
        from hermes_compute.projects import project_dispatch as pd
        self.assertTrue(hasattr(pd, 'IdleSync'), 'no idle sync')
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            sync = pd.IdleSync(base)
            with patch.object(pd, 'sync_latest', return_value=True) as update:
                sync.tick(1)
                update.assert_not_called()
                file = base / 'demo.py'
                file.write_bytes(b'old')
                rule = dict(root=str(base), identity=[base.stat().st_dev, base.stat().st_ino], include=['demo.py'])
                compute.save(base/'collaboration.json', {'demo': rule})
                pd.activate(base, 'demo', rule, 'a'*64, 'builder')
                sync.tick(61)
                file.write_bytes(b'new')
                sync.tick(121)
                file.write_bytes(b'newer')
                sync.tick(181)
                update.assert_not_called()
                sync.tick(241)
                sync.tick(301)
                update.assert_called_once()

    def test_worker_must_authorize_manifest_and_attempt(self):
        self.assertTrue(hasattr(worker_main, 'project_request'), 'agent protocol not implemented')
        from hermes_compute.projects import project_wire as wire
        with self.assertRaises(ValueError):
            wire.check_open(dict(op='project-agent', project='demo', owner='test', attempt='a'*32,
                                 hashes={'extra.py':'a'*64}, model='demo', snapshot='f'*64),
                            {'projects': {'demo':['ok.py']}}, 'demo')

    def test_decision_requires_clean_idle_approved_candidates(self):
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.projects.project_dispatch'), 'no project scheduling')
        from hermes_compute.projects import project_dispatch as pd
        a = dict(resources=dict(cpu_pct=3, gpu_pct=1, ram_free=9<<30, disk_free=10<<30),
                 connection=dict(route='lan', blocked=[], connect_ms=5), reasons=[], attempts=[],
                 local_model=dict(name='demo', available=True), project_agent=True,
                 model_inventory=dict(approved=True, busy=None), reserve=1<<30)
        b = dict(a, resources=dict(a['resources'], cpu_pct=20))
        samples = {'a':a,'b':b}
        devices = {'a':{}, 'b':{}}
        with patch('hermes_compute.platform.meters.reasons', return_value=[]), patch('hermes_compute.common.profiles.reasons', return_value=[]):
            self.assertEqual(pd.select(devices, samples, 'demo', {}), 'a')
            self.assertEqual(pd.select(devices, samples, 'demo', {'b':[5]}), 'a')
            history = {'a':[990, 1100, 1000], 'b':[300, 240, 260]}
            self.assertEqual(pd.select(devices, samples, 'demo', history), 'b')
            b['model_inventory'] = {'approved':True, 'busy':True}
            self.assertEqual(pd.select(devices, samples, 'demo', history), 'a')
            a['project_storage'] = dict(quota=64<<20, stored=0, free=2<<30, reserve=3<<30)
            self.assertIsNone(pd.select(devices, samples, 'demo', history))
            del a['project_storage']
            a['project_agent'] = False
            self.assertIsNone(pd.select(devices, samples, 'demo', history))

    def test_edited_payload_integrity(self):
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.projects.project_wire'), 'no delta protocol')
        from hermes_compute.projects import project_wire as wire
        files={'a.py':b'test'}
        self.assertEqual(wire.unpack(wire.pack(files), ['a.py']), files)
        for bad in [{'a.py':'***'}, {'b.py':'dGVzdA=='}]:
            with self.assertRaises(ValueError):
                wire.unpack(bad, ['a.py'])
