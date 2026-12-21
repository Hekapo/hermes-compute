import io
import tempfile
import unittest
import importlib.util
from pathlib import Path
from unittest.mock import patch
from hermes_compute.controller import compute_jobs as jobs
from hermes_compute.agents import project_agent as agent
from hermes_compute.projects import project_wire
from hermes_compute.projects import project_space
from hermes_compute.common.wire import send, packet


class Sessions(unittest.TestCase):
    def test_scoped_question_no_execution_after_ask(self):
        self.assertIn('project_ask', agent.ALLOWED)
        from hermes_compute.repository import repo_client as rc
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            (work/'file.py').write_bytes(b'old')
            c = rc.Tools(agent.Editor(work, ['file.py']), ['file.py','other.py'],lambda action,args:'remote')
            self.assertEqual(c.read('file.py'), 'old')
            self.assertEqual(c.read('other.py'), 'remote')
            with self.assertRaises(ValueError):
                c.ask('no', 'question')
            c.ask('needs_decision', 'What is the precision?')
            self.assertEqual(c.question['status'],'needs_decision')
            with self.assertRaises(ValueError):
                c.replace('file.py','old','new')
            self.assertEqual((work/'file.py').read_bytes(), b'old')

    def test_reply_only_in_origin_and_same_snapshot(self):
        self.assertTrue(hasattr(jobs,'reply'), 'missing clarification handler')
        with tempfile.TemporaryDirectory() as td, patch('hermes_compute.controller.compute_jobs.grant',return_value=['pc','v','test']), \
                patch('hermes_compute.controller.compute_jobs.permission',return_value={}), patch('hermes_compute.projects.project_dispatch.prepare') as prepare, \
                patch('hermes_compute.projects.project_dispatch.execute') as execute:
            root=Path(td).resolve();o='a'*64
            prepare.return_value=dict(hashes={'x.py':'a'*64},revision='r',snapshot='123',references={},base_commit='head')
            execute.return_value=dict(question={'status':'needs_context','text':'Which format?'},clean=True,edits={},events=[])
            first=jobs.submit(root,o,'task','demo',context='keep API',focus=['x.py'])['job']
            jobs.run(root,first)
            self.assertEqual(jobs.result(root,o,first)['question'],'Which format?')
            with self.assertRaises(ValueError):jobs.reply(root,'b'*64,first,'x')
            prepare.return_value['snapshot']='changed'
            with self.assertRaises(ValueError):jobs.reply(root,o,first,'x')
            prepare.return_value['snapshot']='123'
            child=jobs.reply(root,o,first,'json')
            self.assertTrue(child['launch'])
            self.assertFalse(jobs.reply(root,o,first,'json')['launch'])
            with self.assertRaises(ValueError):jobs.reply(root,o,first,'csv')
            current=jobs.read(root,child['job'])[2]
            self.assertEqual(current['dialogue'][0]['answer'],'json')
            self.assertEqual(current['context'],'keep API')
            self.assertEqual(current['focus'],['x.py'])

    def test_server_mode_never_writes_project_on_worker(self):
        self.assertTrue(hasattr(project_wire,'repository_run'), 'missing repository wire')
        files={'a.py':b'code'};hashes=project_space.manifest(files)
        with tempfile.TemporaryDirectory() as td:
            base=Path(td).resolve()
            for n in ('Workspaces','System','Cache','Projects','Results'):(base/n).mkdir()
            stamp=dict(attempt='a'*32,snapshot=project_space.snapshot_id(hashes))
            req=dict(owner='test',op='repo-agent',model='test',project='demo',hashes=hashes,**stamp)
            payload=dict(task='lookup',delta={},mode='server',paths=[],brief={},attempt=stamp['attempt'])
            with patch('hermes_compute.agents.project_agent.run',return_value=dict(events=[['read','a.py']],answer='ok',calls=1,model='test',attempt=stamp['attempt'])):
                report=project_wire.repository_run(base,req,payload,{},dict(reserve=0),lambda:None,None,None)
            self.assertEqual(report['edits'],{})
            self.assertFalse(any((base/'Projects').iterdir()))
            self.assertFalse(any((base/'Workspaces').iterdir()))
