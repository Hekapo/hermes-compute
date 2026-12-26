"""Compute scheduler. Only the operator runs the queue; chat can enqueue or read."""

import argparse
import fcntl
import json
import os
import re
import secrets
import signal
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from hermes_compute.agents import agent_runs  # noqa: E402
from hermes_compute.controller import compute  # noqa: E402
from hermes_compute.common import compute_log  # noqa: E402
from hermes_compute.controller import fleet  # noqa: E402
from hermes_compute.controller import owner_access  # noqa: E402
from hermes_compute.common import profiles  # noqa: E402
from hermes_compute.network.routes import ID, NAME, SHA, decode, devices, require  # noqa: E402
from hermes_compute.worker.tasks import OPERATIONS, source_scope  # noqa: E402
from hermes_compute.common.wire import digest  # noqa: E402

RECIPE = re.compile("[a-z][a-z0-9_-]{0,47}")
TASK = re.compile("t_[a-f0-9]{8}")


def private(root):
    require(
        root.is_absolute()
        and root.resolve() == root
        and root.is_dir()
        and root.stat().st_uid == os.getuid()
        and not root.stat().st_mode & 0o077,
        "private Compute root required",
    )
    return root


def load(path):
    require(
        path.is_file()
        and path.resolve() == path
        and path.stat().st_nlink == 1
        and path.stat().st_size <= 1048576,
        "invalid policy",
    )
    return decode(path.read_bytes())


def registered(root):
    rules = load(root / "recipes.json")
    folder = root / "sources"
    if os.path.lexists(folder):
        for path in private(folder).glob("*.json"):
            name = path.stem
            require(RECIPE.fullmatch(name) and name not in rules, "ambiguous project")
            rules[name] = None
    return rules


def project_identity(project):
    require(
        project.is_absolute() and project.resolve(strict=True) == project and project.is_dir(),
        "invalid source root",
    )
    st = project.stat()
    return [st.st_dev, st.st_ino]


def register_sources(root, name, project, include, peers):
    """Owner-only: add a source selection without editing any existing recipe."""
    require(RECIPE.fullmatch(name) and name not in registered(root), "invalid or existing name")
    identity = project_identity(project)
    entry = dict(
        operation="auto",
        snapshot="current",
        project=str(project),
        include=sorted(include),
        devices=peers,
    )
    resolved, _ = _resolve(root, name, entry, identity)
    folder = root / "sources"
    folder.mkdir(mode=0o700, exist_ok=True)
    private(folder)
    path = folder / (name + ".json")
    require(not os.path.lexists(path), "project exists")
    record = dict(entry=entry, identity=identity)
    require(len(json.dumps(record).encode()) <= 1048576, "project declaration too large")
    compute.save(path, record)
    require(load(path) == record, "source registration failed")
    return dict(
        name=name, scope=resolved["source_scope"], operation=resolved["operation"], files=len(include)
    )


def recipe(root, name):
    require(RECIPE.fullmatch(name), "invalid recipe")
    rules = registered(root)
    require(name in rules, "unknown recipe")
    if rules[name] is not None:
        return _resolve(root, name, rules[name])
    record = load(root / "sources" / (name + ".json"))
    require(
        record["entry"]["operation"] == "auto" and isinstance(record["identity"], list),
        "invalid source rule",
    )
    return _resolve(root, name, record["entry"], record["identity"])


def _resolve(root, name, entry, identity=None):
    require(
        isinstance(entry, dict)
        and set(entry) == {"operation", "project", "include", "snapshot", "devices"}
        and isinstance(entry["snapshot"], str)
        and (
            ((entry["operation"] in OPERATIONS or entry["operation"] == "analysis")
             and SHA.fullmatch(entry["snapshot"]))
            or (entry["operation"] == "auto" and entry["snapshot"] == "current")
        ),
        "recipe not approved",
    )
    project = Path(entry["project"])
    require(
        project.is_absolute()
        and not root.is_relative_to(project)
        and not project.is_relative_to(root)
        and ".." not in project.parts,
        "bad project",
    )
    files = entry["include"]
    peers = entry["devices"]
    require(
        type(files) is list
        and files
        and all(type(f) is str for f in files)
        and len(set(files)) == len(files),
        "explicit files required",
    )
    require(
        type(peers) is list
        and peers
        and all(NAME.fullmatch(k) for k in peers)
        and len(peers) == len(set(peers)),
        "approved workers required",
    )
    if entry["operation"] == "analysis":
        from hermes_compute.projects import snapshot

        require(len(files) <= 8, "too many analysis files")
        snapshot.validate(dict.fromkeys(files, entry["snapshot"]))
    if entry["operation"] == "auto":
        from hermes_compute.projects import snapshot

        operation, scope = source_scope(name, files)
        if identity is None:
            identity = project_identity(project)
        manifest, blobs = snapshot.collect(project, files, source_identity=identity)
        entry = dict(
            entry,
            include=sorted(files),
            operation=operation,
            source_name=name,
            source_scope=scope,
            source_identity=identity,
            snapshot=snapshot.key(manifest),
            source_bytes=sum(map(len, blobs.values())),
        )
    key = digest(json.dumps([name, entry], sort_keys=True, separators=(",", ":")).encode())
    return entry, key


def decide(rule, local, choice, estimate):
    """Recommend only: no local execution. Use owner estimates, not synthetic benchmarks."""
    if not choice["selected"]:
        return dict(decision="wait", reason="no_worker")
    if not all(
        type(local.get(k)) in (float, int) and 0 <= local[k] <= 100 for k in ("cpu_pct", "gpu_pct")
    ):
        return dict(decision="wait", reason="no_telemetry")
    if max(local["cpu_pct"], local["gpu_pct"]) >= 80:
        return dict(decision="remote", reason="protect_host")
    if estimate is None:
        return dict(decision="measure", reason="unknown_cost")
    require(compute.valid_estimate(estimate), "invalid cost estimate")
    predicted = compute.predicted_ms(estimate, choice["connect_ms"],
                                     rule["source_bytes"] + estimate["result_bytes"], choice.get("quality"))
    # Compare against a whole dispatch cycle, not an instantaneous ideal launch.
    if estimate["local_ms"] > predicted + 10000:
        return dict(decision="remote", reason="time", estimated_ms=predicted)
    return dict(decision="local", reason="overhead", estimated_ms=predicted)


def agent_transport(device):
    return agent_runs.Client(device)


def _agent_choice(allowed, name, rule, report):
    # The Worker supplies telemetry only; it never receives agent inputs.
    candidates = {k: v for k, v in allowed.items() if fleet.permitted(v, name, rule)}
    samples, failed = compute.probe_workers(
        candidates, monitor=True, deadline=time.monotonic() + 7, report=report
    )
    return compute.rank_workers(
        candidates, samples, failed, "analysis", rule["snapshot"], analysis_name=name, report=report
    )


def _require_public_submission(root, name, rule):
    if "source_name" in rule:
        return
    path = root / ("review-chats.json" if rule["operation"] == "analysis" else "catalog-chats.json")
    if os.path.lexists(path):
        require(name not in decode(fleet._read(path, private=True)), "use bound chat delivery")


def _workload(name, rule):
    # Compare revisions of one approved file list, never unrelated projects with the same label.
    return digest(json.dumps([name, rule["project"], rule["operation"], rule.get("source_name"),
                              sorted(rule["include"])], separators=(",", ":")).encode())


