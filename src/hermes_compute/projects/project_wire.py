"""One delta and one execution per authorized worker connection."""
import base64
import json
import os
import shutil
from pathlib import Path

from hermes_compute.network.routes import ID, NAME, SHA, decode, require
from hermes_compute.common.wire import digest, packet, send
from hermes_compute.controller import model_task
from hermes_compute.agents import project_agent
from hermes_compute.repository import repo_policy
from hermes_compute.repository import repo_scope


def pack(files):
    require(len(files) <= 128 and sum(map(len, files.values())) <= 2 << 20, 'delta too large')
    return {name: base64.b64encode(raw).decode('ascii') for name, raw in files.items()}


def unpack(encoded, allowed):
    require(type(encoded) is dict and encoded.keys() <= set(allowed) and len(encoded) <= 128, 'unapproved path')
    files = {name: base64.b64decode(raw, validate=True) for name, raw in encoded.items()}
    require(pack(files) == encoded, 'invalid delta')
    return files


def signature(data):
    return digest(json.dumps(data, sort_keys=True, separators=(',', ':')).encode())


def settings_root(settings):
    base = Path(settings['base'])
    require(base.is_absolute() and base.resolve(strict=True) == base and base.is_dir()
            and [base.stat().st_dev, base.stat().st_ino] == settings['identity'], 'storage changed')
    for key in ('System', 'Results', 'Projects', 'Workspaces', 'Cache'):
        p = base / key
        require(p.is_dir() and p.resolve(strict=True) == p, 'storage path changed')
    project_agent.runtime(settings)
    return base


def check_open(req, settings, model):
    require(set(req) == {'op', 'owner', 'attempt', 'project', 'hashes', 'snapshot', 'model'}
            and req['op'] in ('project-agent', 'project-sync', 'repo-agent') and ID.fullmatch(req['attempt']) and req['model'] == model
            and NAME.fullmatch(req['project']) and type(req['hashes']) is dict
            and 0 < len(req['hashes']) <= 128 and all(SHA.fullmatch(x) for x in req['hashes'].values())
            and req['project'] in settings['projects'], 'unapproved manifest')
    repo_scope.authorize(settings, req['project'], req['hashes'])
    from hermes_compute.projects import project_space as space
    require(space.snapshot_id(req['hashes']) == req['snapshot'], 'wrong snapshot')


def repository_run(base, req, payload, endpoint, settings, check, reader, writer):
    from hermes_compute.projects import project_space as space
    from contextlib import nullcontext
    names, mode, hashes = payload['paths'], payload['mode'], req['hashes']
    require(type(names) is list and sorted(set(names)) == names and set(names) <= hashes.keys(), 'invalid selection')
    require(mode == ('server' if not names else 'local' if len(names) == len(hashes) else 'hybrid'), 'mode mismatch')
    selected = {name: hashes[name] for name in names}
    delta = unpack(payload['delta'], selected)
    limits = repo_policy.budget(settings, base)
    repo_policy.capacity(limits)
    work_scope = space.workspace(base, req['project'], selected, delta, req['attempt'],
                                 quota=limits['quota'] - repo_policy.OVERHEAD,
                                 reserve=limits['reserve'] + repo_policy.OVERHEAD) if names else nullcontext(base/'Workspaces')
    with work_scope as work:
        require(space.manifest(space.capture(work, names)) == selected, 'workspace changed')
        check()
        report = project_agent.run(settings, base, work, names, req['attempt'], payload['task'], endpoint,
                                   repository=(payload['brief'], hashes, reader, writer))
        edits = space.changes(work, selected) if names else {}
        require(sum(map(len, edits.values())) <= 98304, 'result too large')
        report.update(mode=mode, paths=names, edits=pack(edits))
    require(not any((base/'Workspaces').iterdir()), 'workspace cleanup failed')
    return report


