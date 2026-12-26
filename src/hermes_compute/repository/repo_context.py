"""Bounded project knowledge and exact, allowlisted requests on the existing worker channel."""
import json
from pathlib import Path
import re

from hermes_compute.controller import model_task
from hermes_compute.projects import project_space as space
from hermes_compute.repository import repo_view
from hermes_compute.agents.project_agent import Editor
from hermes_compute.network.routes import require
from hermes_compute.common.wire import digest, send, worker_reply


def describe(rule):
    root = Path(rule['root'])
    reference = rule.get('reference', [])
    docs = rule.get('docs', [])
    require(type(reference) is list and type(docs) is list and set(docs) <= set(reference)
            and not set(reference).intersection(rule['include']) and len(reference) <= 512, 'reference scope')
    refs = {}
    total = 0
    for start in range(0, len(reference), 32):
        files = space.capture(root, reference[start:start+32])
        total += sum(map(len, files.values()))
        require(total <= 8 << 20, 'reference budget exceeded')
        refs.update(space.manifest(files))
    require(len(refs) == len(reference), 'duplicate reference')
    if rule.get('brief'):
        model_task.check_task(rule['brief'])
    return dict(base_commit=repo_view.head(rule), references=refs)


class Context:
    def __init__(self, view, rule, job, local):
        self.rule, self.job, self.view = rule, job, view
        self.local = set(local)
        self.editable = set(rule['include'])
        self.refs = job['references']
        self.editor = Editor(view, self.editable - self.local)
        self.editor.whole = 'source_tree' in rule
        self.records = []
        self.sent = 0
        self.browser = None

    def read(self, path, offset=0):
        require(type(offset) is int and offset >= 0, 'offset')
        if self.browser is not None and path in self.refs:
            from hermes_compute.repository import source_tree
            return source_tree.read(self.view,path).decode()[offset:offset+16000]
        if path in self.refs:
            raw = space.capture(Path(self.rule['root']), [path])[path]
            require(digest(raw) == self.refs[path], 'changed reference')
            return raw.decode()[offset:offset+10000]
        return self.editor.read(path, offset)

    def scan(self, query, symbols=False):
        require(type(query) is str and 0 < len(query.strip()) <= 160, 'invalid query')
        found = []
        for path in sorted(self.editable | self.refs.keys()):
            if path in self.refs:
                raw = space.capture(Path(self.rule['root']), [path])[path]
                require(digest(raw) == self.refs[path], 'changed reference')
            else:
                raw = space.capture(self.view, [path])[path]
            for i, line in enumerate(raw.decode().splitlines(), 1):
                if query.casefold() not in line.casefold():
                    continue
                if symbols and not re.search(r'\b(def|class|function|struct|enum|interface|fn|let|const|local)\b', line):
                    continue
                found.append(dict(path=path, line=i, text=line[:240]))
                if len(found) >= 24:
                    return found
        return found

    def brief(self):
        return dict(project=self.rule.get('brief', '')[:3000], task=self.job['task'],
                    criteria=self.job.get('context', ''), revision=self.job['base_commit'],
                    documentation={n: self.read(n)[:1200] for n in self.rule.get('docs', [])[:3]},
                    clarification=self.job.get('dialogue', []))

    def call(self, operation, args):
        require(type(args) is dict, 'invalid request')
        if self.browser is not None and operation in ('tree', 'search', 'symbols'):
            return self.browser.lookup(operation,args)
        if operation == 'tree' and not args:
            return dict(editable=sorted(self.editable), reference=sorted(self.refs), local=sorted(self.local))
        if operation == 'context' and not args:
            return self.brief()
        if operation in ('search', 'symbols') and set(args) == {'query'}:
            return self.scan(args['query'], operation == 'symbols')
        if operation == 'history' and set(args) == {'path'}:
            return repo_view.history(self.rule, self.job['base_commit'], args['path'])
        if operation == 'read' and set(args) in ({'path'}, {'path', 'offset'}):
            return self.read(**args)
        if operation == 'edit' and set(args) == {'path', 'old', 'new'}:
            model_task.check_task(args['new'] or 'deletion')
            return self.editor.replace(**args)
        raise ValueError('unsupported project request')

    def receive(self, reader, writer, guard, attempt):
        import itertools
        for seq in itertools.count():
            frame = worker_reply(reader, bound=524288)
            if frame.get('kind') != 'project-query':
                require(frame.get('kind') == 'project-result' and type(frame.get('report')) is dict,
                        'invalid project response')
                return frame
            require(frame.get('attempt') == attempt and frame.get('seq') == seq and (self.browser is not None or seq < 32), 'wrong query')
            guard()
            name = frame['operation']
            try:
                value = self.call(name, frame['args'])
                size = len(json.dumps(value, ensure_ascii=False).encode())
                require(size <= 98304 and (self.browser is not None or self.sent + size <= 524288), 'context limit')
                self.sent += size
                self.records.append(name)
                answer = dict(ok=True, result=value)
            except (TypeError, KeyError, ValueError, OSError):
                answer = dict(ok=False)
            send(writer, kind='project-context', attempt=attempt, seq=seq, **answer)
        raise ValueError('too many queries')
