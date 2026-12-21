import importlib.util
import tempfile
import unittest
from pathlib import Path


class ProjectTools(unittest.TestCase):
    def test_require_exact_tool_surface(self):
        from hermes_compute.agents import project_agent as agent
        self.assertTrue(hasattr(agent, 'validate_reply'), 'unchecked model tool calls')
        for name in ['terminal', 'read_file', 'tool_call', 'compute_delegate']:
            with self.assertRaises(ValueError):
                agent.validate_reply({'choices': [{'message': {'tool_calls': [{'function': {'name': name}}]}}]})
        agent.validate_reply({'choices': [{'message': {'tool_calls': [{'function': {'name': 'project_read'}}]}}]})

    def test_only_read_then_unique_edit_on_known_regular_files(self):
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.agents.project_agent'), 'no project tool boundary')
        from hermes_compute.agents.project_agent import Editor
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            (base / 'demo.py').write_bytes(b'old old text\n')
            (base / 'other.py').write_bytes(b'untouched')
            editor = Editor(base, ['demo.py'])
            for path in ('../demo.py', 'other.py', '/etc/hosts'):
                with self.assertRaises(ValueError):
                    editor.read(path)
            with self.assertRaises(ValueError):
                editor.replace('demo.py', 'text', 'NEW')
            self.assertIn('text', editor.read('demo.py'))
            with self.assertRaises(ValueError):
                editor.replace('demo.py', 'old', 'new')
            editor.replace('demo.py', 'text', 'NEW')
            self.assertEqual((base / 'demo.py').read_bytes(), b'old old NEW\n')
            (base / 'demo.py').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                editor.replace('demo.py', 'changed', 'X')
            self.assertEqual((base / 'other.py').read_bytes(), b'untouched')
