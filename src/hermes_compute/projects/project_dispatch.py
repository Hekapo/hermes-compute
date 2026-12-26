"""Owner-registered project slices. The initiating machine alone can accept a change."""
import difflib
import json
import fcntl
import os
import secrets
import statistics
import time
from contextlib import ExitStack
from pathlib import Path

from hermes_compute.controller import compute
from hermes_compute.controller import dispatch as d
from hermes_compute.controller import fleet
from hermes_compute.platform import meters
from hermes_compute.controller import model_task
from hermes_compute.common import profiles
from hermes_compute.projects import project_wire as wire
from hermes_compute.repository import repo_scope
from hermes_compute.repository import source_tree
from hermes_compute.network.routes import decode, require
from hermes_compute.common.wire import digest, worker_reply, send


def policy(root):
    path = root / 'collaboration.json'
    return decode(fleet._read(path, private=True)) if os.path.lexists(path) else {}


def projects(root, origin, project='', prefix='', offset=0):
    require(type(prefix) is str and len(prefix)<=1024 and type(offset) is int and offset>=0
            and (project or not (prefix or offset)), 'invalid project cursor')
    dev, model = model_task.permitted(root, d.devices(d.load(root / 'devices.json')), origin)
    results = []
    for name, rule in policy(root).items():
        if ((project and name != project) or not d.RECIPE.fullmatch(name) or rule['model'] != model
                or not model_task.matches_binding(dev, rule['devices'].get(dev['id']))):
            continue
        row = dict(project=name, files=rule['include'])
        if 'repository' in rule:
            row.update(reference=rule.get('reference', []), repository=True)
        if 'source_tree' in rule:
            row.update(source_tree=source_tree.validate(rule['source_tree']),full_list=False,workspaces=['auto','server','local'])
            if project:
                source(rule)
                idx=source_tree.Index(rule)
                names=sorted(n for n in idx.editable if n.startswith(prefix))
                chunk=names[offset:offset+256]
                row.update(files=chunk,source_count=len(idx.hashes),source_bytes=idx.size,matched=len(names),
                           full_list=offset==0 and len(chunk)==len(names),
                           next_offset=offset+len(chunk) if offset+len(chunk)<len(names) else None)
        elif 'directories' in rule:
            row.update(directories=repo_scope.validate(rule['directories']), full_list=bool(project))
            if project:
                row['files'] = repo_scope.expand(rule)['include']
        results.append(row)
    return dict(projects=results)


def source(rule):
    base = Path(rule['root'])
    require(base.is_absolute() and base.resolve(strict=True) == base and base.is_dir()
            and [base.stat().st_dev, base.stat().st_ino] == rule['identity'], 'root changed')
    return base


def permission(root, job):
    rule = repo_scope.expand(policy(root)[job['project']])
    require(wire.signature(rule) == job['revision'] and rule['model'] == job['grant'][2]
            and rule['devices'].get(job['grant'][0]) == job['grant'][1], 'changed project grant')
    return rule


def prepare(root, origin, project, *, focus=None):
    from hermes_compute.projects import project_space as space
    require(any(x['project'] == project for x in projects(root, origin)['projects']), 'unapproved project')
    rule = repo_scope.expand(policy(root)[project])
    if 'source_tree' in rule:
        source(rule)
        idx=source_tree.Index(rule)
        require(set(focus or ())<=idx.editable,'focus not approved')
        return dict(snapshot=idx.snapshot,revision=wire.signature(rule),base_commit=idx.revision,
                    source_count=len(idx.hashes),source_bytes=idx.size)
    raw = space.capture(source(rule), rule['include'])
    hashes = space.manifest(raw)
    metadata = {}
    if 'repository' in rule:
        from hermes_compute.repository import repo_context
        metadata = repo_context.describe(rule)
    return dict(hashes=hashes, snapshot=space.snapshot_id(hashes), revision=wire.signature(rule), **metadata)


