"""One text subtask via an opted-in Worker. No file API, shell, provider credentials or retries."""

import http.client
import json
import math
import os
import re
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hermes_compute.network.routes import SHA, decode, require
from hermes_compute.common.wire import digest, packet, send

MODEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}')
LIMIT = 16 * 1024
DEFAULT_OUTPUT_TOKENS = 8192


class OutputLimit(ValueError):
    """The model stopped at its output limit. Never publish partial text."""


class Unconfirmed(ValueError):
    """A previous request may have run; another send is not safe."""


def validate(cfg):
    require(type(cfg) is dict and {'model', 'port'} <= set(cfg) <= {'model', 'port', 'max_tokens'}
            and type(cfg['model']) is str
            and MODEL.fullmatch(cfg['model']) and type(cfg['port']) is int
            and 1024 <= cfg['port'] <= 65535, 'invalid local model')
    tokens = cfg.get('max_tokens', DEFAULT_OUTPUT_TOKENS)
    require(type(tokens) is int and 1 <= tokens <= 16384, 'invalid output budget')
    return cfg


def check_task(task):
    require(type(task) is str and task.strip() and '\0' not in task and len(task.encode()) <= LIMIT,
            'invalid task text')
    require(not re.search(r'(?i)-----BEGIN [^\n]*PRIVATE KEY|\b(?:api[_-]?key|password|authorization|access_token)\s*[:=]|\bbearer\s+\S+', task),
            'do not delegate credentials')


def http_json(cfg, path, body=None):
    validate(cfg)
    timeout = 0.35 if path == '/v1/tide/stats' else 1.5
    conn = http.client.HTTPConnection('127.0.0.1', cfg['port'], timeout=timeout if body is None else 600)
    try:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        conn.request('GET' if body is None else 'POST', path, data,
                     headers={'Content-Type': 'application/json', 'Connection': 'close'})
        response = conn.getresponse()
        require(response.status == 200, 'local API refused')
        raw = response.read(262145)
        require(len(raw) <= 262144, 'response too large')
        return decode(raw)
    finally:
        conn.close()


PROBE_ERRORS = (OSError, ValueError, TypeError, KeyError, http.client.HTTPException)


def _activity(cfg):
    # A growing work counter is evidence of activity, not proof of who submitted it.
    def sample():
        stats = http_json(cfg, '/v1/tide/stats')
        n = stats['routed_weight_total']
        require(type(n) in (float, int) and 0 <= n < 1e30 and math.isfinite(n), 'bad counter')
        return n

    try:
        first = sample()
        time.sleep(0.25)
        if sample() > first:
            return True
    except PROBE_ERRORS:
        pass
    return None


def discover(cfg, *, activity=True):
    """Catalog != approval. Only query an explicitly configured local endpoint."""
    result: dict = dict(names=[], approved=False, state='unknown', busy=None)
    try:
        items = http_json(cfg, '/v1/models')['data']
        require(type(items) is list and len(items) <= 1024, 'invalid catalog')
        names = list(dict.fromkeys(x['id'] for x in items if type(x) is dict
                                    and type(x.get('id')) is str and MODEL.fullmatch(x['id'])))
        require(not items or names, 'unrecognized catalog')
        approved = cfg['model'] in names
        if approved:
            names.remove(cfg['model'])
            names.insert(0, cfg['model'])
        result.update(names=names[:8], approved=approved, state='online' if names else 'empty')
        if names and activity:
            result['busy'] = _activity(cfg)
    except ConnectionRefusedError:
        result['state'] = 'offline'
    except PROBE_ERRORS:
        pass
    return result


def available(cfg):
    return discover(cfg, activity=False)['approved']


def installed():
    """Read only known installation markers. Do not execute a discovered binary."""
    import shutil

    homes = [Path.home() / '.hermes']
    if os.name == 'nt' and os.environ.get('LOCALAPPDATA'):
        homes.append(Path(os.environ['LOCALAPPDATA']) / 'Hermes')
    exe = 'hermes.exe' if os.name == 'nt' else 'hermes'
    try:
        return any((base / 'bin' / exe).is_file() and (base / 'hermes-agent/run_agent.py').is_file()
                   for base in homes) or bool(shutil.which(exe))
    except OSError:
        return False


def answer_text(text):
    require(type(text) is str and text.strip() and '\0' not in text and len(text.encode()) <= 65536,
            'invalid answer')
    return text