def serve(reader, writer, req, settings, endpoint, check):
    from hermes_compute.projects import project_space as space
    if req.get('op') == 'project-recover':
        return _recover(reader, writer, req, settings, endpoint, check)
    whole = req.get('op') == 'source-agent'
    if not whole:
        check_open(req, settings, endpoint['model'])
    base = settings_root(settings)
    project, attempt, hashes = req['project'], req['attempt'], req.get('hashes')
    require(shutil.disk_usage(base).free >= settings['reserve'] + (64 << 20), 'disk reserve')
    results = base / 'Results'
    require(not any(results.iterdir()) and not any((base / 'Workspaces').iterdir()), 'unconfirmed previous run')
    check()
    limits = repo_policy.budget(settings, base)
    space.expire(base, settings['projects'], limits['ttl'])
    limits = repo_policy.budget(settings, base)
    repo_policy.capacity(limits)
    if whole:
        from hermes_compute.repository import source_channel
        stamp = dict(attempt=attempt,snapshot=req['snapshot'])
        completed = source_channel.run_worker(reader,writer,req,settings,endpoint,base,check)
        if completed is None:
            return
        report, payload = completed
    else:
        names = space.missing(base, project, hashes)
        stamp = dict(attempt=attempt, snapshot=req['snapshot'])
        virtual = req['op'] == 'repo-agent'
        send(writer, kind='need', names=names, **stamp, **({'storage':limits} if virtual else {}))
        payload = packet(reader)
        fields = {'task', 'delta', 'attempt'} | ({'brief', 'paths', 'mode'} if virtual else set())
        require(set(payload) == fields and payload['attempt'] == attempt, 'unexpected payload')
        model_task.check_task(payload['task'])
        delta = unpack(payload['delta'], names)
        if virtual:
            require(set(delta) == set(names).intersection(payload['paths']), 'missing selected inputs')
            report = repository_run(base, req, payload, endpoint, settings, check, reader, writer)
        else:
            require(set(delta) == set(names), 'missing inputs')
            with space.workspace(base, project, hashes, delta, attempt, quota=limits['quota'] - repo_policy.OVERHEAD,
                                 reserve=limits['reserve'] + repo_policy.OVERHEAD) as work:
                require(space.manifest(space.capture(work, sorted(hashes))) == hashes, 'workspace changed')
                check()
                if req['op'] == 'project-sync':
                    report = dict(answer='synced', calls=0, events=[], model=endpoint['model'], attempt=attempt)
                else:
                    report = project_agent.run(settings, base, work, hashes, attempt, payload['task'], endpoint)
                edits = space.changes(work, hashes)
                require(sum(map(len, edits.values())) <= 98304, 'result too large')
                report.update(edits=pack(edits))
            require(not os.path.lexists(work), 'workspace cleanup failed')
    report.update(snapshot=req['snapshot'], task=digest(payload['task'].encode()))
    path = results / (attempt + '.json')
    raw = json.dumps(dict(project=project, policy=signature(settings), report=report,
                          digest=signature(report)), ensure_ascii=False).encode()
    with path.open('xb') as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    require(repo_policy.budget(settings, base)['stored'] <= limits['quota'], 'quota exhausted')
    _deliver(reader, writer, path, raw, report, stamp)


def _recover(reader, writer, req, settings, endpoint, check):
    require(set(req) == {'op', 'owner', 'attempt', 'project', 'model', 'snapshot', 'task'}
            and ID.fullmatch(req['attempt']) and SHA.fullmatch(req['snapshot']) and SHA.fullmatch(req['task'])
            and req['model'] == endpoint['model'] and req['project'] in settings['projects'], 'invalid recovery')
    check()
    base = settings_root(settings)
    path = base / 'Results' / (req['attempt'] + '.json')
    require(not any((base / 'Workspaces').iterdir()) and path.resolve(strict=True) == path
            and path.is_file() and path.stat().st_nlink == 1 and path.stat().st_size <= 1 << 20, 'unsafe result')
    raw = path.read_bytes()
    record = decode(raw)
    report = record['report']
    require(record['project'] == req['project'] and record['policy'] == signature(settings)
            and signature(report) == record['digest'] and report['calls'] > 0
            and all(report[k] == req[k] for k in ('attempt', 'snapshot', 'model', 'task')), 'foreign result')
    _deliver(reader, writer, path, raw, report, dict(attempt=req['attempt'], snapshot=req['snapshot']))


def _deliver(reader, writer, path, raw, report, stamp):
    receipt = signature(report)
    send(writer, kind='project-result', report=report, digest=receipt)
    require(packet(reader, bound=1024) == dict(kind='saved', digest=receipt, **stamp), 'no durable receipt')
    require(path.resolve(strict=True) == path and path.stat().st_nlink == 1 and path.read_bytes() == raw, 'result changed')
    path.unlink()
    require(not os.path.lexists(path), 'result cleanup failed')
    send(writer, kind='clean', digest=receipt, **stamp)
