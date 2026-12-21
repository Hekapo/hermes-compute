import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import types
import unittest
from unittest.mock import Mock, patch


class ChatJobs(unittest.TestCase):
    def test_submit_routing_and_dedup(self):
        src = Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location('compute_chat_bg', src/'plugins/hermes-compute/__init__.py')
        chat = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(chat)
        ctx = Mock()
        settings = {'controller': str(src/'src/hermes_compute/controller/dispatch.py'), 'root': '/test', 'enable_tools': True, 'enable_chat_reviews': True}
        ctx.get_config.side_effect = settings.get
        with patch.object(Path, 'is_file', return_value=True):
            chat.register(ctx)
        tools = {c.kwargs['name']: c.kwargs['handler'] for c in ctx.register_tool.call_args_list}
        self.assertIn('compute_start', tools)
        self.assertIn('compute_reply', tools)
        fields = dict(HERMES_SESSION_SOURCE='desktop', HERMES_SESSION_ID='saved', HERMES_SESSION_PROFILE='default')
        context = types.SimpleNamespace(bound_session_env=fields.get)
        with patch.dict(sys.modules, {'gateway.session_context':context}), patch.object(subprocess,'run') as invoke, \
                patch.object(chat,'_launch_job',return_value=True) as launch:
            start = tools['compute_start']
            self.assertIn('error', json.loads(start({'task':'hello', 'profile':'another'})))
            invoke.assert_not_called()
            for first in (True, False):
                invoke.return_value = subprocess.CompletedProcess([],0,json.dumps(dict(job='f'*64,status='queued',launch=first)).encode())
                answer = json.loads(start({'task':'hello'}))
                self.assertEqual(answer['status'],'queued')
                self.assertNotIn('hello', str(invoke.call_args.args))
                self.assertEqual(json.loads(invoke.call_args.kwargs['input'])['session'], 'saved')
            launch.assert_called_once()
            invoke.return_value = subprocess.CompletedProcess([],0,json.dumps(dict(job='b'*64,status='queued',launch=True)).encode())
            tools['compute_reply']({'job':'f'*64, 'answer':'keep explicit names'})
            self.assertEqual(launch.call_count,2)
            self.assertEqual(json.loads(invoke.call_args.kwargs['input'])['action'],'reply')
            schemas = {c.kwargs['name']: c.kwargs['schema']['parameters'] for c in ctx.register_tool.call_args_list}
            self.assertIn('local_seconds',schemas['compute_start']['properties'])
            self.assertIn('project',schemas['compute_projects']['properties'])
            invoke.return_value = subprocess.CompletedProcess([],0,json.dumps(dict(status='local',launch=False,submitted=False)).encode())
            local=json.loads(start({'task':'read', 'project':'demo', 'local_seconds':8}))
            self.assertEqual(local,dict(status='local', submitted=False))
            self.assertEqual(launch.call_count,2)
            fields['HERMES_SESSION_SOURCE']='telegram'
            self.assertIn('error',json.loads(start({'task':'test'})))