def complete(cfg, text):
    check_task(text)
    validate(cfg)
    query = dict(model=cfg['model'], stream=False, max_tokens=cfg.get('max_tokens', DEFAULT_OUTPUT_TOKENS), messages=[
        dict(role='system', content='Выполни одну подзадачу. Верни ответ или предложенный код. У тебя нет доступа к файлам и инструментам. Не утверждай, что выполнил команды.'),
        dict(role='user', content=text),
    ])
    result = http_json(cfg, '/v1/chat/completions', query)
    require(result.get('model', cfg['model']) == cfg['model'], 'unexpected model')
    choice, = result['choices']
    message = choice['message']
    if choice.get('finish_reason') == 'length':
        raise OutputLimit('model_output_limit')
    require(choice.get('finish_reason') == 'stop' and not message.get('tool_calls')
            and not message.get('function_call') and message.get('role', 'assistant') == 'assistant', 'not plain text')
    return answer_text(message['content'])


def ask(dev, route, model, text, before_send):
    from hermes_compute.controller import compute

    verified = None
    try:
        with compute.connect(dev, route, time.monotonic() + 310) as (writer, reader, _):
            send(writer, op='model-task', owner=dev['owner'], model=model)
            ready = packet(reader, bound=1024)
            if ready != dict(kind='model-ready', model=model):
                raise AdmissionDenied('model_handshake_failed')
            before_send()
            send(writer, task=text)
            reply = packet(reader, bound=512 * 1024)
            if reply.get('kind') == 'model-error':
                require(reply == dict(kind='model-error', model=model, request=digest(text.encode()),
                                      reason='model_output_limit'), 'wrong model receipt')
                raise OutputLimit('model_output_limit')
            require(reply.get('kind') == 'model-answer', 'unconfirmed model response')
            answer = answer_text(reply['answer'])
            require(reply == dict(kind='model-answer', model=model, request=digest(text.encode()),
                                  answer=answer, sha256=digest(answer.encode())), 'wrong model receipt')
            verified = answer
    except (OSError, EOFError, ValueError, subprocess.TimeoutExpired):
        # A connection close error cannot invalidate an already verified full text frame.
        if verified is None:
            raise
    return verified


def binding(dev):
    # Runtime limits are enforced at admission, not part of the trusted endpoint.
    from hermes_compute.controller import fleet
    from hermes_compute.common import profiles

    identity = {k: v for k, v in dev.items() if k not in ('control', 'profile')}
    policy = profiles.validate(dev.get('profile', {}))
    for field in ('holds', 'cpu_max', 'gpu_max', 'ram_min_mib', 'route_costs'):
        policy.pop(field, None)
    policy.update(protect_game=False, protect_model=False)
    if policy != profiles.validate({}):
        identity['profile'] = policy
    return fleet.revision(identity)


def matches_binding(dev, expected):
    from hermes_compute.controller import fleet
    # Existing full-profile pins remain valid only for the exact originally approved profile.
    return binding(dev) == expected or fleet.revision({k: v for k, v in dev.items() if k != 'control'}) == expected


class AdmissionDenied(ValueError):
    """A known policy rejection, not a transport failure."""


def permitted(root, registry, origin, *, with_revision=False):
    from hermes_compute.controller import compute
    from hermes_compute.controller import fleet
    from hermes_compute.controller import owner_access
    from hermes_compute.common import profiles

    grant = decode(fleet._read(root / 'model-share.json', private=True))
    require(set(grant) == {'device', 'revision', 'model', 'origins'}
            and type(origin) is str and SHA.fullmatch(origin)
            and type(grant['origins']) is list and MODEL.fullmatch(grant['model']), 'invalid model grant')
    if origin not in grant['origins'] and not owner_access.allowed(root, origin, 'model'):
        raise AdmissionDenied('operation_not_allowed_for_chat')
    dev = registry.get(grant['device'])
    if dev is None or not matches_binding(dev, grant['revision']):
        raise AdmissionDenied('model_grant_changed')
    if (compute.device_state(dev) != 'active'
            or profiles.permissions(dev.get('profile', {})).get('compute') is not True
            or any(r.get('local') for r in dev['routes'])):
        raise AdmissionDenied('model_device_disabled')
    if with_revision:
        return dev, grant['model'], grant['revision']
    return dev, grant['model']


def running(root, key):
    import fcntl

    path = root / 'model-jobs' / (key + '.lock')
    if not path.exists():
        return False
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as fd:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


class SlotBusy(ValueError):
    """Admission failed before sending a task. Never wrap transport errors in this type."""


def acquire(stack, root, dev, registry):
    from hermes_compute.controller import dispatch as d
    if dev['id'] in d.reserved_devices(root, registry):
        raise SlotBusy('reserved device')
    try:
        d._take_slots(stack, root, d._host_group(d._host_keys(dev), registry))
    except BlockingIOError as exc:
        raise SlotBusy('busy host') from exc


def _check_unresolved(folder, origin, model, task):
    from hermes_compute.controller import fleet

    # A previous binding is evidence against replay, never authorization to read an answer.
    for path in folder.glob('*.json'):
        row = decode(fleet._read(path, private=True))
        if row.get('status') not in ('unknown', 'pending') or row.get('model') != model:
            continue
        revision = row.get('revision')
        if revision and digest(json.dumps([origin, revision, model, task]).encode()) == path.stem:
            raise Unconfirmed('outcome_unconfirmed')