def _measured_times(root, name, rule, allowed, recent, *, links=None):
    from statistics import median

    scope = _workload(name, rule)
    groups = {}
    seen = set()
    for row in recent[:30]:
        if row.get("status") != "done" or row.get("recipe") != name:
            continue
        try:
            task = row["task_id"]
            if not TASK.fullmatch(task) or task in seen:
                continue
            seen.add(task)
            summary = load(private(private(root / "results") / task) / "summary.json")
            value = summary.get("worker_elapsed_ms")
            if (not compute.valid_duration(value) or summary.get("workload") != scope
                    or summary["key"] != row["key"] or summary["snapshot"] != row["snapshot"]
                    or summary["operation"] != rule["operation"] or summary["status"] != "done"):
                continue
            _, request, receipt = _build_records(root, row, summary, allowed)
            if not compute.valid_duration(receipt.get("worker_elapsed_ms")) or receipt["worker_elapsed_ms"] != value:
                continue
            group = groups.setdefault(request["device"], [])
            if len(group) < 5:
                upload = rule.get("source_bytes", request.get("total_bytes"))
                group.append((value, upload, receipt["size"]))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            # Missing history is not a failure of the next task.
            continue
    times = {}
    for key, records in groups.items():
        elapsed, uploaded, downloaded = zip(*records)
        times[key] = round(median(elapsed))
        if links is None or not all(type(n) is int and 0 <= n <= 2**31 for n in uploaded + downloaded):
            continue
        try:
            route = compute.available_route(allowed[key], round(median(uploaded) + median(downloaded)))
            sample = saved_link(root, allowed[key], route) if route is not None else None
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if sample:
            upload_ms = compute.transfer_ms(dict(mbps=sample["upload_mbps"], success_pct=100), round(median(uploaded)))
            download_ms = compute.transfer_ms(dict(mbps=sample["download_mbps"], success_pct=100), round(median(downloaded)))
            links[key] = dict(route=route, transfer_ms=upload_ms + download_ms + sample["rtt_ms"])
    return times


def _add_history(costs, root, name, rule, allowed, recent):
    links = {}
    costs["measured_ms"] = _measured_times(root, name, rule, allowed, recent, links=links)
    costs["measured_links"] = links


def _cost_inputs(root, name, rule, allowed):
    path = root / "costs.json"
    estimates = {}
    if os.path.lexists(path):
        try:
            entries = load(path).get(name, {})
            if isinstance(entries, dict):
                estimates = entries
        except (ValueError, AttributeError, OSError):
            # Missing estimates must not discard a valid queued job or terminate watch.
            pass
    sizes = {}
    for key in allowed:
        entry = estimates.get(key)
        size = entry.get("result_bytes") if isinstance(entry, dict) else None
        sizes[key] = rule.get("source_bytes", 0) + (size if type(size) is int and 0 < size <= 2**31 else 0)
    return dict(estimates=estimates, transfer_bytes=sizes)


def _choose_build(root, name, rule, allowed, report, *, board=None):
    costs = _cost_inputs(root, name, rule, allowed)
    if board is not None and len(allowed) > 1 and not costs["estimates"]:
        try:
            recent = board.recent()
            if isinstance(recent, list):
                _add_history(costs, root, name, rule, allowed, recent)
        except (OSError, ValueError, RuntimeError):
            pass
    choice = compute.select_worker(
        allowed, rule["operation"], rule["snapshot"], source_name=rule.get("source_name"),
        include=rule["include"], report=report, **costs,
    )
    selected = choice["selected"]
    if selected and choice.get("route"):
        quality = allowed[selected].get("profile", {}).get("route_costs", {}).get(choice["route"])
        if quality:
            choice = dict(choice, quality=quality)
    estimate = costs["estimates"].get(selected)
    return choice, estimate if compute.valid_estimate(estimate) else None


def automatic(root, board, name, registry, *, enqueue):
    from hermes_compute.platform import meters

    rule, key = recipe(root, name)
    require(not enqueue or "source_name" in rule or rule["operation"] == "analysis",
            "automatic dispatch requires a source project")
    if enqueue:
        _require_public_submission(root, name, rule)
    allowed = fleet.candidates(root, name, rule, registry)
    for key_reserved in reserved_devices(root, registry):
        allowed.pop(key_reserved, None)
    if rule["operation"] == "analysis":
        selected = _agent_choice(allowed, name, rule, partial(compute_log.record, root))["selected"]
        # There is no implicit local analysis and no cost-based switch to a build.
        plan = dict(recipe=name, operation="analysis", executor="agent",
                    decision="remote" if selected else "wait",
                    reason="agent" if selected else "no_agent")
        if enqueue and selected:
            require(recipe(root, name)[1] == key, "changed during decision")
            plan.update(status(root, board, board.enqueue(name, rule["snapshot"], key)))
        return plan
    choice, estimate = _choose_build(root, name, rule, allowed, partial(compute_log.record, root), board=board)
    if "source_name" not in rule:
        ready = bool(choice["selected"])
        return dict(recipe=name, operation=rule["operation"], executor="worker",
                    decision="remote" if ready else "wait", reason="fixed_worker" if ready else "no_worker")
    plan = decide(rule, meters.sample(root), choice, estimate)
    result = dict(plan, recipe=name, operation=rule["operation"], executor="worker")
    if enqueue and plan["decision"] == "remote":
        require(recipe(root, name)[1] == key, "changed during decision")
        task = board.enqueue(name, rule["snapshot"], key, automatic=True)
        result.update(status(root, board, task))
    return result


def submit(root, board, name):
    rule, key = recipe(root, name)
    _require_public_submission(root, name, rule)
    if rule["operation"] == "analysis":
        registry = devices(load(root / "devices.json"))
        allowed = fleet.candidates(root, name, rule, registry)
        require(any(fleet.permitted(dev, name, rule) for dev in allowed.values()), "agent not approved")
    task = board.enqueue(name, rule["snapshot"], key)
    return status(root, board, task)


def status(root, board, task):
    require(TASK.fullmatch(task), "invalid task")
    row = board.get(task)
    require(row["task_id"] == task and RECIPE.fullmatch(row["recipe"]), "invalid record")
    result = _summary(root, row)
    if row["status"] == "blocked":
        reason = board.block_reason(task)
        if reason:
            result["reason"] = reason
        result["hint"] = "card is blocked; fix the cause, then run retry (or reconcile-agent for analysis)"
    return result


def retry(root, board, task):
    """Requeue a blocked card after the operator fixed the cause. The attempt
    journal is archived on disk; the board journal is archived by Queue.retry."""
    require(TASK.fullmatch(task), "invalid task")
    row = board.get(task)
    require(row["task_id"] == task and row["status"] == "blocked", "not blocked")
    results = root / "results"
    directory = results / task
    archived = None
    if results.is_dir() and directory.is_dir():
        results = private(results)
        directory = results / task
        attempt = None
        if os.path.lexists(directory / "reservation.json"):
            attempt = load(directory / "reservation.json")["attempt"]
            require(ID.fullmatch(attempt), "invalid attempt")
        else:
            attempt = str(1 + sum(1 for _ in results.glob(task + ".archived-*")))
        archived = results / (task + ".archived-" + attempt)
        try:
            os.mkdir(archived)  # exclusive claim; rename replaces this empty claim dir
        except FileExistsError:
            if archived.is_dir() and not any(archived.iterdir()):
                os.rmdir(archived)  # leftover claim from a crashed run
                os.mkdir(archived)
            else:
                raise RuntimeError("archive already exists")
        try:
            os.rename(directory, archived)
        except OSError:
            archived.rmdir()
            raise
    try:
        view = board.retry(task)
    except Exception:
        if archived is not None and not directory.exists():
            archived.rename(directory)
        raise
    return dict(
        task_id=task,
        status="ready",
        archived_runs=view.get("archived_runs"),
        archived_journal=archived.name if archived is not None else None,
    )


def _agent_record(root, board, task):
    require(TASK.fullmatch(task), "invalid task")
    row = board.get(task)
    require(row["task_id"] == task and row["status"] in ("done", "blocked"), "not settled")
    directory = private(private(root / "results") / task)
    reservation = load(directory / "reservation.json")
    attempt = reservation["attempt"]
    require(ID.fullmatch(attempt), "invalid attempt")
    folder = private(directory / attempt)
    request = load(folder / "request.json")
    peer = load(folder / "peer.json")
    require(
        request["operation"] == "analysis"
        and all(request[k] == reservation[k] for k in ("owner", "device", "key", "snapshot", "attempt"))
        and all(request[k] == row[k] for k in ("key", "snapshot"))
        and agent_runs.RUN.fullmatch(peer["run_id"])
        and peer == dict(request, run_id=peer["run_id"]),
        "foreign result",
    )
    return row, folder, request, peer["run_id"]


def analysis_result(root, board, task):
    """Owner CLI only. Never return model output via the shared status or dashboard."""
    row, folder, request, run_id = _agent_record(root, board, task)
    proof = load(folder / "cleanup.json")
    data = fleet._read(folder / "analysis.txt")
    require(
        proof.get("status") == "done" and proof.get("clean") is True
        and all(proof[k] == request[k] for k in ("attempt", "snapshot", "operation"))
        and proof["run_id"] == run_id and proof["size"] == len(data) <= agent_runs.MAX_OUTPUT
        and proof["sha256"] == digest(data),
        "output hash mismatch",
    )
    return dict(task_id=task, status="done" if row["status"] == "done" else "recovered",
                sha256=proof["sha256"], output=data.decode("utf-8"))


