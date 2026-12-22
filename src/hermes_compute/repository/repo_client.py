"""Repository tools over the authenticated Worker pipe. No host paths in the protocol."""
import subprocess as sp
import threading

from hermes_compute.network.routes import require
from hermes_compute.common.wire import send, packet
from hermes_compute.controller import model_task

TOOLS = {'project_tree', 'project_search', 'project_symbols', 'project_history', 'project_context', 'project_ask'}
QUESTIONS = ('needs_context', 'needs_files', 'needs_decision')


class Tools:
    def __init__(self, editor, names, query):
        self.editor, self.names, self.query = editor, set(names), query
        self.events = []
        self.operations = {}
        self.source_mode = None
        self.browser = None
        self.question = None
        self.lock = threading.Lock()

    def read(self, path, offset=0):
        with self.lock:
            require(not self.question, 'already paused')
            value = (self.editor.read(path, offset) if path in self.editor.paths else
                     self.query('read', dict(path=path, offset=offset)))
            self.events.append(['read', path])
            return value

    def replace(self, path, old, new):
        with self.lock:
            require(not self.question and (path in self.names or self.source_mode == 'server')
                    and ['read', path] in self.events, 'read approved file first')
            value = (self.editor.replace(path, old, new) if path in self.editor.paths else
                     self.query('edit', dict(path=path, old=old, new=new)))
            if self.source_mode:
                self.operations.setdefault(path,[]).append([old,new])
            self.events.append(['edit', path])
            return value

    def ask(self, status, question):
        with self.lock:
            require(not self.question and status in QUESTIONS and not any(k == 'edit' for k, _ in self.events),
                    'ask before editing')
            model_task.check_task(question)
            require(len(question.encode()) <= 2048, 'question too long')
            self.question = dict(status=status, text=question)
            self.events.append(['ask', status])
            return 'Paused. Do not edit; return this question to the initiator now.'

    def lookup(self, action, args):
        with self.lock:
            require(not self.question, 'already paused')
            if self.browser is not None and action in ('tree','search','symbols'):
                result = self.browser.lookup(action,args)
            else:
                result = self.query(action, args)
            self.events.append([action, args.get('path', '')])
            return result

    def install(self, register):
        for name, description, required in (
                ('tree', 'List approved editable files and read-only references.', ()),
                ('search', 'Search original input and references by literal substring.', ('query',)),
                ('symbols', 'Locate matching declarations in the input snapshot.', ('query',)),
                ('history', 'List commit IDs and dates for an approved source.', ('path',)),
                ('context', 'Return project rules, task, criteria and previous answers.', ())):
            def bind(action):
                return lambda **args: self.lookup(action, args)
            if self.source_mode and name in ('tree','search','symbols'):
                register('project_'+name,bind(name),description+' Continue at next_offset until null. For tree, query is a path prefix.',
                         required,('offset','query') if name=='tree' else ('offset',))
            else:
                register('project_' + name, bind(name), description, required)
        register('project_ask', self.ask, 'Pause before editing. status: needs_context, needs_files or needs_decision. '
                 'Ask a single specific question. Never guess a missing decision.', ('status', 'question'))


def channel(incoming, outgoing):
    def query(operation, args):
        send(outgoing, kind='query', operation=operation, args=args)
        result = packet(incoming, bound=131072)
        require(result.get('ok') is True, 'not available')
        return result['result']
    return query


def drive(cmd, cwd, env, request, remote_in, remote_out):
    """Bridge only requests from this child; never forward a shell or a path to the host."""
    with sp.Popen(cmd, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL, env=env, cwd=cwd) as proc:
        timer = threading.Timer(900, proc.kill)
        timer.daemon = True
        timer.start()
        try:
            send(proc.stdin, **request)
            import itertools
            for i in itertools.count():
                msg = packet(proc.stdout, bound=524288)
                if msg.get('kind') == 'finished':
                    require(proc.wait(timeout=12) == 0, 'project process failed')
                    return msg['report']
                require(msg.get('kind') == 'query' and (request.get('brief',{}).get('source_mode') or i < 32), 'invalid query')
                stamp = dict(attempt=request['attempt'], seq=i)
                send(remote_out, kind='project-query', operation=msg['operation'], args=msg['args'], **stamp)
                reply = packet(remote_in, bound=131072)
                require(reply['kind'] == 'project-context' and all(reply[k] == v for k, v in stamp.items()), 'wrong reply')
                send(proc.stdin, **reply)
            raise ValueError('query budget exceeded')
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