def delegate(root, origin, task):
    from hermes_compute.controller import dispatch as d
    import fcntl
    from hermes_compute.controller import fleet
    from hermes_compute.platform import meters
    from hermes_compute.common import profiles

    check_task(task)
    with ExitStack() as stack:
        with fleet.transaction(root) as cfg:
            registry = d.devices(cfg)
            dev, model, revision = permitted(root, registry, origin, with_revision=True)
            key = dev['id']
            signature = digest(json.dumps([origin, revision, model, task]).encode())
            folder = root / 'model-jobs'
            folder.mkdir(mode=0o700, exist_ok=True)
            path = d.private(folder) / (signature + '.json')
            if os.path.lexists(path):
                saved = decode(fleet._read(path, private=True))
                if saved == dict(id=signature, device=key, model=model, revision=revision,
                                 status='failed', reason='model_output_limit'):
                    raise OutputLimit('model_output_limit')
                if saved.get('status') in ('pending', 'unknown'):
                    raise Unconfirmed('outcome_unconfirmed')
                require(saved.get('id') == signature and saved.get('status') == 'done'
                        and saved.get('model') == model and saved.get('device') == key
                        and digest(answer_text(saved['answer']).encode()) == saved['sha256'], 'unconfirmed, no retry')
                return saved
            _check_unresolved(folder, origin, model, task)
            acquire(stack, root, dev, registry)
        samples, _ = d.compute.probe_workers({key: dev}, deadline=time.monotonic() + 8, inventory=True)
        row = samples.get(key)
        if row is None:
            raise AdmissionDenied('model_probe_failed')
        if row and (row.get('attempts') or row.get('model_inventory', {}).get('busy') is True):
            raise SlotBusy('busy model')
        require(row and row.get('local_model') == dict(name=model, available=True)
                and row.get('model_inventory', {}).get('busy') is not True
                and not (row['attempts'] or row['reasons'] or row['connection']['blocked']
                         or meters.reasons(row['resources']) or profiles.reasons(dev.get('profile', {}), row['resources'])),
                'unavailable or busy')
        route = row['connection']['route']
        receipt = dict(id=signature, device=key, model=model, status='pending', revision=revision)
        published = None

        def before_send():
            nonlocal published
            with fleet.transaction(root) as current:
                live = d.devices(current)
                require(permitted(root, live, origin, with_revision=True) == (dev, model, revision)
                        and key not in d.reserved_devices(root, live)
                        and d.compute.available_route(dev) == route, 'changed before send')
                flag = os.open(folder / (key + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                stack.callback(os.close, flag)
                try:
                    fcntl.flock(flag, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise SlotBusy('busy model') from exc
                fleet._publish(path, None, receipt)
                raw = fleet._read(path, private=True)
                require(decode(raw) == receipt, 'changed receipt')
                published = raw

        try:
            answer = answer_text(ask(dev, route, model, task, before_send))
            with fleet.transaction(root) as current:
                # A revocation after sending must never look like a pre-send refusal.
                try:
                    require(permitted(root, d.devices(current), origin, with_revision=True) == (dev, model, revision), 'revoked')
                except AdmissionDenied as exc:
                    raise ValueError('revoked') from exc
                require(published is not None, 'missing send marker')
                result = dict(id=signature, device=key, model=model, status='done', answer=answer,
                              sha256=digest(answer.encode()))
                fleet._publish(path, published, result)
                return result
        except Exception as exc:
            # The per-device lock is still held. Only replace our exact pending marker.
            if published is None and isinstance(exc, (EOFError, OSError)):
                raise AdmissionDenied('model_handshake_failed') from exc
            if published is not None and fleet._read(path, private=True) == published:
                limited = isinstance(exc, OutputLimit)
                fleet._publish(path, published, dict(receipt, status='failed' if limited else 'unknown',
                               reason='model_output_limit' if limited else 'outcome_unconfirmed'))
            raise


if __name__ == '__main__':
    try:
        request = decode(sys.stdin.buffer.read(120000))
        require(set(request) == {'origin', 'task'} and len(sys.argv) == 2, 'invalid envelope')
        print(json.dumps(delegate(Path(sys.argv[1]), **request), ensure_ascii=False))
    except (AdmissionDenied, OutputLimit, Unconfirmed) as exc:
        print(json.dumps({'denied': str(exc)}))
        sys.exit(1)
    except (EOFError, OSError):
        print(json.dumps({'denied': 'outcome_unconfirmed'}))
        sys.exit(1)
    except SlotBusy:
        print(json.dumps({'denied': 'model_busy'}))
        sys.exit(1)
    except Exception:
        print(json.dumps({'error': 'not confirmed'}))
        sys.exit(1)