def select(devices, samples, model, history):
    eligible = {}
    for key, dev in devices.items():
        sample = samples.get(key)
        if not sample:
            continue
        if 'project_storage' in sample:
            from hermes_compute.repository import repo_policy
            try:
                repo_policy.capacity(sample['project_storage'])
            except (TypeError, KeyError, ValueError):
                continue
        metrics = sample['resources']
        inventory = sample.get('model_inventory', {})
        if (sample['attempts'] or sample['reasons'] or sample['connection']['blocked']
                or sample.get('project_agent') is not True or inventory.get('busy') is True
                or inventory.get('approved') is not True or sample.get('local_model') != dict(name=model, available=True)
                or meters.reasons(metrics) or profiles.reasons(dev.get('profile', {}), metrics)
                or not metrics.get('disk_free') or metrics['disk_free'] - sample['reserve'] < 64 << 20):
            continue
        cpu, gpu = metrics.get('cpu_pct'), metrics.get('gpu_pct')
        if any(type(n) not in (int, float) or not 0 <= n <= 100 for n in (cpu, gpu)):
            continue
        eligible[key] = (max(cpu, gpu), -metrics['ram_free'], sample['connection']['connect_ms'], key)
    if not eligible:
        return None
    if all(history.get(key) for key in eligible):
        return min(eligible, key=lambda k: (statistics.median(history[k][:5]), eligible[k]))
    return min(eligible, key=eligible.__getitem__)


def measured(root, job, devices, samples):
    from hermes_compute.controller.compute_jobs import folder
    history = {}
    recent = sorted(folder(root).glob('*.json'), key=lambda p: p.stat().st_mtime_ns, reverse=True)[:40]
    for path in recent:
        try:
            item = decode(fleet._read(path, private=True))
            if item['status'] not in ('done', 'applied') or item.get('revision') != job['revision']:
                continue
            out = item['output']
            key = out['device']
            if (wire.signature([item['job'], out]) != item['digest'] or key not in devices or not out['clean']
                    or out['route'] != samples[key]['connection']['route'] or not compute.valid_duration(out['elapsed_ms'])):
                continue
            history.setdefault(key, []).append(out['elapsed_ms'])
        except (ValueError, KeyError, TypeError, OSError):
            continue
    return history


def eligible_devices(root, job, registry):
    rule = permission(root, job)
    reserved = d.reserved_devices(root, registry)
    return {k: dev for k, dev in registry.items() if k not in reserved
            and model_task.matches_binding(dev, rule['devices'].get(k)) and compute.device_state(dev) == 'active'
            and not any(route.get('local') for route in dev['routes'])
            and profiles.permissions(dev.get('profile', {})).get('compute') is True}


def exchange(writer, reader, guard, view, rule, job, files, dev, stamp, link):
    from hermes_compute.projects import project_space as space
    from hermes_compute.repository import repo_context
    from hermes_compute.repository import repo_policy
    model = job['grant'][2]
    guard()
    send(writer, op='repo-agent', owner=dev['owner'], project=job['project'], model=model, hashes=job['hashes'], **stamp)
    need = worker_reply(reader, bound=262144)
    names = need['names']
    require(type(names) is list and sorted(set(names)) == names and set(names) <= files.keys()
            and need == dict(kind='need', names=names, storage=need['storage'], **stamp), 'foreign delta request')
    choice = repo_policy.choose({n:len(raw) for n, raw in files.items()}, need['storage'], job['task'],
                                focus=job.get('focus', []), cached=files.keys()-set(names), link=link,
                                directory='directories' in rule)
    selected = choice['paths']
    changed = sorted(set(names).intersection(selected))
    rpc = repo_context.Context(view, rule, job, selected)
    require(space.manifest(space.capture(source(rule), rule['include'])) == job['hashes']
            and repo_context.describe(rule) == {k:job[k] for k in ('base_commit','references')}, 'stale version')
    guard()
    send(writer, attempt=stamp['attempt'], delta=wire.pack({k:files[k] for k in changed}), task=job['task'],
         mode=choice['mode'], paths=selected, brief=rpc.brief())
    receipt = rpc.receive(reader, writer, guard, stamp['attempt'])
    report = receipt['report']
    require(receipt.get('digest') == wire.signature(report) and report['mode'] == choice['mode']
            and report['paths'] == selected and report['attempt'] == stamp['attempt']
            and report['snapshot'] == stamp['snapshot'] and report['task'] == digest(job['task'].encode())
            and report['model'] == model, 'mismatched repository reply')
    updates = wire.unpack(report['edits'], selected)
    if updates:
        space.apply(view, job['hashes'], updates)
    return receipt, changed, dict(mode=choice['mode'], reason=choice['reason'], paths=selected,
                                  branch='compute/'+stamp['attempt'], base_commit=job['base_commit'],
                                  query_bytes=rpc.sent, queries=rpc.records)