def _grant_origin(grant):
    require(all(type(grant[k]) is str and 0 < len(grant[k]) <= 255 and grant[k].isprintable()
                for k in ("session", "profile")), "invalid chat identity")
    return digest(json.dumps([grant["profile"], grant["session"]]).encode())


def _access_policy(root):
    path = root / "chat-access.json"
    raw = fleet._read(path, private=True) if os.path.lexists(path) else None
    data: dict = decode(raw) if raw is not None else {"generation": "0" * 32, "chats": {}}
    require(type(data) is dict and set(data) == {"generation", "chats"}
            and ID.fullmatch(data["generation"]) and type(data["chats"]) is dict, "invalid chat policy")
    return raw, data


def _enabled(root, data, origin, name, key, grant, legacy):
    rules = data["chats"].get(origin, {})
    require(type(rules) is dict, "invalid permissions")
    if name in rules:
        return key is not None and rules[name] == key
    return legacy == origin or (grant["profile"] == owner_access.PROFILE
                                and owner_access.allowed(root, origin, "recipe:" + name))


def _chat_scope(root, origin, name, rule, key):
    grant = _chat_grant(root, name, rule)
    legacy = _grant_origin(grant)
    require(_enabled(root, _access_policy(root)[1], origin, name, key, grant, legacy), "unapproved chat")
    return legacy != origin


def chat_access(root, origin, change=None):
    """The owner can share only previously linked, pinned operations, not paths or new device grants."""
    import socket

    require(type(origin) is str and SHA.fullmatch(origin), "invalid origin")
    with fleet.transaction(root) as cfg:
        raw, data = _access_policy(root)
        registry = devices(cfg)
        rules = load(root / "recipes.json")
        rows, bindings = [], {}
        for name in sorted(rules):
            if rules[name].get("operation") not in {*compute.ARTIFACTS, "analysis"}:
                continue
            rule, key = _resolve(root, name, rules[name])
            op = rule["operation"]
            try:
                grant = _chat_grant(root, name, rule)
                legacy = _grant_origin(grant)
            except (FileNotFoundError, KeyError, ValueError, TypeError):
                continue
            peers = fleet.candidates(root, name, rule, registry)
            available = any(compute.device_state(dev) == "active" and fleet.permitted(dev, name, rule)
                            and dev["host"].casefold() != socket.gethostname().casefold()
                            and not any(r.get("local") for r in dev["routes"]) for dev in peers.values())
            bindings[name] = [key, legacy, fleet.placement(root, name), sorted(fleet.revision(d) for d in peers.values())]
            rows.append(dict(recipe=name, operation=op, available=available, files=len(rule["include"]),
                             enabled=_enabled(root, data, origin, name, key, grant, legacy), snapshot=rule["snapshot"]))
        require(len(rows) <= 64, "too many chat operations")

        def revision():
            return digest(json.dumps([origin, data, bindings, rows], sort_keys=True).encode())[:32]

        if change is not None:
            require(type(change) is dict and set(change) == {"recipe", "revision", "enabled"}
                    and change["revision"] == revision() and type(change["enabled"]) is bool
                    and type(change["recipe"]) is str and change["recipe"] in bindings, "stale chat grant")
            name, enabled = change["recipe"], change["enabled"]
            row = next(item for item in rows if item["recipe"] == name)
            require(enabled != row["enabled"] and (not enabled or row["available"]), "unavailable operation")
            data["generation"] = secrets.token_hex(16)
            data["chats"].setdefault(origin, {})[name] = bindings[name][0] if enabled else None
            fleet._publish(root / "chat-access.json", raw, data)
            require(data == _access_policy(root)[1], "grant readback failed")
            row["enabled"] = enabled
        return dict(revision=revision(), projects=rows)


def catalog(root, origin):
    """List explicitly disclosed operations only. No project reads, probes or queue mutations."""
    import socket

    require(SHA.fullmatch(origin), "invalid origin")
    projects = []
    with fleet.transaction(root) as cfg:
        lists = []
        for leaf in ("catalog-chats.json", "review-chats.json"):
            path = root / leaf
            lists.append(decode(fleet._read(path, private=True)) if os.path.lexists(path) else {})
        builds, reviews = lists
        policy = _access_policy(root)[1]
        registry = devices(cfg)
        rules = registered(root)
        for name in sorted((set(builds) | set(reviews)) & set(rules)):
            if not RECIPE.fullmatch(name):
                continue
            try:
                rule, key = _describe(root, rules, name)
                op = rule["operation"]
                review = op == "analysis"
                grant = (reviews if review else builds)[name]
                keys = {"snapshot"} if review else {"operation"}
                if not review and "source_name" not in rule:
                    keys.add("snapshot")
                if (type(grant) is not dict or set(grant) != {"session", "profile"} | keys
                        or any(grant[k] != rule[k] for k in keys)
                        or not _enabled(root, policy, origin, name, key, grant, _grant_origin(grant))):
                    continue
                count = sum(1 for dev in fleet.candidates(root, name, rule, registry).values()
                            if compute.device_state(dev) == "active" and fleet.permitted(dev, name, rule)
                            and dev["host"].casefold() != socket.gethostname().casefold()
                            and not any(r.get("local") for r in dev["routes"]))
                if count:
                    tool = "compute_review" if review else ("compute_auto" if "source_name" in rule else "compute_build")
                    projects.append(dict(recipe=name, operation=op, executor="agent" if review else "worker",
                                         tool=tool, allowed_devices=count))
                    if len(projects) == 64:
                        break
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                continue
    return dict(projects=projects)


def _chat_grant(root, name, rule):
    review = rule["operation"] == "analysis"
    require(review or (rule["operation"] in compute.ARTIFACTS and "source_name" not in rule),
            "not a pinned chat operation")
    keys = {"snapshot"} if review else {"operation", "snapshot"}
    path = root / ("review-chats.json" if review else "catalog-chats.json")
    grant = decode(fleet._read(path, private=True))[name]
    require(type(grant) is dict and set(grant) == {"session", "profile"} | keys
            and all(grant[k] == rule[k] for k in keys), "invalid chat grant")
    return grant


def _build_records(root, row, summary, approved):
    task = row["task_id"]
    attempt = summary["attempt"]
    require(TASK.fullmatch(task) and ID.fullmatch(attempt), "invalid task identity")
    directory = private(private(root / "results") / task)
    folder = private(directory / attempt)
    reservation = load(directory / "reservation.json")
    request = load(folder / "request.json")
    receipt = load(folder / "receipt.json")
    cleanup = load(folder / "cleanup.json")
    dev = approved[request["device"]]
    require(reservation["key"] == row["key"] and request["owner"] == dev["owner"]
            and all(request[k] == reservation[k] for k in ("attempt", "snapshot", "device", "owner"))
            and all(request[k] == receipt[k] for k in ("attempt", "snapshot", "operation", "sent_bytes"))
            and receipt["snapshot"] == row["snapshot"] and receipt["status"] == "done" and receipt["exit"] == 0
            and all(receipt[k] == summary[k] for k in ("sha256", "size", "attempt", "operation"))
            and summary["clean"] is True and cleanup["clean"] is True and cleanup["attempt"] == attempt,
            "different build")
    return folder, request, receipt


