"""Private background jobs. The launcher sees a job id, never project content or chat data."""
import fcntl
import json
import os
import sys
import statistics
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hermes_compute.controller import dispatch as d
from hermes_compute.controller import fleet
from hermes_compute.controller import model_task
from hermes_compute.network.routes import SHA, decode, require
from hermes_compute.common.wire import digest


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True, separators=(',', ':')).encode())


def folder(root):
    path = d.private(root) / 'background'
    path.mkdir(mode=0o700, exist_ok=True)
    return d.private(path)


@contextmanager
def lock(root):
    with os.fdopen(os.open(folder(root) / '.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), 'r+b') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _archive(root):
    path = folder(root) / 'archive'
    path.mkdir(mode=0o700, exist_ok=True)
    return d.private(path)


def _rotate(root, records, terminal):
    # Called only under the queue lock. Preserve exact receipts and replay keys.
    if len(records) < 1024:
        return
    require(len(terminal) > len(records) - 1024, 'job quota')
    archive = _archive(root)
    for _, path in sorted(terminal)[:len(records) - 768]:
        # Move the record last: an interruption cannot remove its replay key.
        for suffix in ('.handoff', '.receipt', '.clean', '.json'):
            source = path.with_suffix(suffix)
            if not os.path.lexists(source):
                continue
            destination = archive / source.name
            require(not os.path.lexists(destination), 'archive collision')
            fleet._read(source, private=True)
            source.rename(destination)
    fleet._sync_directory(archive)
    fleet._sync_directory(archive.parent)


def read(root, key):
    require(type(key) is str and SHA.fullmatch(key), 'invalid id')
    path = folder(root) / (key + '.json')
    try:
        raw = fleet._read(path, private=True)
    except FileNotFoundError:
        path = _archive(root) / path.name
        raw = fleet._read(path, private=True)
    value = decode(raw)
    require(value['job'] == key, 'wrong job')
    return path, raw, value


def grant(root, origin):
    dev, model, revision = model_task.permitted(root, d.devices(d.load(root / 'devices.json')), origin,
                                               with_revision=True)
    return [dev['id'], revision, model]


def projects(root, origin, project='', prefix='', offset=0):
    from hermes_compute.projects import project_dispatch
    require(type(project) is str and (not project or d.RECIPE.fullmatch(project)), 'invalid project')
    return project_dispatch.projects(root, origin, project, prefix, offset)


def permission(root, job):
    require(grant(root, job['origin']) == job['grant'], 'permission changed')
    if job['project']:
        from hermes_compute.projects import project_dispatch
        return project_dispatch.permission(root, job)


def submit(root, origin, task, project='', context='', focus=None, local_seconds=None, workspace='auto'):
    model_task.check_task(task)
    require(type(project) is str and (not project or d.RECIPE.fullmatch(project)), 'unknown project')
    require(local_seconds is None or (type(local_seconds) is int and 1 <= local_seconds <= 3600 and project),
            'invalid local estimate')
    require(workspace in ('auto','server','local') and (workspace=='auto' or (project and local_seconds is None)), 'invalid workspace')
    require(focus is None or (type(focus) is list and len(focus)<=128 and all(type(n) is str for n in focus)), 'focus')
    record = dict(origin=origin, grant=grant(root, origin), task=task, project=project)
    if project:
        from hermes_compute.projects import project_dispatch
        record.update(project_dispatch.prepare(root, origin, project,focus=focus))
        if workspace!='auto':
            require('source_count' in record, 'source tree required')
            record['workspace']=workspace
    require(type(context) is str and (not context or project) and (focus is None or project), 'project required')
    if context:
        model_task.check_task(context)
        record['context'] = context
    if focus is not None:
        require('source_count' in record or set(focus)<=record['hashes'].keys(), 'scope')
        record['focus'] = sorted(set(focus))
    with lock(root):
        return _queue(root, record, local_seconds)


def _prefer_local(root, record, seconds):
    # Heuristic, never proof of acceleration. No extra inference, network probes or local execution.
    if seconds <= 20:
        return True
    samples = []
    recent = sorted(folder(root).glob('*.json'), key=lambda p:p.stat().st_mtime_ns, reverse=True)[:40]
    for path in recent:
        prior = decode(fleet._read(path, private=True))
        if (prior.get('status') not in ('done','applied') or prior.get('grant') != record['grant']
                or prior.get('revision') != record['revision'] or prior.get('project') != record['project']
                or prior.get('focus') != record.get('focus') or prior.get('parent')
                or not 0 <= time.time_ns() - prior.get('finished',0) < 86400 * 10**9):
            continue
        out = prior.get('output', {})
        if (out.get('clean') and out.get('device') == record['grant'][0]
                and d.compute.valid_duration(out.get('elapsed_ms'))
                and prior.get('digest') == fingerprint([prior['job'],out])):
            samples.append(out['elapsed_ms'])
            if len(samples) == 5:
                break
    return len(samples) >= 3 and seconds * 1000 <= statistics.median(samples)


def _queue(root, record, local_seconds=None):
    key = fingerprint(record)
    path = folder(root) / (key + '.json')
    if os.path.lexists(path) or os.path.lexists(_archive(root) / path.name):
        previous = read(root, key)[2]
        if previous['status'] == 'unknown':
            return dict(job=key, status='unknown', reason='outcome_unconfirmed', replay_blocked=True, launch=False)
        if previous['status'] == 'failed' and previous.get('reason') == 'model_output_limit':
            return dict(job=key, status='failed', reason='model_output_limit', launch=False)
        return dict(job=key, status=previous['status'], launch=False)
    permission(root, record)
    records = list(folder(root).glob('*.json'))
    active = 0
    terminal = []
    for prior in records:
        previous = decode(fleet._read(prior, private=True))
        if (previous['status'] in ('done', 'applied', 'failed', 'blocked') and previous.get('job') == prior.stem
                and SHA.fullmatch(prior.stem) and type(previous.get('finished')) is int):
            terminal.append((previous['finished'], prior))
        active += previous['status'] in ('queued', 'running')
        # A new grant changes the exact job ID. It does not settle the old handoff.
        if previous['status'] == 'unknown' and all(previous.get(field) == record.get(field)
                for field in ('origin', 'project', 'snapshot', 'task', 'context', 'focus', 'parent', 'dialogue')):
            require(previous['job'] == prior.stem and SHA.fullmatch(prior.stem), 'wrong job')
            return dict(job=prior.stem, status='unknown', reason='outcome_unconfirmed',
                        replay_blocked=True, launch=False)
    if local_seconds is not None and _prefer_local(root, record, local_seconds):
        return dict(status='local', launch=False, reason='short_or_no_speedup', submitted=False)
    require(active < 8, 'queue full')
    _rotate(root, records, terminal)
    fleet._publish(path, None, dict(record, job=key, status='queued', created=time.time_ns()))
    return dict(job=key, status='queued', launch=True)


def transition(root, key, expected, **fields):
    with lock(root):
        path, raw, job = read(root, key)
        if job['status'] != expected:
            return None
        job.update(fields)
        fleet._publish(path, raw, job)
        return job


WAIT_SECONDS = 600


def _claim(root, key):
    # The per-job launch marker survives a crashed runner. Never start a second runner.
    with lock(root):
        path, raw, item = read(root, key)
        if item['status'] != 'queued' or 'claimed' in item:
            return None, []
        earlier = []
        for p in folder(root).glob('*.json'):
            if p == path:
                continue
            other = decode(fleet._read(p, private=True))
            if (other['status'] in ('queued', 'running') and other['grant'][0] == item['grant'][0]
                    and (other['created'], other['job']) < (item['created'], key)):
                earlier.append(other['job'])
        item.update(claimed=time.time_ns())
        fleet._publish(path, raw, item)
        return item, earlier


def _dispatch(root, job):
    if job['project']:
        from hermes_compute.projects import project_dispatch
        return project_dispatch.execute(root, job)
    row = model_task.delegate(root, job['origin'], job['task'])
    require(row['status'] == 'done' and row['device'] == job['grant'][0]
            and row['model'] == job['grant'][2] and digest(row['answer'].encode()) == row['sha256'],
            'invalid model receipt')
    return dict(answer=row['answer'], model=row['model'], device=row['device'])


def run(root, key):
    job, earlier = _claim(root, key)
    if job is None:
        return
    entered = time.monotonic()
    deadline = entered + WAIT_SECONDS
    delay = .25
    current, state = 'queued', 'blocked'
    try:
        while True:
            permission(root, job)
            if time.monotonic() >= deadline:
                transition(root, key, 'queued', status='blocked', reason='slot_timeout', finished=time.time_ns())
                return
            earlier = [k for k in earlier if read(root, k)[2]['status'] in ('queued', 'running')]
            if not earlier:
                start = time.monotonic()
                if not transition(root, key, 'queued', status='running', started=time.time_ns()):
                    return
                current, state = 'running', 'unknown'
                try:
                    data = _dispatch(root, job)
                    break
                except model_task.SlotBusy:
                    # Only explicit pre-send contention. Transport errors may mean execution.
                    if not transition(root, key, 'running', status='queued', started=None):
                        return
                    current, state = 'queued', 'blocked'
            time.sleep(max(0, min(delay, deadline-time.monotonic())))
            delay = min(delay*2, 3.0)
        permission(root, job)
        data['wait_ms'] = max(0, round(1000 * (start - entered)))
        data['elapsed_ms'] = max(1, round(1000 * (time.monotonic() - start)))
        question = data.get('question')
        status = 'done'
        if question:
            require(job['project'] and data['clean'] and not data['edits'] and question['status'] in QUESTIONS,
                    'invalid request for clarification')
            model_task.check_task(question['text'])
            require(len(question['text'].encode()) <= 2048, 'question too long')
            status = question['status']
        transition(root, key, 'running', status=status, output=data, digest=fingerprint([key, data]), finished=time.time_ns())
    except model_task.OutputLimit:
        transition(root, key, current, status='failed', reason='model_output_limit', finished=time.time_ns())
    except model_task.AdmissionDenied as exc:
        transition(root, key, current, status='blocked', reason=str(exc), finished=time.time_ns())
    except Exception as exc:
        if job.get('source_count'):
            from hermes_compute.repository.source_channel import LocalUnavailable
            if isinstance(exc, LocalUnavailable):
                state='blocked'
        details: dict = dict(reason=type(exc).__name__)
        if state == 'unknown':
            details.update(reason='outcome_unconfirmed', diagnostic=type(exc).__name__, replay_blocked=True)
        transition(root, key, current, status=state, finished=time.time_ns(), **details)


QUESTIONS = ('needs_context', 'needs_files', 'needs_decision')


def reply(root, origin, job, answer):
    from hermes_compute.projects import project_dispatch
    model_task.check_task(answer)
    require(len(answer.encode()) <= 4096, 'answer too long')
    with lock(root):
        path, raw, original = read(root, job)
        require(original['origin'] == origin and original['status'] in QUESTIONS, 'not your question')
        permission(root, original)
        require(fingerprint([job, original['output']]) == original['digest'], 'changed question')
        if original.get('followup'):
            next_job = original['followup']
            child = read(root, next_job)[2]
            require(child['origin'] == origin and child['dialogue'][-1]['answer'] == answer, 'already answered')
            return dict(job=next_job, status=child['status'], launch=False)
        snapshot = project_dispatch.prepare(root, origin, original['project'])
        require(all(original[k] == v for k,v in snapshot.items()), 'project changed; start a fresh review')
        dialog = original.get('dialogue', []) + [dict(question=original['output']['question']['text'], answer=answer)]
        require(len(dialog) <= 3, 'clarification limit')
        record = {k:original[k] for k in ('origin','task','project','grant','context','focus','workspace') if k in original}
        record.update(snapshot, parent=job, dialogue=dialog)
        submitted = _queue(root, record)
        fleet._publish(path, raw, dict(original, followup=submitted['job']))
        return submitted


def _recover(root, record):
    permission(root, record)
    if record['project']:
        from hermes_compute.projects import project_dispatch
        output = project_dispatch.recover(root, record)
    else:
        device, revision, model = record['grant']
        key = digest(json.dumps([record['origin'], revision, model, record['task']]).encode())
        row = decode(fleet._read(root / 'model-jobs' / (key + '.json'), private=True))
        require(row['status'] == 'done' and row['id'] == key and row['model'] == model
                and row['device'] == device and digest(model_task.answer_text(row['answer']).encode()) == row['sha256'],
                'invalid model receipt')
        output = dict(answer=row['answer'], model=model, device=device)
    permission(root, record)
    return dict(status='recovered', job=record['job'], replay_blocked=True, read_only=True, **output)


def result(root, origin, job):
    record = read(root, job)[2]
    require(record['origin'] == origin, 'not your result')
    if record['status'] in ('unknown', 'running'):
        try:
            return _recover(root, record)
        except (KeyError, TypeError, ValueError, OSError, EOFError, subprocess.TimeoutExpired):
            # Missing, stale, unauthorized or incomplete evidence never permits another send.
            pass
    if record['status'] == 'unknown':
        # A reauthorized chat may learn only that replay is unsafe, not old project details.
        grant(root, origin)
        if record['project']:
            require(any(p['project'] == record['project'] for p in projects(root, origin)['projects']),
                    'unapproved project')
        return dict(status='unknown', job=job, reason='outcome_unconfirmed', replay_blocked=True)
    permission(root, record)
    response = dict(status=record['status'], job=job, project=record['project'])
    if record['status'] in QUESTIONS:
        require(fingerprint([job, record['output']]) == record['digest'], 'changed question')
        return dict(response, question=record['output']['question']['text'], followup=record.get('followup'))
    if record['status'] not in ('done', 'applied'):
        if 'reason' in record:
            response['reason'] = record['reason']
        return response
    data = record['output']
    require(fingerprint([job, data]) == record['digest'], 'result changed')
    response.update({k: data[k] for k in ('answer', 'model', 'device', 'elapsed_ms')})
    if 'wait_ms' in data:
        response['wait_ms'] = data['wait_ms']
    if record['project']:
        response.update({k:data[k] for k in ('mode','reason','paths','queries','query_bytes','branch','base_commit','source_count','source_bytes','git') if k in data})
        response.update(diff=data['diff'], digest=record['digest'], files=sorted(data['edits']),
                        transferred=data['transferred'], events=data['events'], clean=data['clean'])
    return response


def merge(root, origin, job, digest):
    from hermes_compute.projects import project_dispatch
    with lock(root):
        require(read(root, job)[2]['status'] in ('done', 'applied'), 'not an applicable result')
        current = result(root, origin, job)
        require(current.get('files') and current.get('digest') == digest, 'review exact edits first')
        if current['status'] == 'applied':
            return current
        path, raw, record = read(root, job)
        project_dispatch.merge(root, record)
        fleet._publish(path, raw, dict(record, status='applied'))
        return result(root, origin, job)


def main():
    os.umask(0o077)
    root = d.private(Path(sys.argv[1]))
    if len(sys.argv) == 4 and sys.argv[2] == 'run':
        key = sys.argv[3]
        run(root, key)
        print('Compute: ' + read(root, key)[2]['status'] + '. Read compute_result(job=' + key + '). Do not resubmit.')
        return
    require(len(sys.argv) == 2, 'arguments')
    payload = decode(sys.stdin.buffer.read(131072))
    require(set(payload) == {'profile', 'session', 'source', 'action', 'args'}, 'invalid context')
    from hermes_compute.controller import owner_access
    origin = owner_access.identify(root, payload['profile'], payload['session'], payload['source'])
    action, args = payload['action'], payload['args']
    if action == 'start':
        require(type(args) is dict and {'task'} <= args.keys() <= {'task','project','context','focus','local_seconds','workspace'},
                'unexpected fields')
    else:
        expected = {'reply': ({'job','answer'},), 'result': ({'job'},),
                    'apply': ({'job','digest'},), 'projects': (set(), {'project'}, {'project','offset'}, {'project','prefix'}, {'project','prefix','offset'})}
        require(type(args) is dict and set(args) in expected[action], 'unexpected fields')
    fn = {'start': submit, 'reply': reply, 'result': result, 'apply': merge, 'projects': projects}[action]
    print(json.dumps(fn(root, origin, **args), ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except model_task.AdmissionDenied as error:
        print(json.dumps({'denied': str(error)}))
        sys.exit(1)
    except Exception as error:
        print(json.dumps({'error': 'Compute: request denied or unconfirmed', 'reason': type(error).__name__}))
        sys.exit(1)