def _events(events, job):
    if type(events) is not list or not 0 < len(events) <= (512 if job.get('source_count') else 64):
        return False
    for action, path in events:
        if action in ('read', 'history') and (path in job['hashes'] or path in job.get('references', {})):  # approved only
            continue
        if action in ('edit', 'prefetch') and path in job['hashes']:
            continue
        if action in ('context','search','symbols','tree') and path == '':
            continue
        if action == 'ask' and path in ('needs_files','needs_context','needs_decision'):
            continue
        return False
    return True


def _checkpoint(path, handoff, data):
    proof = dict(handoff=handoff, data=data, digest=wire.signature([handoff, data]))
    compute.durable(path, json.dumps(proof, ensure_ascii=False).encode())


def recover(root, job):
    """Read an existing report only. Never run the agent or authorize applying recovered edits."""
    from hermes_compute.controller import compute_jobs as jobs
    base = jobs.folder(root) / job['job']
    handoff = decode(fleet._read(base.with_suffix('.handoff'), private=True))
    key, route = handoff['device'], handoff['route']
    if job['status'] == 'running' and model_task.running(root, key):
        raise ValueError('active attempt')
    stamp = dict(attempt=handoff['attempt'], snapshot=job['snapshot'])
    require(handoff['job'] == job['job'] and handoff['snapshot'] == job['snapshot']
            and handoff['task'] == digest(job['task'].encode()), 'different handoff')
    path, cleaned = base.with_suffix('.receipt'), base.with_suffix('.clean')
    data = None
    if os.path.lexists(path):
        saved = decode(fleet._read(path, private=True))
        data = saved['data']
        require(saved['handoff'] == handoff and wire.signature([handoff, data]) == saved['digest'], 'bad checkpoint')
    if not os.path.lexists(cleaned):
        try:
            with ExitStack() as stack:
                with fleet.transaction(root) as cfg:
                    registry = d.devices(cfg)
                    dev = eligible_devices(root, job, registry)[key]
                    require(compute.available_route(dev) == route and not model_task.running(root, key), 'not idle')
                    model_task.acquire(stack, root, dev, registry)
                with compute.connect(dev, route, time.monotonic() + 10) as (writer, reader, _):
                    jobs.permission(root, job)
                    send(writer, op='project-recover', owner=dev['owner'], project=job['project'],
                         model=job['grant'][2], task=handoff['task'], **stamp)
                    frame = worker_reply(reader, bound=524288)
                    report = frame['report']
                    sig = wire.signature(report)
                    require(frame == dict(kind='project-result', digest=sig, report=report)
                            and all(report[k] == handoff[k] for k in ('attempt', 'snapshot', 'task'))
                            and report['model'] == job['grant'][2] and type(report['calls']) is int
                            and 1 <= report['calls'] <= 32 and not report.get('question'), 'wrong report')
                    model_task.answer_text(report['answer'])
                    require(eligible_devices(root, job, d.devices(d.load(root / 'devices.json'))).get(key) == dev,
                            'changed executor')
                    jobs.permission(root, job)
                    if data is None:
                        recovered = dict(answer=report['answer'], model=report['model'], device=key,
                                         receipt=sig, report=report, **stamp)
                        _checkpoint(path, handoff, recovered)
                        data = recovered
                    require(data['receipt'] == sig, 'different report')
                    send(writer, kind='saved', digest=sig, **stamp)
                    proof = worker_reply(reader, bound=1024)
                    require(proof == dict(kind='clean', digest=sig, **stamp), 'unconfirmed cleanup')
                    compute.save(cleaned, proof)
        except (OSError, EOFError, KeyError, ValueError):
            if data is None or not path.exists():
                raise
    if data is None:
        raise ValueError('missing receipt')
    require(data['device'] == key and data['model'] == job['grant'][2]
            and not data.get('question') and all(data[k] == stamp[k] for k in stamp), 'wrong receipt')
    clean = os.path.lexists(cleaned) and decode(fleet._read(cleaned, private=True)) == dict(
        kind='clean', digest=data['receipt'], **stamp)
    return dict(answer=model_task.answer_text(data['answer']), device=key, model=data['model'], clean=clean)