def _artifact(root, row, summary, approved):
    import hashlib
    import stat
    from hermes_compute.common.wire import RESULT_LIMIT

    folder, _, receipt = _build_records(root, row, summary, approved)
    path = folder / compute.ARTIFACTS[receipt["operation"]]
    require(path.resolve(strict=True) == path, "unsafe result file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as f:
        info = os.fstat(f.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and not info.st_mode & 0o077 and 0 < info.st_size == receipt["size"] <= RESULT_LIMIT,
                "unsafe result file")
        hasher = hashlib.sha256()
        for _ in range((info.st_size + 65535) // 65536):
            hasher.update(f.read(65536))
        require(not f.read(1) and hasher.hexdigest() == receipt["sha256"]
                and path.resolve(strict=True) == path and os.path.samestat(path.stat(), info) and path.stat().st_mtime_ns == info.st_mtime_ns, "artifact changed")
    return str(path)


def chat_build(root, board, name, origin, wait=0):
    return _wait_chat(root, board, name, origin, wait, build=True)


def chat_review(root, board, name, origin, wait=0):
    return _wait_chat(root, board, name, origin, wait, build=False)


def _wait_chat(root, board, name, origin, wait, *, build):
    require(type(wait) is int and 0 <= wait <= 180, "invalid review wait")
    reply = _chat_state(root, board, name, origin, build=build)
    deadline = time.monotonic() + wait
    while reply["status"] in ("ready", "running"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(1.0, remaining))
        try:
            # Never enqueue again, even if an owner changes a recipe during the wait.
            reply = _chat_state(root, board, name, origin, build=build, task=reply["task_id"])
        except BlockingIOError:
            continue
    return reply


def _chat_state(root, board, name, origin, *, build, task=None):
    """One immutable initiator per task. The shared status path never returns text."""
    require(RECIPE.fullmatch(name) and SHA.fullmatch(origin), "invalid review")
    with fleet.transaction(root) as cfg:
        declaration = load(root / "recipes.json")[name]
        require(declaration["operation"] in compute.ARTIFACTS if build else declaration["operation"] == "analysis",
                "incorrect executor")
        rule, key = _resolve(root, name, declaration)
        pin = rule["snapshot"]
        scoped = _chat_scope(root, origin, name, rule, key)
        approved = {k: dev for k, dev in fleet.candidates(root, name, rule, devices(cfg)).items()
                    if compute.device_state(dev) == "active" and fleet.permitted(dev, name, rule)}
        require(approved, "no applicable grant")
        if task is None:
            task = board.enqueue(name, pin, key, origin=origin, **({"scoped": True} if scoped else {}))
        row = board.get(task, origin=origin)
        require(row["recipe"] == name and row["key"] == key and row["snapshot"] == pin
                and row["task_id"] == task, "different review")
        summary = _summary(root, row)
        reply = dict(task_id=task, recipe=name, status=summary["status"])
        if reply["status"] != "done":
            return summary
        if build:
            require(summary["operation"] == rule["operation"], "changed operation")
            path = _artifact(root, row, summary, approved)
            _chat_scope(root, origin, name, rule, key)
            return dict(summary, file=path)
        _, _, request, _ = _agent_record(root, board, task)
        dev = approved[request["device"]]
        require(request["endpoint"] == agent_runs.binding(dev) and request["key"] == key
                and request["snapshot"] == pin and request["owner"] == dev["owner"]
                and summary["operation"] == "analysis" and summary["attempt"] == request["attempt"],
                "different review")
        result = analysis_result(root, board, task)
        require(result["status"] == "done" and result["sha256"] == summary["sha256"]
                and len(result["output"].encode()) == summary["size"], "unverified review")
        _chat_scope(root, origin, name, rule, key)
        return dict(reply, analysis_text=result["output"], sha256=result["sha256"])


def reconcile_agent(root, board, task):
    """Resolve only an existing run. Never re-claim or retroactively complete a lost lease."""
    row, folder, request, run_id = _agent_record(root, board, task)
    require(row["status"] == "blocked", "not blocked")
    if not os.path.lexists(folder / "cleanup.json"):
        device = devices(load(root / "devices.json"))[request["device"]]
        require(agent_runs.binding(device) == request["endpoint"], "recovery endpoint changed")
        require("launch" not in device["profile"]["peer"], "session recovery requires owner review")
        report = partial(compute_log.record, root, task=task, attempt=request["attempt"])
        agent_runs.collect(agent_transport(device), folder, request, run_id, threading.Event(), report)
    result = analysis_result(root, board, task)
    result.pop("output")
    return result


def _summary(root, row):
    task = row["task_id"]
    require(TASK.fullmatch(task) and RECIPE.fullmatch(row["recipe"]), "invalid record")
    result = {k: row[k] for k in ("task_id", "recipe", "status")}
    if row["status"] == "ready" and row.get("reason") == "no_online_device":
        result["reason"] = row["reason"]
    if row["status"] == "done":
        path = root / "results" / task / "summary.json"
        if path.is_file():
            info = load(path)
            if info.get("snapshot") == row["snapshot"] and info.get("key") == row["key"]:
                result.update({k: info[k] for k in ("operation", "attempt", "sha256", "size", "clean")})
    return result


def _recover(args, device, claim, board, lost, report=None):
    attempt = claim["attempt"]
    folder = args.output / attempt
    require(folder.resolve() == folder and not (folder / "cleanup.json").exists(), "unconfirmed session")
    active = load(folder / "active.json")
    saved = load(folder / "request.json")
    require(
        active["attempt"] == saved["attempt"] == attempt
        and saved["device"] == device["id"]
        and saved["operation"] == args.operation
        and saved["snapshot"] == args.expected_snapshot,
        "unrelated attempt",
    )
    recover = argparse.Namespace(
        action="recover", output=args.output, route=saved["route"], attempt=attempt
    )
    # Never call run or change routes after an ambiguous disconnect. The peer
    # must still own the same attempt, and confirm() rechecks the full receipt.
    for delay in (1, 3, 7):
        require(not lost.wait(delay), "lost claim")
        board.heartbeat(claim)
        try:
            return compute.request(recover, device)
        except (EOFError, ConnectionError) as exc:
            if report:
                report("recover_retry", exc)
            continue
        except ValueError as exc:
            # The Windows worker can reject a concurrent recovery with this
            # frame while the initial worker still owns the attempt lock.
            # Retry only recovery of this existing attempt, within this budget.
            if device["os"] != "windows" or str(exc) != "worker error: PermissionError":
                raise
            if report:
                report("recover_retry", exc)
    raise RuntimeError("delivery unknown")


def _reserve(root, claim, device, host_keys, *, managed=False):
    # A lost lease must never turn into a second launch. The worker has no
    # authority to change this journal, which lives on the controller only.
    results = root / "results"
    results.mkdir(mode=0o700, exist_ok=True)
    directory = private(results) / claim["task_id"]
    directory.mkdir(mode=0o700, exist_ok=False)
    compute.save(
        directory / "reservation.json",
        dict(
            device=device["id"],
            owner=device.get("owner"),
            key=claim["key"],
            snapshot=claim["snapshot"],
            attempt=claim["attempt"],
            host_keys=sorted(map(list, host_keys)),
            **({"managed": True} if managed else {}),
        ),
    )
    # save() fsyncs the task directory; persist the parent directory entries as well.
    for parent in (results, root):
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def managed_session(device, text, attempt):
    from hermes_compute.agents.managed_session import open_session

    return open_session(device, text, attempt)


def _check_analysis_policy(root, cfg, device, claim):
    chosen = device["id"]
    current, key = recipe(root, claim["recipe"])
    require(devices(cfg).get(chosen) == device
            and fleet.placement(root, claim["recipe"]) in ("auto", chosen)
            and key == claim["key"], "agent permission changed")
    if "origin" in claim:
        _chat_scope(root, claim["origin"], claim["recipe"], current, key)


def _closed_session(row, attempt, answer):
    return (type(row) is dict and row.get("attempt") == attempt
            and row.get("removed") is True and row.get("free") is True
            and type(row.get("left")) is int and row["left"] == 0
            and type(row.get("exit")) is int and row["exit"] == 0
            and isinstance(answer, str) and SHA.fullmatch(answer) is not None
            and row.get("answers") == [answer] and type(row.get("rows")) is dict
            and row["rows"].get("user") == row["rows"].get("assistant") == 1
            and not row["rows"].get("tool"))


def _managed_run(root, directory, claim, rule, device, lost, report, text, stop):
    attempt = claim["attempt"]
    with managed_session(device, text, attempt) as supervisor:
        supervisor.client.check()
        require(not lost.is_set() and not (stop and stop.is_set()), "scheduler stopped")
        with fleet.transaction(root) as cfg:
            _check_analysis_policy(root, cfg, device, claim)
            require(agent_runs.prepare(rule, claim, device) == text, "changed input")
        receipt = agent_runs.execute(supervisor.client, text, directory, claim, device, lost, report)
    closed = supervisor.closed
    require(_closed_session(closed, attempt, receipt["sha256"]), "unconfirmed session closure")
    compute.save(directory / attempt / "session-close.json", closed)
    return receipt


def _execute(root, board, claim, rule, device, report, *, analysis=None, shutdown=None):
    directory = root / "results" / claim["task_id"]
    stop = threading.Event()
    lost = threading.Event()

    def renew():
        while not stop.wait(30):
            try:
                board.heartbeat(claim)
            except Exception as exc:
                lost.set()
                report("heartbeat", exc)
                return

    args = argparse.Namespace(
        action="run",
        route=rule.get("selected_route"),
        operation=rule["operation"],
        expected_snapshot=rule["snapshot"],
        scheduled_attempt=claim["attempt"],
        source_name=rule.get("source_name"),
        source_identity=rule.get("source_identity"),
        project=Path(rule["project"]),
        include=rule["include"],
        output=directory,
    )
    board.heartbeat(claim)
    thread = threading.Thread(target=renew, daemon=True)
    thread.start()
    try:
        if rule["operation"] == "analysis":
            client, text = analysis
            if client is None:
                receipt = _managed_run(root, directory, claim, rule, device, lost, report, text, shutdown)
            else:
                receipt = agent_runs.execute(client, text, directory, claim, device, lost, report)
        else:
            try:
                receipt = compute.request(args, device)
            except (EOFError, ConnectionError) as exc:
                report("disconnect", exc)
                receipt = _recover(args, device, claim, board, lost, report)
                report("recovered", receipt=receipt)
    finally:
        stop.set()
        thread.join()
    require(not lost.is_set(), "lost claim")
    return receipt


def _finish(root, board, claim, rule, receipt):
    directory = root / "results" / claim["task_id"]
    require(
        receipt["status"] == "done"
        and receipt["clean"] is True
        and type(receipt["exit"]) is int
        and receipt["exit"] == 0
        and receipt["snapshot"] == claim["snapshot"]
        and receipt["operation"] == rule["operation"]
        and receipt["attempt"] == claim["attempt"]
        and ID.fullmatch(receipt["attempt"])
        and SHA.fullmatch(receipt["sha256"])
        and type(receipt["size"]) is int
        and receipt["size"] > 0,
        "unconfirmed result",
    )
    proof = {
        k: receipt[k]
        for k in ("status", "clean", "exit", "snapshot", "operation", "attempt", "sha256", "size")
    }
    summary = dict(proof, key=claim["key"])
    duration = receipt.get("worker_elapsed_ms")
    if rule["operation"] in OPERATIONS and compute.valid_duration(duration):
        summary.update(worker_elapsed_ms=duration, workload=_workload(claim["recipe"], rule))
    compute.save(directory / "summary.json", summary)
    board.finish(claim, proof)


def _host_keys(device):
    keys = {
        (kind, device[kind].strip().rstrip(".").casefold())
        for kind in ("id", "host", "owner")
        if device.get(kind)
    }
    keys.update(
        (kind, route[kind].casefold())
        for route in device.get("routes", ())
        for kind in ("target", "trust", "alias")
        if kind in route
    )
    peer = device.get("profile", {}).get("peer")
    if peer:
        keys.add(("target", peer["address"]))
    return keys


def _host_group(keys, registry):
    if not keys:
        return set()
    keys = set(keys)
    peers = [_host_keys(device) for device in registry.values()]
    while peers:
        others = []
        for peer in peers:
            if keys.isdisjoint(peer):
                others.append(peer)
            else:
                keys.update(peer)
        if len(others) == len(peers):
            break
        peers = others
    return keys


def _confirmed_cleanup(folder, entry):
    attempt = entry["attempt"]
    directory = folder / attempt
    cleanup = directory / "cleanup.json"
    if not os.path.lexists(cleanup):
        return False
    proof = load(cleanup)
    if proof.get("attempt") != attempt or proof.get("clean") is not True:
        return False
    request = load(directory / "request.json")
    if entry.get("managed"):
        closed = directory / "session-close.json"
        if (request.get("operation") != "analysis" or not os.path.lexists(closed)
                or not _closed_session(load(closed), attempt, proof.get("sha256"))):
            return False
    if request.get("operation") == "analysis":
        peer = load(directory / "peer.json")
        run_id = proof.get("run_id")
        if not (
            type(run_id) is str and agent_runs.RUN.fullmatch(run_id)
            and peer == dict(request, run_id=run_id) and request["key"] == entry["key"]
            and proof.get("workspace") is False
            and proof.get("status") in ("done", "failed", "cancelled")
        ):
            return False
    return all(
        k in request and request[k] == entry[k] for k in ("device", "owner", "snapshot", "attempt")
    )


def _reserved_hosts(root, registry, *, active=()):
    results = root / "results"
    busy = set()
    if not os.path.lexists(results):
        return busy
    for folder in private(results).iterdir():
        if not TASK.fullmatch(folder.name) or folder.name in active:
            continue
        reservation = private(folder) / "reservation.json"
        if not os.path.lexists(reservation):
            continue  # interrupted before the first request could leave the controller
        entry = load(reservation)
        attempt = entry.get("attempt")
        summary = folder / "summary.json"
        if os.path.lexists(summary):
            proof = load(summary)
            if (
                proof.get("status") == "done"
                and proof.get("clean") is True
                and ID.fullmatch(proof.get("attempt", ""))
                and all(proof[k] == entry[k] for k in ("key", "snapshot"))
                and (attempt is None or proof["attempt"] == attempt)
            ):
                continue
        if "host_keys" in entry:
            keys = entry["host_keys"]
            require(
                ID.fullmatch(attempt or "")
                and isinstance(keys, list)
                and keys
                and all(
                    isinstance(pair, list)
                    and len(pair) == 2
                    and all(isinstance(field, str) and field for field in pair)
                    for pair in keys
                ),
                "invalid host reservation",
            )
            keys = set(map(tuple, keys))
            if not _confirmed_cleanup(folder, entry):
                busy.update(keys)
        else:
            require(entry["device"] in registry, "unresolved legacy host reservation")
            busy.update(_host_keys(registry[entry["device"]]))
    return busy


def reserved_devices(root, registry):
    busy = _host_group(_reserved_hosts(root, registry), registry)
    return {key for key, device in registry.items() if not busy.isdisjoint(_host_keys(device))}


def _assign(root, board, registry, row, busy=frozenset(), stop=None, *, slots=None):
    task = row["task_id"]
    require(TASK.fullmatch(task), "invalid task")
    try:
        rule, key = recipe(root, row["recipe"])
        require(row["snapshot"] == rule["snapshot"] and row["key"] == key, "changed recipe")
        candidates = fleet.candidates(root, row["recipe"], rule, registry)
        allowed = {k: item for k, item in candidates.items() if busy.isdisjoint(_host_keys(item))}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        if stop is not None and stop.is_set():
            return None
        compute_log.record(root, "policy_changed", exc, task=task)
        board.block(board.claim(task), "policy_changed")
        return dict(status="blocked", task_id=task)

    def waiting(offline=False):
        if board is not None and (offline or row.get('reason') == 'no_online_device'):
            board.observe_offline(task, offline)
        return None

    if not allowed:
        return waiting()
    report = partial(compute_log.record, root, task=task)
    estimate = None
    if rule["operation"] == "analysis":
        choice = _agent_choice(allowed, row["recipe"], rule, report)
    else:
        choice, estimate = _choose_build(root, row["recipe"], rule, allowed, report, board=board)
    if stop is not None and stop.is_set():
        return None
    chosen = choice["selected"]
    if chosen is None:
        reasons = choice.get('reasons', {})
        offline = candidates.keys() == reasons.keys() and all(
            codes in (['unavailable'], ['link_down']) for codes in reasons.values()
        )
        return waiting(offline)
    if rule["operation"] != "analysis":
        if row.get("automatic") and "source_name" in rule:
            from hermes_compute.platform import meters

            # Never move work to this host implicitly. An unfavorable plan stays unclaimed.
            if decide(rule, meters.sample(root), choice, estimate)["decision"] != "remote":
                return waiting()
        if choice.get("route"):
            rule = dict(rule, selected_route=choice["route"])
    device = allowed[chosen]
    keys = _host_group(_host_keys(device), registry)
    if stop is not None and stop.is_set():
        return None
    if slots is not None:
        try:
            _take_slots(slots, root, keys)
        except BlockingIOError:
            return waiting()
    claim = fleet.claim_current(root, board, task, row["recipe"], device, rule)
    if claim is None:
        return waiting()
    return row, claim, rule, chosen, device, keys


def _block_assignment(board, claim, reason, report):
    try:
        board.block(claim, reason)
    except (BlockingIOError, RuntimeError) as exc:
        report("block", exc)
        return dict(status="reconcile_required", task_id=claim["task_id"])
    return dict(status="blocked", task_id=claim["task_id"])


def _run_assignment(root, board, row, claim, rule, chosen, device, host_keys, *, stop=None):
    task = row["task_id"]
    report = partial(compute_log.record, root, task=task, attempt=claim["attempt"], device=chosen)
    if stop is not None and stop.is_set():
        report("scheduler_stopped_before_launch")
        return _block_assignment(board, claim, "scheduler_stopped_before_launch", report)
    stage, receipt = "reserve", None
    try:
        require(
            all(row[k] == claim[k] for k in ("key", "snapshot", "task_id", "recipe")),
            "claim changed",
        )
        analysis = None
        if "origin" not in claim:
            _require_public_submission(root, claim["recipe"], rule)
        if rule["operation"] == "analysis":
            stage = "agent_preflight"
            text = agent_runs.prepare(rule, claim, device)
            managed = "launch" in device["profile"]["peer"]
            client = None if managed else agent_transport(device)
            if client is not None:
                client.check()
            require(not (stop and stop.is_set()), "scheduler stopped")
            analysis = client, text
            # Reserve before opening a temporary Gateway. Recheck after its slow start.
            with fleet.transaction(root) as cfg:
                _check_analysis_policy(root, cfg, device, claim)
                stage = "reserve"
                _reserve(root, claim, device, host_keys, managed=managed)
        elif "origin" in claim:
            with fleet.transaction(root) as cfg:
                current, key = recipe(root, claim["recipe"])
                require(key == claim["key"] and devices(cfg).get(chosen) == device
                        and fleet.placement(root, claim["recipe"]) in ("auto", chosen), "build revoked")
                _chat_scope(root, claim["origin"], claim["recipe"], current, key)
                _reserve(root, claim, device, host_keys)
        else:
            _reserve(root, claim, device, host_keys)
        stage = "execute"
        receipt = _execute(root, board, claim, rule, device, report, analysis=analysis, shutdown=stop)
        stage = "finish"
        _finish(root, board, claim, rule, receipt)
    except Exception as exc:
        report(stage, exc, receipt=receipt, sample=receipt)
        return _block_assignment(board, claim, "reconcile_required", report)
    return dict(status(root, board, task), selected=chosen)


def once(root, board, registry, stop=None):
    board = _SchedulerQueue(board)
    ready = board.ready()
    busy = _host_group(_reserved_hosts(root, registry), registry) if ready else set()
    for row in ready:
        if stop is not None and stop.is_set():
            break
        with ExitStack() as slots:
            assignment = _assign(root, board, registry, row, busy, stop, slots=slots)
            if isinstance(assignment, dict):
                return assignment
            if assignment is not None:
                return _run_assignment(root, board, *assignment, stop=stop)
    return dict(status="waiting" if ready else "empty")


@contextmanager
def scheduler_lock(root):
    fd = os.open(private(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def watching(root):
    try:
        with scheduler_lock(root):
            return False
    except BlockingIOError:
        return True


class _SchedulerQueue:
    """The native adapter rejects concurrent flock calls, including our own threads."""

    def __init__(self, board):
        self.board = board
        self.guard = threading.Lock()
        self.busy = getattr(type(board), "Busy", ())

    def __getattr__(self, name):
        method = getattr(self.board, name)

        def call(*args):
            until = time.monotonic() + 1
            with self.guard:
                while True:
                    try:
                        return method(*args)
                    except self.busy:
                        if time.monotonic() >= until:
                            raise
                        time.sleep(0.025)

        return call


def _report(outcome):
    if outcome["status"] not in ("empty", "waiting", "busy"):
        print(json.dumps(outcome), flush=True)


def _watch_parallel(root, board, stop, interval, parallelism, prune_at):
    from hermes_compute.projects.project_dispatch import IdleSync
    sync = IdleSync(root)
    board = _SchedulerQueue(board)
    running = {}
    with ThreadPoolExecutor(max_workers=parallelism) as pool:
        while not stop.is_set():
            prune_at = compute_log.maintain(root, prune_at)
            for future in tuple(running):
                if future.done():
                    _report(future.result())
                    del running[future]
            try:
                if len(running) < parallelism:
                    registry = devices(load(root / "devices.json"))
                    ready = board.ready()
                    if not ready and not running and not stop.is_set():
                        sync.tick(time.monotonic())
                    active = {task for task, _keys in running.values()}
                    busy = _reserved_hosts(root, registry, active=active) if ready else set()
                    for _, keys in running.values():
                        busy.update(keys)
                    busy = _host_group(busy, registry)
                    for row in ready:
                        if stop.is_set() or len(running) == parallelism:
                            break
                        with ExitStack() as slots:
                            assignment = _assign(root, board, registry, row, busy, stop, slots=slots)
                            if assignment is None:
                                continue
                            if isinstance(assignment, dict):
                                _report(assignment)
                                continue
                            keys = assignment[-1]
                            future = pool.submit(_run_assignment, root, board, *assignment, stop=stop)
                            future.add_done_callback(lambda _, held=slots.pop_all(): held.close())
                        running[future] = row["task_id"], keys
                        busy.update(keys)
            except BlockingIOError:
                pass  # another queue client may hold the nonblocking Kanban lock
            stop.wait(interval)
        for future in running:
            _report(future.result())


def watch(root, board, stop, interval, *, parallelism=1):
    require(2 <= interval <= 300, "invalid interval")
    require(type(parallelism) is int and 1 <= parallelism <= 32, "invalid parallelism")
    with scheduler_lock(root):
        prune_at = compute_log.maintain(root, 0)
        if parallelism > 1:
            _watch_parallel(root, board, stop, interval, parallelism, prune_at)
            return {"status": "stopped"}
        from hermes_compute.projects.project_dispatch import IdleSync
        sync = IdleSync(root)
        while not stop.is_set():
            prune_at = compute_log.maintain(root, prune_at)
            try:
                outcome = once(root, board, devices(load(root / "devices.json")), stop)
            except BlockingIOError:
                outcome = {"status": "busy"}
            _report(outcome)
            if outcome['status'] == 'empty' and not stop.is_set():
                sync.tick(time.monotonic())
            if stop.wait(interval):
                break
    return {"status": "stopped"}


def _metrics(stats):
    import math

    return {
        k: v
        for k in (
            "cpu_pct",
            "gpu_pct",
            "ram_free",
            "ram_total",
            "disk_free",
            "cpu_c",
            "gpu_c",
            "sampled_at",
        )
        if type(v := stats.get(k)) in (int, float) and 0 <= v <= 2**60 and math.isfinite(v)
    }


def _describe(root, rules, name):
    # Never read project contents just to display a dashboard.
    raw = rules[name]
    if raw is None:
        raw = load(root / "sources" / (name + ".json"))["entry"]
    if raw.get("operation") == "auto":
        op, _ = source_scope(name, raw["include"])
        return dict(raw, operation=op, source_name=name), None
    return _resolve(root, name, raw)


def _link_fields(values, route):
    require(isinstance(values, dict) and values.get("route") == route and NAME.fullmatch(route),
            "link route changed")
    limits = {"connect_ms": (0, 60000), "rtt_ms": (0, 60000), "upload_mbps": (1, 1000000),
              "download_mbps": (1, 1000000), "bytes_each": (1, 2 << 20)}
    require(all(type(values.get(k)) is int and low <= values[k] <= high
                for k, (low, high) in limits.items()), "invalid link measurement")
    return dict(route=route, **{k: values[k] for k in limits})


def _link_samples(record, route, revision, now):
    if not isinstance(record, dict) or record.get("revision") != revision or record.get("route") != route:
        return []
    values = record.get("samples_raw", [])
    if not isinstance(values, list):
        return []
    return [row for row in values[-5:] if isinstance(row, list) and len(row) == 3
            and all(type(n) is int for n in row) and 0 <= now - row[0] < 3600
            and all(0 < n <= 1000000 for n in row[1:])]


def _link_public(record, route, now):
    result = dict(_link_fields(record, route), measured_at=record["measured_at"])
    samples = _link_samples(record, route, record["revision"], now)
    if len(samples) >= 2:
        _, up, down = zip(*samples)
        spread = max(round(100 * (max(series) - min(series)) / max(series)) for series in (up, down))
        result["variation"] = dict(samples=len(samples), spread_pct=spread)
    return result


def saved_link(root, dev, route):
    """Only a fresh observation for this registration and route may inform a choice."""
    try:
        path = root / "links" / (dev["id"] + ".json")
        if not path.exists():
            return None
        private(path.parent)
        record = decode(fleet._read(path, private=True))
        stamp = record["measured_at"]
        if (type(stamp) is int and 0 <= time.time() - stamp < 3600
                and record["revision"] == fleet.revision(dev) and record["route"] == route):
            return _link_public(record, route, time.time())
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return None


def _take_slots(stack, root, keys):
    # Hold the same physical slot from before claim until completion, including Agent preflight.
    # A slow measurement never holds the registry lock while waiting for the network.
    folder = root / "slots"
    folder.mkdir(mode=0o700, exist_ok=True)
    private(folder)
    for key in sorted(value for kind, value in keys if kind == "id"):
        require(NAME.fullmatch(key), "invalid device slot")
        fd = os.open(folder / key, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and not info.st_mode & 0o077, "invalid device slot")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def measure_device(root, key, revision):
    import socket

    require(NAME.fullmatch(key) and ID.fullmatch(revision), "invalid device reference")
    with ExitStack() as slots:
        with fleet.transaction(root) as cfg:
            registry = devices(cfg)
            dev = registry[key]
            require(compute.device_state(dev) == "active" and fleet.revision(dev) == revision
                    and compute.profile_mode(dev) != "inference"
                    and dev["host"].casefold() != socket.gethostname().casefold()
                    and not any(r.get("local") for r in dev["routes"]), "unavailable device")
            _take_slots(slots, root, _host_group(_host_keys(dev), registry))
            require(key not in reserved_devices(root, registry), "reserved worker")
            route = compute.available_route(dev)
            require(route is not None, "no active route")
            folder = root / "links"
            folder.mkdir(mode=0o700, exist_ok=True)
            path = private(folder) / (key + ".json")
            previous = None
            if os.path.lexists(path):
                previous = decode(fleet._read(path, private=True))
                path.unlink()
                fleet._sync_directory(folder)
        measured = compute.measure_link(dev, route, deadline=time.monotonic() + 18)
        now = int(time.time())
        samples = _link_samples(previous, route, revision, now)[-4:]
        record = dict(_link_fields(measured, route), measured_at=now, revision=revision, samples_raw=samples)
        samples.append([now, record["upload_mbps"], record["download_mbps"]])
        with fleet.transaction(root) as cfg:
            current = devices(cfg)
            require(current.get(key) == dev and compute.available_route(dev) == route
                    and key not in reserved_devices(root, current), "changed during measurement")
            fleet._publish(path, None, record)
            require(decode(fleet._read(path, private=True)) == record, "unconfirmed link")
        return dict(_link_public(record, route, now), id=key, revision=revision)


def _dashboard_history(board, *, optional=False):
    # Queue and telemetry are independent GETs. Retry only the local read,
    # never a remote probe, job submission, claim or other mutation.
    for attempt in range(5):
        try:
            return board.recent()
        except board.Busy:
            if attempt == 4:
                if optional:
                    return None
                raise
            time.sleep(0.05)


def monitor(root, board):
    import socket

    from hermes_compute.platform import meters
    from hermes_compute.controller import model_task
    from hermes_compute.agents.managed_session import preflight

    deadline = time.monotonic() + 10
    registry = devices(load(root / "devices.json"))
    recent = _dashboard_history(board, optional=True) if board is not None else None
    plans = {}
    cards = []
    pending = []
    local = dict(host=socket.gethostname(), metrics=_metrics(meters.sample(root)))
    catalogs = {}
    excluded = reserved_devices(root, registry)
    readings, failures = compute.probe_workers(
        {k: v for k, v in registry.items() if k not in excluded},
        deadline=time.monotonic() + 7,
        monitor=True,
        report=partial(compute_log.record, root),
    )
    failures.update({k: ["unconfirmed"] for k in excluded})
    for key, dev in registry.items():
        if failures.get(key) == ["local_reserved"]:
            continue
        if compute.device_state(dev) == "pending":
            pending.append(fleet.public(dev))
            continue
        row = readings.get(key)
        mode = compute.profile_mode(dev)
        card = dict(
            mode=mode,
            permissions=profiles.permissions(dev.get("profile", {})),
            revision=fleet.revision(dev),
            id=key,
            host=dev["host"],
            os=dev["os"],
            route=dev["routes"][0]["name"],
            status="paused"
            if compute.device_state(dev) == "paused"
            else ("unchecked" if failures.get(key) == ["unchecked"] else "offline"),
            metrics={},
            operations=[],
        )
        if row:
            try:
                stats = row["resources"]
                limits = profiles.agent_reasons if mode == "agent" else profiles.reasons
                denied = meters.reasons(stats) + limits(dev.get("profile", {}), stats)
                link = row["connection"]
                if dev.get("profile", {}).get("route_links"):
                    card["route"] = link["route"]
                stale = any(r.startswith("time_") for r in denied)
                if stale or any(r.endswith("_unknown") for r in denied):
                    compute_log.record(root, "telemetry", device=key, sample=row, reasons=denied)
                state = (
                    "stale"
                    if stale
                    else "busy"
                    if row["attempts"]
                    else "limited"
                    if denied or row["reasons"] or link["blocked"]
                    else "ready"
                )
                card.update(
                    status=state,
                    metrics={} if stale else _metrics(stats),
                    operations=[op for op in OPERATIONS if op in row["operations"]],
                    connect_ms=link["connect_ms"],
                )
            except (TypeError, KeyError, AttributeError, ValueError) as exc:
                compute_log.record(root, "invalid_probe", exc, device=key, sample=row)
                card.update(status="unchecked")
        if key in excluded and compute.device_state(dev) == "active":
            card.update(status="reserved")
        if mode in ("agent", "compute-agent") and row:
            if mode == "agent":
                card["operations"] = []
            card["operations"].append("analysis")
        if mode == "monitor" and row and card["status"] in ("ready", "limited", "busy"):
            card.update(status="monitor", operations=[])
        if mode == "inference" and compute.device_state(dev) == "active":
            card.update(status="inference")
        current = bool(row and card['status'] not in ('stale', 'unchecked', 'offline', 'reserved', 'paused'))
        if current and row and row.get('hermes_detected') is True:
            card['agent_check'] = 'detected'
        launch = dev.get('profile', {}).get('peer', {}).get('launch')
        if launch and mode in ('agent', 'compute-agent'):
            # The local provider is independent of whether the remote machine is online.
            endpoint = (launch['model'], launch['model_port'])
            if endpoint not in catalogs and time.monotonic() + 1.6 < deadline:
                catalogs[endpoint] = model_task.discover(dict(model=endpoint[0], port=endpoint[1]), activity=False)
            catalog = catalogs.get(endpoint)
            if catalog:
                local.setdefault('model_inventory', dict(catalog, running=False))
            if current and row:
                card['agent_check'] = 'unverified'
                if (catalog and card['status'] == 'ready' and row['connection']['route'] == launch['route']):
                    card['agent_check'] = preflight(dev, deadline=deadline, model_present=catalog['approved'])
        inventory = row.get('model_inventory') if current and row else None
        if type(inventory) is dict:
            names = inventory.get('names')
            if (inventory.get('state') in ('online', 'unknown', 'empty', 'offline')
                    and type(names) is list and len(names) <= 8 and bool(names) == (inventory['state'] == 'online')
                    and all(type(n) is str and model_task.MODEL.fullmatch(n) for n in names)
                    and type(inventory.get('approved')) is bool and (not inventory['approved'] or names)
                    and (inventory.get('busy') is None or inventory['busy'] is True)):
                card['model_inventory'] = dict(names=names, state=inventory['state'], approved=inventory['approved'],
                                               busy=inventory.get('busy'), running=model_task.running(root, key))
                if row and type(row.get('project_agent')) is bool:
                    ready = (row['project_agent'] and inventory['approved'] and not inventory.get('busy')
                             and not card['model_inventory']['running'] and card['status'] == 'ready')
                    card['agent_check'] = 'prepared' if ready else 'unavailable'
        model = row.get('local_model') if current and row and 'model_inventory' not in row else None
        if (type(model) is dict and type(model.get('name')) is str and model_task.MODEL.fullmatch(model['name'])
                and type(model.get('available')) is bool):
            card['local_model'] = dict(name=model['name'], available=model['available'], running=model_task.running(root, key))
        link_info = saved_link(root, dev, card["route"])
        if link_info is not None:
            card["link"] = link_info
        cards.append(card)
    # Without history we cannot safely advertise plans or existing task IDs.
    if recent is None:
        return dict(server=local, devices=cards, pending=pending, plans={}, checked=int(time.time()))
    rules = registered(root)
    for name in rules:
        require(RECIPE.fullmatch(name), "invalid recipe")
        try:
            rule, key = _describe(root, rules, name)
            allowed = fleet.candidates(root, name, rule, registry)
            costs = _cost_inputs(root, name, rule, allowed) if rule["operation"] in OPERATIONS else {}
            if costs and not costs["estimates"] and len(allowed) > 1:
                _add_history(costs, root, name, rule, allowed, recent)
            answer = compute.rank_workers(
                allowed,
                {k: r for k, r in readings.items() if k in allowed},
                {k: r for k, r in failures.items() if k in allowed},
                rule["operation"],
                rule["snapshot"],
                rule.get("source_name"),
                rule["include"],
                analysis_name=name if rule["operation"] == "analysis" else None,
                **costs,
            )
            reasons = answer["reasons"]
            for k in registry:
                if k not in allowed:
                    reasons[k] = ["not_assigned"]
                elif k in readings and "worker_refusal" in reasons.get(k, []):
                    for code in (
                        "on_battery",
                        "ac_unknown",
                        "isolation",
                        "game_active",
                        "model_active",
                        "game_unknown",
                        "model_unknown",
                    ):
                        if code in readings[k]["reasons"] and code not in reasons[k]:
                            reasons[k].insert(0, code)
            existing = next(
                (
                    x["task_id"]
                    for x in recent
                    if key
                    and x["key"] == key
                    and x["recipe"] == name
                    and x["snapshot"] == rule["snapshot"]
                ),
                None,
            )
            plans[name] = dict(
                operation=rule["operation"],
                files=len(rule["include"]),
                pinned=bool(key),
                selected=answer["selected"],
                assignment=fleet.placement(root, name),
                reasons=reasons,
                existing=existing,
            )
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            compute_log.record(root, "invalid_recipe", exc)
            plans[name] = dict(error="invalid_recipe")
    return dict(server=local, devices=cards, pending=pending, plans=plans, checked=int(time.time()))


def overview(root, board):
    names = sorted(registered(root))
    require(all(RECIPE.fullmatch(name) for name in names), "bad recipes")
    tasks = []
    for row in _dashboard_history(board):
        summary = _summary(root, row)
        directory = root / "results" / row["task_id"]
        reserved = directory / "reservation.json"
        if reserved.is_file():
            try:
                data = load(reserved)
                if (
                    data["key"] == row["key"]
                    and data["snapshot"] == row["snapshot"]
                    and NAME.fullmatch(data["device"])
                ):
                    summary["device"] = data["device"]
                    summary["started"] = int(reserved.stat().st_mtime)
                    if row["status"] == "done" and summary.get("clean"):
                        cleanup = directory / summary["attempt"] / "cleanup.json"
                        if cleanup.is_file() and cleanup.resolve() == cleanup:
                            summary["finished"] = int(cleanup.stat().st_mtime)
            except (ValueError, KeyError, TypeError, OSError) as exc:
                compute_log.record(root, "reservation", exc, task=row["task_id"])
        tasks.append(summary)
    return dict(watching=watching(root), recipes=names, tasks=tasks)


def open_queue(factory, path):
    # The panel may still hold the short database lock when watch starts.
    # Only initialization is retried, never a claim, submission or remote job.
    for _ in range(20):
        try:
            return factory(path)
        except factory.Busy:
            time.sleep(0.1)
    return factory(path)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    registration = sub.add_parser("register")
    registration.add_argument("name")
    registration.add_argument("--project", required=True, type=Path)
    registration.add_argument("--include", required=True, nargs="+")
    registration.add_argument("--devices", required=True, nargs="+")
    for action in ("submit", "status", "retry", "plan", "auto", "analysis-result", "reconcile-agent", "chat-review", "chat-build"):
        cmd = sub.add_parser(action)
        cmd.add_argument("value")
        if action in ("chat-review", "chat-build"):
            cmd.add_argument("--wait", type=int, default=0)
    sub.add_parser("once")
    sub.add_parser("overview")
    sub.add_parser("chat-catalog")
    sub.add_parser("chat-identify")
    sub.add_parser("chat-access")
    sub.add_parser("chat-permission")
    sub.add_parser("monitor")
    meter = sub.add_parser("measure-link")
    meter.add_argument("device")
    meter.add_argument("revision")
    watcher = sub.add_parser("watch")
    watcher.add_argument("--interval", type=int, default=10)
    watcher.add_argument("--parallelism", type=int, default=1)
    args = parser.parse_args()
    root = private(args.root)
    try:
        return _command(root, args)
    except Exception as exc:
        task = args.value if args.action == "status" else None
        compute_log.record(root, args.action, exc, task=task)
        raise


def _command(root, args):
    agent_runs.take_credentials()
    if args.action == "chat-identify":
        # Local trusted caller only; never exposed as a tool or dashboard command.
        raw = sys.stdin.buffer.read(8193)
        require(len(raw) <= 8192, "identity envelope too large")
        identity = decode(raw)
        require(set(identity) == {"profile", "session", "source"}, "invalid identity envelope")
        return dict(origin=owner_access.identify(root, **identity))
    if args.action == "measure-link":
        return measure_device(root, args.device, args.revision)
    if args.action == "chat-catalog":
        return catalog(root, sys.stdin.read(65))
    if args.action in ("chat-access", "chat-permission"):
        payload = decode(sys.stdin.buffer.read(1025))
        origin = payload.pop("origin")
        if args.action == "chat-access":
            require(not payload, "invalid read request")
            return chat_access(root, origin)
        return chat_access(root, origin, payload)
    if args.action == "register":
        registry = devices(load(root / "devices.json"))
        require(set(args.devices) <= registry.keys(), "unknown worker")
        return register_sources(root, args.name, args.project, args.include, args.devices)
    # Do this before importing any part of Hermes. Never share profile or board
    # metadata with the calling chat. Keep SSH user configuration on the controller.
    for key in list(os.environ):
        if key.startswith(("HERMES_", "XDG_")):
            del os.environ[key]
    for key, leaf in [
        ("HOME", "home"),
        ("HERMES_HOME", "profile"),
        ("HERMES_KANBAN_HOME", "kanban-home"),
        ("HERMES_RUNTIME_DIR", "runtime"),
        ("XDG_CACHE_HOME", "cache"),
        ("TMPDIR", "tmp"),
    ]:
        folder = root / leaf
        folder.mkdir(mode=0o700, exist_ok=True)
        os.environ[key] = str(private(folder))
    from hermes_compute.controller.compute_kanban import Queue

    if args.action == "monitor":
        try:
            board = Queue(private(root / "board"))
        except Queue.Busy:
            board = None
        return monitor(root, board)
    board = open_queue(Queue, private(root / "board"))
    if args.action in ("plan", "auto"):
        return automatic(
            root, board, args.value, devices(load(root / "devices.json")), enqueue=args.action == "auto"
        )
    if args.action == "chat-build":
        return chat_build(root, board, args.value, sys.stdin.read(65), args.wait)
    if args.action == "chat-review":
        return chat_review(root, board, args.value, sys.stdin.read(65), args.wait)
    if args.action == "analysis-result":
        return analysis_result(root, board, args.value)
    if args.action == "reconcile-agent":
        return reconcile_agent(root, board, args.value)
    if args.action == "submit":
        return submit(root, board, args.value)
    if args.action == "status":
        return status(root, board, args.value)
    if args.action == "retry":
        return retry(root, board, args.value)
    if args.action == "overview":
        return overview(root, board)
    if args.action == "watch":
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        return watch(root, board, stop, args.interval, parallelism=args.parallelism)
    with scheduler_lock(root):
        return once(root, board, devices(load(root / "devices.json")))


if __name__ == "__main__":
    try:
        print(json.dumps(main(), allow_nan=False))
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__}))
        sys.exit(2)
