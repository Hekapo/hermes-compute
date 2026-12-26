"""Worker entry point, run as `python -ISB worker.pyz` locally or by SSH."""

import argparse
import contextlib
import json
import os
import platform
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

from hermes_compute.platform import android
from hermes_compute.worker import tasks
from hermes_compute.network.routes import ID, NAME, PROTOCOL, SHA, decode, require
from hermes_compute.common.wire import (
    LINK_BYTES, LINK_HEADER_LIMIT, LINK_TIMEOUT, LINK_VERSION, LOG_LIMIT, RESULT_LIMIT,
    digest, link_recv_payload, link_send_payload, packet, read_blob, send,
)

ROOT = Path(sys.argv[0]).absolute().parent
POLICY = ROOT / "policy.json"
IN, OUT = sys.stdin.buffer, sys.stdout.buffer
MIB = 1024**2


def user():
    if os.name == "nt":
        return os.getlogin()
    import pwd

    return pwd.getpwuid(os.getuid()).pw_name


def identity():
    return dict(host=socket.gethostname(), user=user(), os=platform.system().lower())


def process_start():
    if sys.platform == "linux":
        return int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])
    import ctypes as c

    k = c.WinDLL("kernel32", use_last_error=True)
    stamps = (c.c_uint64 * 4)()
    if not k.GetProcessTimes(c.c_void_p(-1), *(c.byref(stamps, i * 8) for i in range(4))):
        raise c.WinError(c.get_last_error())
    return stamps[0]


def boot():
    if sys.platform == "linux":
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    import ctypes

    tick = ctypes.windll.kernel32.GetTickCount64
    tick.restype = ctypes.c_ulonglong
    # Uptime is monotonic. Only a strictly shorter uptime proves a restart here.
    return tick()


def restarted(previous):
    current = boot()
    if sys.platform == "linux":
        return type(previous) is str and current != previous
    return type(previous) is int and current < previous


