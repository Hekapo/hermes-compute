import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from hermes_compute.controller import compute_jobs as jobs
from hermes_compute.projects import project_dispatch as pd
from hermes_compute.agents import project_agent as agent
from hermes_compute.repository import repo_client
import time


class Fast(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch('hermes_compute.controller.compute_jobs.grant',return_value=['pc','v','test']))
        self.enterContext(patch('hermes_compute.controller.compute_jobs.permission',return_value={}))
        self.enterContext(patch('hermes_compute.projects.project_dispatch.prepare',return_value=dict(revision='r',hashes={'a.py':'a'*64})))

    def test_short_task_or_slow_history_stays_local_no_enqueue(self):
        def submit(text,estimate):
            return jobs.submit(self.root,'a'*64,text,'demo',focus=['a.py'],local_seconds=estimate)
        for bad in (0,-1,True,'3',100000):
            with self.assertRaises(ValueError):submit('small',bad)
        self.assertEqual('local',submit('small',8)['status'])
        self.assertFalse(list((self.root/'background').glob('*.json')))
        with patch.object(pd,'execute',return_value=dict(events=[['read','a.py']],answer='ok',edits={},clean=True,device='pc')):
            for i in range(3):
                k=submit('large'+str(i),90)['job']
                with patch.object(jobs.time,'monotonic',side_effect=[0,0,0,55]):jobs.run(self.root,k)
                self.assertEqual(jobs.read(self.root,k)[2]['status'],'done')
            self.assertEqual('local',submit('normal',32)['status'])
            self.assertTrue(submit('another',130)['launch'])
            self.assertEqual(submit('large0',1)['status'],'done')

    def test_prefetch_only_one_small_local_file_without_edit_right(self):
        path=self.root/'a.py';path.write_text('foo\nbar')
        t=repo_client.Tools(agent.Editor(self.root,['a.py']), ['a.py','b.py'], None)
        self.assertIn('2|bar',agent.preload(t, ['a.py']))
        self.assertEqual(t.events,[['prefetch','a.py']])
        with self.assertRaises(ValueError):t.replace('a.py','foo','other')
        self.assertFalse(agent.preload(t,[]))
        self.assertFalse(agent.preload(t,['a.py','b.py']))
        path.write_text('x'*9000)
        self.assertFalse(agent.preload(t,['a.py']))
        self.assertEqual(t.events,[['prefetch','a.py']])

    def test_catalog_compact_until_explicit_project(self):
        policy=dict(roots=['src'], extensions=['py'],exclude=[])
        rule=dict(include=['a.py'],model='m',devices={'pc':'b'},directories=policy,repository='repo')
        with patch('hermes_compute.projects.project_dispatch.policy',return_value={'demo':rule}),patch('hermes_compute.controller.dispatch.devices'),patch('hermes_compute.controller.dispatch.load'), \
             patch('hermes_compute.controller.model_task.binding',return_value='b'),patch('hermes_compute.controller.model_task.permitted',return_value=({'id':'pc'},'m')), \
             patch('hermes_compute.repository.repo_scope.expand',return_value=dict(rule,include=['a.py','src/b.py'])) as expand:
            self.assertFalse(jobs.projects(self.root,'abc')['projects'][0]['full_list'])
            expand.assert_not_called()
            self.assertEqual(jobs.projects(self.root,'abc',project='demo')['projects'][0]['files'],['a.py','src/b.py'])
            self.assertEqual(jobs.projects(self.root,'abc',project='unknown')['projects'],[])