def execute(root, job, *, sync_device=None):
    from hermes_compute.controller.compute_jobs import permission as validate, folder
    from hermes_compute.projects import project_space as space
    model = job['grant'][2]
    with fleet.transaction(root) as cfg:
        registry = d.devices(cfg)
        candidates = eligible_devices(root, job, registry)
        if sync_device is not None:
            candidates = {sync_device: candidates[sync_device]}
        if not candidates and job['grant'][0] in d.reserved_devices(root, registry):
            raise model_task.SlotBusy('reserved host')
        require(candidates, 'no permitted device')
    rows, _ = compute.probe_workers(candidates, deadline=time.monotonic() + 10, inventory=True)
    if job.get('base_commit') and not sync_device:
        rows = {k:v for k,v in rows.items() if v.get('repo_protocol') == 1}
    whole='source_count' in job
    if whole:
        rows={k:v for k,v in rows.items() if v.get('source_protocol')==1}
    history = measured(root, job, candidates, rows)
    key = select(candidates, rows, model, history)
    if not key:
        raise model_task.SlotBusy('no idle device')
    dev, route = candidates[key], rows[key]['connection']['route']
    attempt = secrets.token_hex(16)
    stamp = dict(attempt=attempt, snapshot=job['snapshot'])
    with ExitStack() as stack:
        def guard(acquire=False):
            with fleet.transaction(root) as current:
                registry = d.devices(current)
                if acquire and key in d.reserved_devices(root, registry):
                    raise model_task.SlotBusy('reserved during probe')
                require(eligible_devices(root, job, registry).get(key) == dev
                        and compute.available_route(dev) == route, 'changed executor')
                rule = validate(root, job)
                if acquire:
                    model_task.acquire(stack, root, dev, registry)
                return rule

        rule = guard(True)
        marker = root / 'model-jobs'
        marker.mkdir(mode=0o700, exist_ok=True)
        flag = os.open(d.private(marker) / (key + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        stack.callback(os.close, flag)
        try:
            fcntl.flock(flag, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise model_task.SlotBusy('busy model') from exc
        if whole:
            from hermes_compute.repository import source_channel
            source(rule)
            files=source_tree.Index(rule)
            files.verify(job)
        else:
            files = space.capture(source(rule), rule['include'])
            require(space.manifest(files) == job['hashes'], 'input changed before dispatch')
        virtual = bool(job.get('base_commit') and not sync_device)
        details = {}
        view = None
        if virtual:
            from hermes_compute.repository import repo_view
            spec=dict(rule,include=sorted(files.hashes)) if whole else rule
            view = stack.enter_context(repo_view.attempt(root, spec, attempt, files, job['base_commit']))
        if not sync_device:
            base = folder(root) / job['job']
            handoff = dict(job=job['job'], device=key, route=route, task=digest(job['task'].encode()), **stamp)
            compute.save(base.with_suffix('.handoff'), handoff)
        with compute.connect(dev, route, time.monotonic() + (900 if whole else 20 if sync_device else 205)) as (writer, reader, _):
            if whole:
                receipt,names,details=source_channel.controller(writer,reader,guard,view,rule,job,files,dev,stamp)
            elif virtual:
                receipt, names, details = exchange(writer, reader, guard, view, rule, job, files, dev, stamp,
                                                   d.saved_link(root, dev, route))
            else:
                guard()
                send(writer, op='project-sync' if sync_device else 'project-agent', owner=dev['owner'], project=job['project'], model=model,
                     hashes=job['hashes'], **stamp)
                need = worker_reply(reader, bound=65536)
                names = need['names']
                require(type(names) is list and len(set(names)) == len(names) and set(names) <= files.keys()
                        and need == dict(kind='need', names=names, **stamp), 'foreign delta request')
                guard()
                require(space.manifest(space.capture(source(rule), rule['include'])) == job['hashes'], 'stale version')
                send(writer, attempt=attempt, delta=wire.pack({k: files[k] for k in names}), task=job['task'])
                receipt = worker_reply(reader, bound=524288)
                require(receipt.get('kind') == 'project-result' and type(receipt.get('report')) is dict,
                        'invalid project response')
            report = receipt['report']
            sig = wire.signature(report)
            require(receipt == dict(kind='project-result', digest=sig, report=report)
                    and report['model'] == model and report['attempt'] == attempt and report['snapshot'] == job['snapshot']
                    and report['task'] == digest(job['task'].encode()) and type(report['calls']) is int, 'wrong project receipt')
            if sync_device:
                require(report['calls'] == 0 and not report['events'] and not report['edits'], 'not a sync')
                proof = dict(device=key, snapshot=stamp['snapshot'], changed=len(names), digest=sig, attempt=attempt)
                target = folder(root) / ('sync-' + job['project'] + '.receipt')
                fleet._publish(target, fleet._read(target, private=True) if target.exists() else None, proof)
                send(writer, kind='saved', digest=sig, **stamp)
                require(worker_reply(reader, bound=1024) == dict(kind='clean', digest=sig, **stamp), 'unconfirmed sync')
                return proof
            require(1 <= report['calls'] <= (32 if whole else 10), 'no agent run')
            events = report['events']
            if whole:
                edits=source_tree.replay(files,report['edits'])
                stored=report['edits']
                event_job=dict(hashes=files.editable,references=files.refs,source_count=len(files.hashes))
                original=files.get
                transferred=sum(files.sizes[n] for n in names)
            else:
                edits = space.changes(view, job['hashes']) if view else wire.unpack(report['edits'], files)
                require(sum(map(len, edits.values())) <= 98304,'result size')
                stored=wire.pack(edits)
                event_job=job
                original=files.__getitem__
                transferred=sum(len(files[n]) for n in names)
            require(_events(events,event_job)
                    and all(name in details.get('paths',[]) for action,name in events if action == 'prefetch')
                    and edits.keys() <= {name for action, name in events if action == 'edit'}, 'unverified edits')
            diff = ''.join(''.join(difflib.unified_diff(original(n).decode().splitlines(True), edits[n].decode().splitlines(True),
                                                       fromfile='a/'+n, tofile='b/'+n)) for n in sorted(edits))
            require(len(diff.encode()) <= 131072, 'diff too large')
            data = dict(answer=model_task.answer_text(report['answer']), events=events, calls=report['calls'],
                        edits=stored, diff=diff, device=key, model=model, route=route,
                        question=report.get('question'), **details,
                        transferred=transferred, changed_inputs=len(names),
                        history_samples=len(history.get(key, [])[:5]), receipt=sig, **stamp)
            _checkpoint(base.with_suffix('.receipt'), handoff, data)
            send(writer, kind='saved', digest=sig, **stamp)
            proof = worker_reply(reader, bound=1024)
            require(proof == dict(kind='clean', digest=sig, **stamp), 'cleanup not confirmed')
            compute.save(base.with_suffix('.clean'), proof)
        if not whole and 'directories' not in rule and (not virtual or details['mode'] == 'local'):
            activate(root, job['project'], rule, job['origin'], key)
        return dict(data, clean=True)


def _stamp(rule):
    base = source(rule)
    result = []
    for name in rule['include']:
        path = base / name
        require(path.is_relative_to(base) and path.resolve(strict=True) == path, 'unsafe watch path')
        info = path.stat()
        result.append((name, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return wire.signature(result)


def activate(root, project, rule, origin, device):
    from hermes_compute.controller.compute_jobs import folder
    target = folder(root) / ('active-' + project + '.watch')
    state = dict(origin=origin, device=device, revision=wire.signature(rule), since=time.time(), stamp=_stamp(rule))
    fleet._publish(target, fleet._read(target, private=True) if target.exists() else None, state)


def sync_latest(root, name, state):
    from hermes_compute.controller.compute_jobs import grant
    origin = state['origin']
    job = dict(origin=origin, grant=grant(root, origin), project=name, task='sync', **prepare(root, origin, name))
    require(job['revision'] == state['revision'], 'project changed')
    return execute(root, job, sync_device=state['device'])


class IdleSync:
    """Coalesce active-project changes; never wake a model to warm a cache."""
    def __init__(self, root):
        self.root, self.next, self.pending = root, 0, {}

    def tick(self, now):
        if now < self.next:
            return
        self.next = now + 30
        try:
            if not (self.root / 'collaboration.json').exists():
                return
            from hermes_compute.controller.compute_jobs import folder
            for name, rule in policy(self.root).items():
                require(d.RECIPE.fullmatch(name), 'unknown project')
                if 'directories' in rule or 'source_tree' in rule:
                    continue  # On demand only; no bulk background sync of source trees.
                target = folder(self.root) / ('active-' + name + '.watch')
                if not target.exists():
                    continue
                raw = fleet._read(target, private=True)
                record = decode(raw)
                if record['revision'] != wire.signature(rule) or not 0 <= time.time() - record['since'] < 3600:
                    continue
                stamp = _stamp(rule)
                if stamp == record['stamp']:
                    self.pending.pop(name, None)
                elif stamp != self.pending.get(name):
                    self.pending[name] = stamp
                else:
                    if sync_latest(self.root, name, record):
                        fleet._publish(target, raw, dict(record, stamp=stamp))
                    break
        except Exception as exc:
            self.next = now + 120
            d.compute_log.record(self.root, 'idle_sync', exc)


def merge(root, job):
    from hermes_compute.projects import project_space as space
    from hermes_compute.controller.compute_jobs import permission as validate
    with fleet.transaction(root):
        rule = validate(root, job)
        if 'source_tree' in rule:
            require(job['output']['clean'] and job.get('source_count'),'missing source proof')
            source(rule)
            return source_tree.apply(rule,job,job['output']['edits'])
        files = wire.unpack(job['output']['edits'], rule['include'])
        require(files and job['output']['clean'], 'nothing to apply')
        for path, data in files.items():
            if path.endswith('.py'):
                compile(data, path, 'exec')
        base = source(rule)
        if 'base_commit' in job:
            from hermes_compute.repository import repo_context
            require(repo_context.describe(rule) == {k:job[k] for k in ('base_commit','references')}
                    and space.manifest(space.capture(base, rule['include'])) == job['hashes'], 'snapshot conflict')
        space.apply(base, job['hashes'], files)
        require(space.capture(base, sorted(files)) == files, 'merge verification failed')