def atomic(path, obj):
    tmp = path.with_name("." + path.name + "." + secrets.token_hex(6))
    with tmp.open("x", encoding="utf-8") as f:
        json.dump(obj, f, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def regular(path, maximum):
    require(
        path.is_file()
        and path.resolve() == path
        and path.stat().st_nlink == 1
        and path.stat().st_size <= maximum,
        "unsafe file",
    )
    with path.open("rb") as f:
        data = f.read(maximum + 1)
    require(len(data) <= maximum, "too large")
    return data


def store_for(policy):
    from hermes_compute.worker.storage import Store

    return Store(
        ROOT / "data",
        policy["owner"],
        policy["limit"],
        policy["reserve"],
        policy["ttl"],
        policy["cache_bytes"],
    )


def init(args):
    parser = argparse.ArgumentParser(
        description="Initialize an empty dedicated directory containing only worker.pyz"
    )
    for key, default in [
        ("limit-mib", 1024),
        ("reserve-mib", 1024),
        ("cache-mib", 0),
        ("ttl", 3600),
        ("timeout", 120),
        ("max-cpu", 80),
    ]:
        parser.add_argument("--" + key, type=int, default=default)
    parser.add_argument("--operations", default="pycheck")
    parser.add_argument("--jdk", default="")
    parser.add_argument("--require-ac", action="store_true")
    parser.add_argument(
        "--windows-snapshot",
        default="",
        help="Owner-approved snapshot SHA-256; Windows is probe-only without it",
    )
    parser.add_argument("--android-config", type=Path)
    cfg = parser.parse_args(args)
    require(
        not cfg.windows_snapshot or (sys.platform == "win32" and SHA.fullmatch(cfg.windows_snapshot)),
        "invalid Windows snapshot pin",
    )
    ops = cfg.operations.split(",")
    require(
        ops and set(ops) <= set(tasks.OPERATIONS) and len(ops) == len(set(ops)), "invalid operations"
    )
    require(sys.platform == "linux" or "py-test" not in ops, "py-test requires Linux")
    require(
        8 <= cfg.limit_mib <= 1048576 and 0 <= cfg.cache_mib < cfg.limit_mib and cfg.reserve_mib >= 1,
        "disk settings",
    )
    require(10 <= cfg.ttl <= 604800 and 1 <= cfg.timeout <= 3600, "duration")
    require(10 <= cfg.max_cpu <= 101, "max-cpu")
    if "java" in ops:
        require(Path(cfg.jdk).is_absolute() and Path(cfg.jdk).is_dir(), "absolute JDK path required")
    require({x.name for x in ROOT.iterdir()} == {"worker.pyz"}, "dedicated empty directory required")
    settings = None
    if android.OP in ops:
        require(
            sys.platform == "win32" and cfg.windows_snapshot and cfg.android_config is not None,
            "approve Android on Windows",
        )
        require(
            ROOT.parent == Path(ROOT.anchor)
            and len(str(ROOT)) <= 34
            and cfg.limit_mib >= 6144
            and cfg.reserve_mib >= 1024
            and cfg.timeout >= 180,
            "short dedicated root, quota, reserve or time insufficient",
        )
        raw = (
            IN.read(16385)
            if cfg.android_config == Path("-")
            else regular(cfg.android_config.absolute(), 16384)
        )
        require(len(raw) <= 16384, "Android configuration too large")
        settings = android.config(decode(raw))
        android.check_tools(settings, ROOT)
    else:
        require(cfg.android_config is None, "unrequested Android configuration")
    profile = dict(
        android=settings,
        **identity(),
        owner=secrets.token_hex(16),
        limit=cfg.limit_mib * MIB,
        reserve=cfg.reserve_mib * MIB,
        cache_bytes=cfg.cache_mib * MIB,
        ttl=cfg.ttl,
        timeout=cfg.timeout,
        operations=ops,
        jdk=cfg.jdk,
        require_ac=cfg.require_ac,
        max_cpu=cfg.max_cpu,
        windows_snapshot=cfg.windows_snapshot,
    )
    store = store_for(profile)
    store.init()
    store.check()
    with (ROOT / "worker.lock").open("xb") as f:
        f.write(b"0")
    atomic(POLICY, profile)
    device = dict(
        **identity(),
        owner=profile["owner"],
        id="builder",
        python=sys.executable,
        root=str(ROOT),
        routes=[dict(name="local", local=True)],
    )
    if settings is not None and settings["apk_sha256"] is None:
        # Loud signal: this worker accepts any sane APK until the owner pins a hash.
        device["android_reference"] = True
    send(OUT, device=device)


@contextlib.contextmanager
def exclusive():
    lock = ROOT / "worker.lock"
    regular(lock, 1)
    with lock.open("r+b") as f:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise ValueError("worker busy") from e
        yield


def belongs(folder, policy, attempt):
    require(
        folder.resolve() == folder and folder.is_dir() and folder.name == attempt, "unsafe directory"
    )
    state = decode(regular(folder / "state.json", 16384))
    require(state["owner"] == policy["owner"] and state["attempt"] == attempt, "state mismatch")
    return state


def sweep(store, policy):
    removed = []
    pending = []
    for a in store.attempts():
        require(ID.fullmatch(a), "bad attempt")
        folder = ROOT / "data/jobs" / a
        if not folder.exists():
            # Store independently verifies the external record and any empty staging tree.
            store.cleanup(a)
            removed.append(dict(attempt=a, reason="incomplete-publication"))
            continue
        state = belongs(folder, policy, a)
        kind = state["phase"]
        if kind in ("acknowledged", "receiving") or (kind == "running" and restarted(state["boot"])):
            store.cleanup(a)
            removed.append(dict(attempt=a, reason=kind))
        elif kind == "finished":
            if (folder / "work").exists():
                store.trim(a)
            if time.time() >= state["expires"]:
                store.cleanup(a)
                removed.append(dict(attempt=a, reason="expired-undelivered"))
            else:
                pending.append(a)
        else:
            pending.append(a)  # Cannot prove the child tree stopped: no time-based deletion.
    return removed, pending


def deliver(store, folder, state):
    require(state["phase"] == "finished", "result not ready")
    receipt = state["receipt"]
    log = regular(folder / "log.txt", LOG_LIMIT)
    result = regular(folder / "result.bin", RESULT_LIMIT) if receipt["status"] == "done" else b""
    require(
        digest(result) == receipt["sha256"] and digest(log) == receipt["log_sha256"],
        "stored output changed",
    )
    send(OUT, kind="result", receipt=receipt)
    OUT.write(log)
    OUT.write(result)
    OUT.flush()
    ack = packet(IN)
    require(
        ack
        == {
            "op": "ack",
            "attempt": state["attempt"],
            "proof": digest(json.dumps(receipt, sort_keys=True).encode()),
        },
        "unconfirmed",
    )
    atomic(folder / "state.json", dict(state, phase="acknowledged"))
    store.cleanup(state["attempt"])
    require(not folder.exists(), "cleanup incomplete")
    send(OUT, kind="clean", attempt=state["attempt"], clean=True)


def protect(argv):
    """Owner-side only: replace or explicitly clear the protected process list."""
    from hermes_compute.platform.meters import validate_activity

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--game", action="append")
    parser.add_argument("--model", action="append")
    parser.add_argument("--clear", action="store_true")
    args = parser.parse_args(argv)
    rules = {k: v for k, v in (("game", args.game), ("model", args.model)) if v}
    require(bool(rules) != args.clear, "provide protection rules or --clear")
    validate_activity(rules)
    with exclusive():
        cfg = decode(regular(POLICY, 32768))
        require(all(cfg[k] == v for k, v in identity().items()), "identity changed")
        store = store_for(cfg)
        store.check()
        require(not store.attempts(), "unreconciled attempts")
        if args.clear:
            cfg.pop("protect", None)
        else:
            cfg["protect"] = rules
        require(len(json.dumps(cfg).encode()) <= 32768, "policy size")
        atomic(POLICY, cfg)
        require(decode(regular(POLICY, 32768)) == cfg, "policy readback failed")
    send(OUT, protected=sorted(rules))


def resource_sample(policy):
    from hermes_compute.platform.meters import protected_activity, reasons, sample

    values = sample(ROOT)
    activities, refused = protected_activity(policy.get("protect", {}))
    values.update(activities)
    return values, refused + reasons(values, require_ac=policy["require_ac"], min_disk=policy["reserve"],
                                     max_cpu=policy.get("max_cpu", 80))


def job(store, policy, request):
    from hermes_compute.projects import snapshot

    op = request["operation"]
    name = request.get("source_name")
    if name is None:
        require(op in policy["operations"], "operation not allowed")
    manifest = request["manifest"]
    snapshot.validate(manifest)
    if name is not None:
        scopes = source_scopes(policy)
        require(tasks.source_allowed(scopes, name, op, list(manifest)), "unapproved source")
        grant = policy["source_grants"][name]
        require(grant["operation"] == op, "operation changed")
        policy = dict(policy, source_scopes=scopes, jdk=grant.get("jdk", ""))
    suffix = ".java" if op == "java" else ".py"
    if op == android.OP:
        require(
            sys.platform == "win32"
            and "settings.gradle.kts" in manifest
            and "androidApp/build.gradle.kts" in manifest,
            "invalid Android inputs",
        )
        android.check_tools(policy["android"], ROOT)
    else:
        require(any(name.endswith(suffix) for name in manifest), "missing recipe source")
    snap = snapshot.key(manifest)
    require(snap == request["snapshot"], "wrong snapshot")
    if sys.platform == "win32" and name is None:
        require(tasks.windows_allowed(op, policy.get("windows_snapshot"), snap), "unapproved snapshot")
    have = store.have(sorted(set(manifest.values()))) if policy["cache_bytes"] else []
    missing = snapshot.missing(manifest, have)
    sizes = request["sizes"]
    require(
        isinstance(sizes, dict)
        and set(sizes) == set(manifest.values())
        and all(type(n) is int and n >= 0 for n in sizes.values()),
        "bad sizes",
    )
    total = sum(sizes[h] for h in manifest.values())
    require(total <= snapshot.MAX_BYTES, "large project")
    a = request.get("scheduled_attempt") if "scheduled_attempt" in request else secrets.token_hex(16)
    require(isinstance(a, str) and ID.fullmatch(a), "bad scheduled attempt")
    folder = store.begin(a, total + (android.NEED if op == android.OP else MIB))
    state = dict(
        attempt=a, owner=policy["owner"], snapshot=snap, operation=op, phase="receiving", boot=boot()
    )
    work = folder / "work"
    started = False
    try:
        atomic(folder / "state.json", state)
        work.mkdir()
        (work / "tmp").mkdir()
        (work / "home").mkdir()
        box, env, commands = tasks.runtime(op, work, policy, source_name=name, paths=list(manifest))
        with box:
            box.probe()
            for _ in range(2):
                sample, denied = resource_sample(policy)
                if denied:
                    send(OUT, kind="refused", reasons=denied)
                    return
            store.budget(total)
            send(OUT, kind="ready", attempt=a, snapshot=snap, missing=missing, resources=sample)
            blobs = {}
            for h in missing:
                data = read_blob(IN, sizes[h], snapshot.MAX_BYTES)
                require(digest(data) == h, "incorrect input")
                blobs[h] = data
            require(packet(IN) == {"op": "start", "attempt": a}, "no confirmation")
            store.budget(total)
            snapshot.materialize(work / "src", manifest, blobs, store.get)
            if policy["cache_bytes"]:
                for h, data in blobs.items():
                    if len(data) <= policy["cache_bytes"]:
                        store.put(h, data)
            store.budget()
            state.update(phase="running")
            atomic(folder / "state.json", state)
            send(OUT, kind="active", attempt=a)
            started = True
            reason = None

            checked_at = 0.0

            def stop():
                nonlocal reason, checked_at
                if (folder / "cancel").exists():
                    reason = "cancelled"
                try:
                    if op != android.OP:
                        store.budget()
                    elif time.monotonic() - checked_at >= 3:
                        android.budget(ROOT / "data", policy)
                        checked_at = time.monotonic()
                except (ValueError, OSError, RuntimeError):
                    reason = "quota"
                return reason is not None

            execution_start = time.monotonic_ns()
            if op == android.OP:
                rc = android.execute(box, env, work, policy, stop, policy["timeout"])
            else:
                rc = tasks.execute(box, env, commands, work, op, manifest, stop, policy["timeout"])
            elapsed_ms = max(1, (time.monotonic_ns() - execution_start + 999_999) // 1_000_000)
            stop()
        # Only the trusted supervisor may create the result receipt, after closing the box.
        log_path = work / "job.log"
        log = b""
        if log_path.is_file() and log_path.resolve() == log_path and log_path.stat().st_nlink == 1:
            with log_path.open("rb") as f:
                f.seek(max(0, log_path.stat().st_size - LOG_LIMIT))
                log = f.read(LOG_LIMIT)
        status = reason or ("done" if rc == 0 else "timeout" if rc == 124 else "failed")
        result = b""
        if status == "done":
            try:
                if op == android.OP:
                    apk = work / "src" / android.OUT
                    require(not list(apk.parent.glob("*.idsig")), "unexpected signature")
                    result = regular(apk, RESULT_LIMIT)
                    android.verify(result, policy["android"]["apk_sha256"])
                elif op == "py-test":
                    require(b"\nOK" in log and b"Ran 0 tests" not in log, "no tests executed")
                    result = log
                else:
                    result = regular(work / "result.zip", RESULT_LIMIT)
                    require(result, "no result")
                store.budget(len(result) + len(log) + 4096)
            except (ValueError, RuntimeError, OSError):
                result = b""
                status = "failed"
        if status == "done":
            (folder / "result.bin").write_bytes(result)
        (folder / "log.txt").write_bytes(log)
        receipt = dict(
            attempt=a,
            snapshot=snap,
            operation=op,
            exit=rc,
            status=status,
            size=len(result),
            sha256=digest(result),
            log_size=len(log),
            log_sha256=digest(log),
            sent_bytes=sum(sizes[h] for h in missing),
        )
        if status == "done":
            receipt["worker_elapsed_ms"] = elapsed_ms
        if op == android.OP:
            # Reference mode (apk_sha256=null): the receipt hash is the future standard.
            receipt["reference"] = policy["android"]["apk_sha256"] is None
        state.update(phase="finished", receipt=receipt, expires=time.time() + policy["ttl"])
        atomic(folder / "state.json", state)
        store.trim(a)
        deliver(store, folder, state)
    finally:
        if not started:
            store.cleanup(a)


def grant(action, argv):
    """Owner-side CLI only. Never callable via a request frame."""
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("name")
    if action == "approve-source":
        parser.add_argument("--include", nargs="+", required=True)
        parser.add_argument("--jdk", type=Path)
    args = parser.parse_args(argv)
    with exclusive():
        cfg = decode(regular(POLICY, 32768))
        require(all(cfg[k] == v for k, v in identity().items()), "identity changed")
        store = store_for(cfg)
        store.check()
        require(not store.attempts(), "unreconciled attempts")
        grants = cfg.setdefault("source_grants", {})
        if action == "revoke-source":
            require(args.name in grants, "unknown project")
            del grants[args.name]
            response = dict(revoked=args.name)
        else:
            op, scope = tasks.source_scope(args.name, args.include)
            item = {"operation": op, "scope": scope}
            if op == "java":
                jdk = args.jdk or Path(cfg["jdk"])
                require(
                    jdk.is_absolute() and jdk.resolve() == jdk and jdk.is_dir(), "absolute JDK required"
                )
                require(
                    all(
                        (jdk / "bin" / (tool + (".exe" if os.name == "nt" else ""))).is_file()
                        for tool in ("javac", "jar")
                    ),
                    "missing JDK",
                )
                item["jdk"] = str(jdk)
            else:
                require(args.jdk is None, "unexpected JDK")
            require(
                args.name not in grants or grants[args.name] == item, "revoke the old selection first"
            )
            grants[args.name] = item
            response = dict(name=args.name, scope=scope, operation=op)
        require(len(json.dumps(cfg).encode()) <= 32768, "policy size")
        atomic(POLICY, cfg)
        require(decode(regular(POLICY, 32768)) == cfg, "policy readback failed")
    send(OUT, **response)


def source_scopes(policy):
    return {k: v["scope"] for k, v in policy.get("source_grants", {}).items()}


def local_consent(request, policy):
    """One short-lived request beside the managed Windows installation, never in the job tree."""
    require(type(request) is dict and set(request) - {"consume", "peek"} == {"server", "route", "binding"}
            and ("peek" not in request or (request["peek"] == "only" and "consume" not in request))
            and all(type(value) is str for value in request.values())
            and NAME.fullmatch(request["server"]) and NAME.fullmatch(request["route"])
            and ID.fullmatch(request["binding"]) and ("consume" not in request or ID.fullmatch(request["consume"])),
            "invalid local approval request")
    if ROOT.name != "worker" or ROOT.parent.name != "Hermes Compute Worker":
        return dict(state="unsupported")
    server, route = request["server"], request["route"]
    consume = request.get("consume")
    binding = digest(json.dumps([request["binding"], server, route, policy, str(ROOT)], sort_keys=True).encode())
    path = ROOT.parent / "pairing.txt"
    with exclusive():
        now = int(time.time())
        if os.path.lexists(path):
            state, start, ticket, previous, host, link = regular(path, 512).decode("ascii").split("\n")
            require(state in ("W", "A", "D") and start.isdecimal() and len(start) == 10
                    and ID.fullmatch(ticket) and SHA.fullmatch(previous) and NAME.fullmatch(host)
                    and NAME.fullmatch(link), "unknown local approval file")
            if (previous, host, link) == (binding, server, route) and 0 <= now - int(start) < 300:
                if consume is not None:
                    require(state == "A" and consume == ticket, "approval no longer valid")
                    path.unlink()
                    return dict(state="consumed", ticket=ticket)
                if state == "D" and "peek" not in request:
                    path.unlink()
                return dict(state={"W": "waiting", "A": "approved", "D": "denied"}[state], ticket=ticket)
            require(consume is None and "peek" not in request, "approval changed or expired")
            path.unlink()
        require(consume is None and "peek" not in request, "missing approval")
        ticket = secrets.token_hex(16)
        content = f"W\n{now}\n{ticket}\n{binding}\n{server}\n{route}".encode("ascii")
        with path.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        require(regular(path, 512) == content, "approval readback failed")
        return dict(state="waiting", ticket=ticket)


def link_test(store, policy, req):
    require(set(req) == {"op", "owner", "version"}
            and type(req["version"]) is int and req["version"] == LINK_VERSION,
            "incompatible link test")
    # This is a one-request CLI process. A stalled pipe on either platform must
    # not keep the job lock; exiting closes the pipes and releases that lock.
    timer = threading.Timer(LINK_TIMEOUT, os._exit, args=(2,))
    timer.daemon = True
    timer.start()
    try:
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(exclusive())
            except ValueError as exc:
                if str(exc) != "worker busy":
                    raise
                send(OUT, kind="refused", reasons=["worker_busy"])
                return
            require(policy == decode(regular(POLICY, 32768)), "policy changed during handshake")
            # A lost connection can leave a running attempt without the lock.
            if any((ROOT / "data/jobs" / a).exists()
                   and belongs(ROOT / "data/jobs" / a, policy, a)["phase"] == "running"
                   for a in store.attempts()):
                send(OUT, kind="refused", reasons=["worker_busy"])
                return
            send(OUT, kind="link-ready", version=LINK_VERSION, size=LINK_BYTES)
            ping = packet(IN, bound=LINK_HEADER_LIMIT)
            nonce = ping.get("nonce")
            require(set(ping) == {"kind", "nonce"} and ping["kind"] == "link-ping"
                    and isinstance(nonce, str) and ID.fullmatch(nonce), "invalid link ping")
            send(OUT, kind="link-pong", nonce=nonce)
            size, sha, elapsed = link_recv_payload(IN, "link-upload")
            require(IN.read(1) == b"", "extra link upload data")
            send(OUT, kind="link-uploaded", size=size, sha256=sha, elapsed_ns=elapsed)
            link_send_payload(OUT, "link-download")
    finally:
        timer.cancel()


def configure_model(argv):
    from hermes_compute.controller import model_task

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--model')
    parser.add_argument('--port', type=int)
    parser.add_argument('--max-tokens', type=int)
    parser.add_argument('--clear', action='store_true')
    args = parser.parse_args(argv)
    with exclusive():
        cfg = decode(regular(POLICY, 32768))
        require(all(cfg[k] == v for k, v in identity().items()), 'identity changed')
        store = store_for(cfg)
        store.check()
        require(not store.attempts(), 'unreconciled attempts')
        if args.clear:
            require(args.model is None and args.port is None and args.max_tokens is None, 'unexpected endpoint')
            cfg.pop('local_model', None)
        else:
            config = dict(model=args.model, port=args.port)
            if args.max_tokens is not None:
                config['max_tokens'] = args.max_tokens
            model_task.validate(config)
            require(model_task.available(config), 'local model not listed')
            cfg['local_model'] = config
        require(len(json.dumps(cfg).encode()) <= 32768, 'policy size')
        atomic(POLICY, cfg)
        require(decode(regular(POLICY, 32768)) == cfg, 'policy readback failed')
    send(OUT, configured=not args.clear)


def model_request(store, policy, req):
    from hermes_compute.controller import model_task

    cfg = model_task.validate(policy.get('local_model'))
    require(set(req) == {'op', 'owner', 'model'} and req['model'] == cfg['model'], 'model not permitted')
    timer = threading.Timer(300, os._exit, args=(2,))
    timer.daemon = True
    timer.start()
    try:
        with exclusive():
            require(policy == decode(regular(POLICY, 32768)) and not store.attempts()
                    and not resource_sample(policy)[1] and model_task.available(cfg), 'unavailable')
            send(OUT, kind='model-ready', model=cfg['model'])
            request = packet(IN, bound=120000)
            require(set(request) == {'task'}, 'text only')
            try:
                answer = model_task.complete(cfg, request['task'])
            except model_task.OutputLimit:
                send(OUT, kind='model-error', model=cfg['model'], request=digest(request['task'].encode()),
                     reason='model_output_limit')
                return
            send(OUT, kind='model-answer', model=cfg['model'], request=digest(request['task'].encode()),
                 answer=answer, sha256=digest(answer.encode()))
    finally:
        timer.cancel()


def project_request(store, policy, req):
    from hermes_compute.controller import model_task
    from hermes_compute.projects import project_wire

    cfg = model_task.validate(policy.get('local_model'))
    settings = policy['project_agent']

    def check():
        require(policy == decode(regular(POLICY, 32768)) and not store.attempts()
                and not resource_sample(policy)[1], 'unavailable')
        if req['op'] == 'project-recover':
            return  # Receipt retrieval does not require the model server.
        inv = model_task.discover(cfg)
        require(inv['approved'] and inv['busy'] is not True, 'model unavailable')

    with exclusive():
        project_wire.serve(IN, OUT, req, settings, cfg, check)


def serve():
    policy = decode(regular(POLICY, 32768))
    identity_now = identity()
    require(all(policy[k] == v for k, v in identity_now.items()), "identity changed")
    store = store_for(policy)
    store.check()
    blocked = [] if sys.platform == "linux" and Path("/usr/bin/bwrap").is_file() else ["isolation"]
    pin = policy.get("windows_snapshot", "")
    if (
        sys.platform == "win32"
        and pin
        and all(tasks.windows_allowed(op, pin, pin) for op in policy["operations"])
    ):
        blocked = []
    fixed = [] if blocked else policy["operations"]
    scopes = source_scopes(policy)
    if sys.platform == "win32" and scopes:
        blocked = []
    operations = (
        []
        if blocked
        else list(
            dict.fromkeys([*fixed, *(v["operation"] for v in policy.get("source_grants", {}).values())])
        )
    )
    send(
        OUT,
        kind="hello",
        protocol=PROTOCOL,
        owner=policy["owner"],
        pid=os.getpid(),
        started=process_start(),
        operations=operations,
        blocked=blocked,
        windows_snapshot=pin,
        source_scopes=scopes,
        fixed_operations=fixed,
        **identity_now,
    )
    req = packet(IN)
    require(req["owner"] == policy["owner"], "not registered")
    op = req["op"]
    if op in ('project-agent', 'project-sync', 'repo-agent', 'source-agent', 'project-recover'):
        project_request(store, policy, req)
        return
    if op == 'model-task':
        model_request(store, policy, req)
        return
    if op == "link-test":
        link_test(store, policy, req)
        return
    if op == "probe":
        values, denied = resource_sample(policy)
        attempts = store.attempts()
        from hermes_compute.controller import model_task

        extra: dict = {}
        extended = req.get('inventory') is True
        if extended:
            extra['hermes_detected'] = model_task.installed()
            if 'project_agent' in policy:
                from hermes_compute.projects import project_wire
                try:
                    base = project_wire.settings_root(policy['project_agent'])
                    from hermes_compute.repository import repo_policy
                    extra['project_storage'] = repo_policy.budget(policy['project_agent'], base)
                    extra['repo_protocol'] = 1
                    extra['source_protocol'] = 1
                    extra['project_agent'] = not any((base / 'Results').iterdir()) and not any((base / 'Workspaces').iterdir())
                except (KeyError, OSError, TypeError, ValueError):
                    extra['project_agent'] = False
        if 'local_model' in policy:
            cfg = model_task.validate(policy['local_model'])
            inventory = model_task.discover(cfg, activity=extended)
            if extended:
                extra['model_inventory'] = inventory
            # Keep the older controller's authorization signal pinned to the original ID.
            extra['local_model'] = dict(name=cfg['model'], available=inventory['approved'])
        if "pairing" in req:
            require(sys.platform == "win32" and not attempts, "not available for enrollment")
            extra["pairing"] = local_consent(req["pairing"], policy)
        send(
            OUT,
            kind="probe",
            worker_time=time.time(),
            resources=values,
            reasons=blocked + denied,
            attempts=attempts,
            **extra,
            used=store.used(),
            operations=operations,
            limit=policy["limit"],
            reserve=policy["reserve"],
            cache_limit=policy["cache_bytes"],
        )
        return
    if op in ("cancel", "recover"):
        a = req["attempt"]
        require(ID.fullmatch(a) and a in store.attempts(), "unrecognized attempt")
        folder = ROOT / "data/jobs" / a
        state = belongs(folder, policy, a)
        if op == "cancel":
            require(state["phase"] == "running", "not running")
            with (folder / "cancel").open("xb"):
                pass
            send(OUT, kind="cancel-requested", attempt=a)
            return
        with exclusive():
            state = belongs(folder, policy, a)
            require(
                state["snapshot"] == req["snapshot"] and state["operation"] == req["operation"],
                "wrong attempt",
            )
            if state["phase"] == "finished" and time.time() >= state["expires"]:
                store.cleanup(a)
                send(OUT, kind="error", reason="expired-undelivered")
                return
            if (folder / "work").exists() and state["phase"] == "finished":
                store.trim(a)
            deliver(store, folder, state)
            return
    require(op in ("sweep", "run"), "bad request")
    if op == "run" and blocked:
        send(OUT, kind="refused", reasons=blocked)
        return
    with exclusive():
        require(policy == decode(regular(POLICY, 32768)), "policy changed during handshake")
        removed, pending = sweep(store, policy)
        if op == "sweep" or removed or pending:
            send(OUT, kind="sweep", removed=removed, pending=pending)
            return
        job(store, policy, req)


def main():
    if os.name == "nt":
        import msvcrt

        for f in (IN, OUT):
            msvcrt.setmode(f.fileno(), os.O_BINARY)
    os.umask(0o077)
    try:
        require(
            sys.flags.isolated
            and sys.flags.no_site
            and sys.flags.dont_write_bytecode
            and sys.version_info >= (3, 12),
            "use Python 3.12+ -ISB",
        )
        require(
            ROOT.resolve() == ROOT
            and Path(sys.argv[0]).name == "worker.pyz"
            and not Path(sys.argv[0]).is_symlink(),
            "worker location",
        )
        if sys.argv[1:2] == ["init"]:
            init(sys.argv[2:])
        elif sys.argv[1:2] == ["protect"]:
            protect(sys.argv[2:])
        elif sys.argv[1:2] == ['local-model']:
            configure_model(sys.argv[2:])
        elif sys.argv[1:2] in (["approve-source"], ["revoke-source"]):
            grant(sys.argv[1], sys.argv[2:])
        else:
            require(len(sys.argv) == 1, "unknown command")
            serve()
    except (Exception, KeyboardInterrupt) as exc:
        try:
            send(OUT, kind="error", reason=type(exc).__name__)
        except (BrokenPipeError, OSError):
            pass
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
