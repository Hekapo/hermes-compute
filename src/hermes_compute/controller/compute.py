#!/usr/bin/env python3
"""Hermes Compute core: user-managed registry and one synchronous, recoverable remote job."""

import argparse
import json
import math
import os
import secrets
import socket
import subprocess as sp
import sys
import threading
import time
import zipfile
from contextlib import contextmanager, suppress
from pathlib import Path

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hermes_compute.bundles import contents_for
from hermes_compute.common import profiles  # noqa: E402
from hermes_compute.network.routes import ID, command, decode, devices, require, validate_peer  # noqa: E402
from hermes_compute.worker.tasks import OPERATIONS, source_allowed, windows_allowed  # noqa: E402
from hermes_compute.common.wire import (  # noqa: E402
    LINK_BYTES, LINK_HEADER_LIMIT, LINK_TIMEOUT, LINK_VERSION, LOG_LIMIT, RESULT_LIMIT,
    digest, link_recv_payload, link_send_payload, packet, read_blob, send,
)


def bundle(path, *, receiver=False):
    contents = contents_for(receiver=receiver)
    for key, data in contents.items():
        compile(data, key, "exec")
    with zipfile.ZipFile(path, "x") as archive:
        for name, data in contents.items():
            info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            archive.writestr(info, data)
    with zipfile.ZipFile(path) as archive:
        require({name: archive.read(name) for name in archive.namelist()} == contents, "bundle mismatch")
    return dict(bundle=str(path), sha256=digest(path.read_bytes()))


def durable(path, data):
    if not path.exists():
        temp = path.with_name(path.name + "." + secrets.token_hex(8) + ".part")
        output = os.fdopen(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb")
        try:
            with output as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            # Atomic create without replacing another caller's result.
            os.link(temp, path)
        finally:
            temp.unlink()
    require(
        path.is_file()
        and not path.is_symlink()
        and path.stat().st_nlink == 1
        and path.stat().st_size == len(data)
        and path.read_bytes() == data,
        "existing result differs",
    )
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def save(path, data):
    durable(path, json.dumps(data, sort_keys=True, allow_nan=False).encode())


def expect(reader, kind):
    row = packet(reader)
    if row.get("kind") == "refused":
        raise ValueError("worker declined: " + str(row.get("reasons"))[:200])
    if row.get("kind") == "sweep" and kind != "sweep":
        raise ValueError("previous attempts need attention: " + json.dumps(row)[:512])
    if row.get("kind") == "error":
        raise ValueError("worker error: " + str(row.get("reason"))[:80])
    require(row.get("kind") == kind, "unexpected worker response")
    return row


@contextmanager
def connect(dev, selected, deadline=None):
    with _transport(dev, selected, deadline) as (writer, reader, hello, name, created):
        validate_peer(dev, hello)
        details = dict(
            route=name,
            connect_ms=round((time.monotonic() - created) * 1000),
            host=hello["host"],
            pid=hello["pid"],
            started=hello["started"],
            operations=hello["operations"],
            blocked=hello["blocked"],
            windows_snapshot=hello.get("windows_snapshot", ""),
            source_scopes=hello.get("source_scopes", {}),
            fixed_operations=hello.get("fixed_operations", hello["operations"]),
        )
        yield writer, reader, details


def identify(template, selected):
    """Learn only the Worker ID over owner-pinned SSH. Never adopt paths from the wire."""
    require("owner" not in template and not any(r.get("local") for r in template["routes"]),
            "expected trusted remote template")
    with _transport(template, selected, time.monotonic() + 7) as (writer, reader, hello, _, _):
        owner = hello.get("owner")
        require(isinstance(owner, str) and ID.fullmatch(owner), "invalid worker identity")
        validate_peer(dict(template, owner=owner), hello)
        send(writer, op="probe", owner=owner)
        result = expect(reader, "probe")
        require(result["attempts"] == [] and result["operations"] == hello["operations"],
                "worker not available for registration")
    return owner


@contextmanager
def connection_command(dev, name):
    route = next((r for r in dev["routes"] if r["name"] == name), {})
    if "host_key" not in route:
        yield command(dev, name)
        return
    if route.get("existing"):
        # Ask OpenSSH only for the selected profile, never enumerate profiles or import identities.
        argv = command(dev, name)
        resolved = sp.run(["ssh", "-G", "--", route["alias"]], stdin=sp.DEVNULL, stdout=sp.PIPE,
                          stderr=sp.DEVNULL, check=True, timeout=3).stdout
        fields = {k: v for line in resolved.decode("utf-8", "replace").splitlines()
                  for k, _, v in [line.partition(" ")] if k in ("hostname", "port", "user")}
        require(fields.get("hostname") == route["address"] and fields.get("port") == "22"
                and fields.get("user", "").casefold() == dev["user"].casefold(), "different SSH profile")
        yield argv
        return
    import tempfile

    with tempfile.TemporaryDirectory(prefix="hc-pin-") as temp:
        pin = Path(temp) / "known_hosts"
        argv = command(dev, name, known_hosts=str(pin))
        with os.fdopen(os.open(pin, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="ascii") as f:
            f.write(route["address"] + " " + route["host_key"] + "\n")
        yield argv


@contextmanager
def _transport(dev, selected, deadline):
    # SSH exit 255 is ambiguous, including host key rejection. Never try another
    # address automatically. The owner selects a route before each connection.
    name = selected if selected is not None else dev["routes"][0]["name"]
    created = time.monotonic()
    with connection_command(dev, name) as cmd, sp.Popen(
        cmd, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL
    ) as process:
        assert process.stdin is not None and process.stdout is not None

        def limit(seconds):
            return seconds if deadline is None else min(seconds, max(0.01, deadline - time.monotonic()))

        timer = threading.Timer(limit(20), process.kill)
        timer.daemon = True
        timer.start()
        failure = None
        try:
            hello = expect(process.stdout, "hello")
            timer.cancel()
            timer = threading.Timer(limit(3800), process.kill)
            timer.daemon = True
            timer.start()
            yield process.stdin, process.stdout, hello, name, created
            process.stdin.close()
            require(process.wait(timeout=10) == 0, "worker did not exit cleanly")
        except Exception as exc:
            failure = exc
            raise
        finally:
            timer.cancel()
            if process.poll() is None:
                # Give the worker EOF so an unfinished upload is retired normally.
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass
                try:
                    process.wait(timeout=4)
                except sp.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            if failure is not None:
                # Preserve the original exception and never copy SSH argv or stderr.
                with suppress(Exception):
                    vars(failure).update(
                        transport_exit=process.returncode,
                        elapsed_ms=round((time.monotonic() - created) * 1000),
                    )


ARTIFACTS = {
    "java": "result.jar",
    "pycheck": "result.zip",
    "py-test": "test-report.txt",
    "android-release": "result-unsigned.apk",
}


def confirm(reader, writer, folder, request):
    receipt = expect(reader, "result")["receipt"]
    require(
        isinstance(receipt, dict)
        and all(receipt.get(k) == request[k] for k in ("attempt", "operation", "snapshot")),
        "foreign result",
    )
    require(
        receipt.get("status") in ("done", "cancelled", "quota", "timeout", "failed")
        and type(receipt.get("exit")) is int,
        "invalid status",
    )
    require(
        type(receipt.get("sent_bytes")) is int and receipt["sent_bytes"] == request["sent_bytes"],
        "transfer mismatch",
    )
    if receipt["status"] == "done":
        require(receipt["exit"] == 0 and receipt["size"] > 0, "missing result")
    else:
        require(receipt["size"] == 0, "failed job returned output")
    log = read_blob(reader, receipt["log_size"], LOG_LIMIT)
    data = read_blob(reader, receipt["size"], RESULT_LIMIT)
    require(
        digest(log) == receipt["log_sha256"] and digest(data) == receipt["sha256"],
        "output hash mismatch",
    )
    durable(folder / "log.txt", log)
    if data:
        name = ARTIFACTS[request["operation"]]
        durable(folder / name, data)
    save(folder / "receipt.json", receipt)
    send(
        writer,
        op="ack",
        attempt=request["attempt"],
        proof=digest(json.dumps(receipt, sort_keys=True).encode()),
    )
    status = expect(reader, "clean")
    require(
        status.get("attempt") == request["attempt"] and status.get("clean") is True,
        "cleanup not confirmed",
    )
    save(folder / "cleanup.json", status)
    return dict(**receipt, clean=True, directory=str(folder))


def route_identity(dev, name):
    selected = next((r for r in dev["routes"] if r["name"] == name), None)
    require(selected is not None, "unknown route")
    return digest(
        json.dumps(
            [dev["os"], dev["host"], dev["user"], dev["python"], dev["root"], selected],
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )


def submit(args, dev, reader, writer, link):
    require(dev["os"] in ("windows", "linux") and link["blocked"] == [], "isolation unavailable")
    require(args.operation in link["operations"], "operation not allowed")
    from hermes_compute.projects import snapshot

    source_name = getattr(args, "source_name", None)
    if source_name is not None:
        require(
            source_allowed(link.get("source_scopes", {}), source_name, args.operation, args.include),
            "unapproved source",
        )
    else:
        require(
            args.operation in link.get("fixed_operations", link["operations"]),
            "fixed operation not allowed",
        )
    project = args.project.absolute()
    if source_name is not None:
        require(isinstance(getattr(args, "source_identity", None), list), "missing project identity")
        manifest, blobs = snapshot.collect(project, args.include, source_identity=args.source_identity)
    else:
        manifest, blobs = snapshot.collect(project, args.include)
    fingerprint = snapshot.key(manifest)
    expected = getattr(args, "expected_snapshot", None)
    require(expected is None or expected == fingerprint, "changed scheduled snapshot")
    if dev["os"] == "windows" and source_name is None:
        require(
            windows_allowed(args.operation, link.get("windows_snapshot"), fingerprint),
            "unapproved snapshot",
        )
    scheduled = getattr(args, "scheduled_attempt", None)
    require(
        scheduled is None or isinstance(scheduled, str) and ID.fullmatch(scheduled),
        "invalid scheduled attempt",
    )
    send(
        writer,
        op="run",
        **({"source_name": source_name} if source_name is not None else {}),
        **({"scheduled_attempt": scheduled} if scheduled is not None else {}),
        owner=dev["owner"],
        operation=args.operation,
        manifest=manifest,
        snapshot=fingerprint,
        sizes={h: len(b) for h, b in blobs.items()},
    )
    row = expect(reader, "ready")
    require(row["snapshot"] == fingerprint and ID.fullmatch(row["attempt"]), "bad assignment")
    a = row["attempt"]
    require(scheduled is None or scheduled == a, "worker did not bind scheduled attempt")
    need = row["missing"]
    require(
        type(need) is list
        and all(type(h) is str and h in blobs for h in need)
        and len(set(need)) == len(need),
        "unexpected blobs",
    )
    folder = args.output.absolute() / a
    require(
        folder.resolve() == folder and not folder.is_relative_to(project),
        "output must be separate from project",
    )
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    request = dict(
        device=dev["id"],
        owner=dev["owner"],
        operation=args.operation,
        attempt=a,
        snapshot=fingerprint,
        sent_bytes=sum(len(blobs[h]) for h in need),
        files=len(manifest),
        total_bytes=sum(len(blobs[h]) for h in manifest.values()),
        route=link["route"],
        route_identity=route_identity(dev, link["route"]),
    )
    save(folder / "request.json", request)
    print("attempt " + a, file=sys.stderr, flush=True)
    start = time.monotonic()
    for h in need:
        writer.write(blobs[h])
    send(writer, op="start", attempt=a)
    active = expect(reader, "active")
    require(active["attempt"] == a, "wrong active job")
    save(folder / "active.json", dict(attempt=a, prepare_ms=round(1000 * (time.monotonic() - start))))
    return confirm(reader, writer, folder, request)


def profile_mode(dev):
    return profiles.effective_mode(dev.get("profile", {}))


def device_state(dev):
    return dev.get("control", {}).get("state", "active")


def measure_link(device, route, *, deadline):
    """Owner-initiated test for a registry entry and an explicit route, once only.

    deadline is an absolute time.monotonic() cutoff. Rates are rounded Mbit/s
    from each receiving end's transfer time (not from SSH setup or RTT).
    """
    require(isinstance(device.get("owner"), str) and ID.fullmatch(device["owner"]),
            "registered worker required")
    device = devices({"devices": [device]})[device["id"]]
    require(device_state(device) == "active", "device is not active")
    require(device["host"].casefold() != socket.gethostname().casefold()
            and not any(r.get("local") for r in device["routes"]), "local device is reserved")
    require(isinstance(route, str) and any(r["name"] == route for r in device["routes"]),
            "route not registered")
    require(type(deadline) in (float, int) and math.isfinite(deadline), "invalid link deadline")
    deadline = min(deadline, time.monotonic() + LINK_TIMEOUT)

    def check_deadline():
        if time.monotonic() >= deadline:
            raise TimeoutError("link test timed out")

    check_deadline()
    try:
        with connect(device, route, deadline) as (writer, reader, link):
            require(link["route"] == route, "unexpected link route")
            check_deadline()
            send(writer, op="link-test", owner=device["owner"], version=LINK_VERSION)
            ready = packet(reader, bound=LINK_HEADER_LIMIT)
            if ready.get("kind") == "refused" and ready.get("reasons") == ["worker_busy"]:
                raise ValueError("worker busy")
            require(ready == dict(kind="link-ready", version=LINK_VERSION, size=LINK_BYTES)
                    and type(ready["version"]) is int and type(ready["size"]) is int,
                    "incompatible worker link test")
            check_deadline()
            nonce = secrets.token_hex(16)
            started = time.monotonic_ns()
            send(writer, kind="link-ping", nonce=nonce)
            pong = packet(reader, bound=LINK_HEADER_LIMIT)
            rtt_ms = round((time.monotonic_ns() - started) / 1e6)
            require(pong == dict(kind="link-pong", nonce=nonce), "invalid link pong")

            check_deadline()
            sha = link_send_payload(writer, "link-upload")
            writer.close()  # Half-close stdin; Worker verifies there are no trailing upload bytes.
            ack = packet(reader, bound=LINK_HEADER_LIMIT)
            size, elapsed = ack.get("size"), ack.get("elapsed_ns")
            require(ack == dict(kind="link-uploaded", size=LINK_BYTES, sha256=sha, elapsed_ns=elapsed)
                    and type(size) is int and type(elapsed) is int and 0 < elapsed <= LINK_TIMEOUT * 10**9,
                    "invalid link upload receipt")
            downloaded, _, download_ns = link_recv_payload(reader, "link-download")
            require(reader.read(1) == b"", "extra link download data")
        check_deadline()
    except (ValueError, EOFError, OSError, sp.SubprocessError):
        check_deadline()
        raise
    return dict(route=route, connect_ms=link["connect_ms"], rtt_ms=rtt_ms,
                upload_mbps=max(1, round(size * 8000 / elapsed)),
                download_mbps=max(1, round(downloaded * 8000 / download_ns)), bytes_each=downloaded)


def request(args, dev):
    state = device_state(dev)
    mode = profile_mode(dev)
    # A hold stops new work, not the recovery or cancellation of a prior attempt.
    if args.action in ("recover", "cancel", "sweep"):
        mode = profiles.validate(dev.get("profile", {}))["mode"]
    require(
        mode != "inference" and (mode not in ("monitor", "agent") or args.action == "probe"),
        "device profile disallows operation",
    )
    if state != "active":
        require(
            state == "paused" and args.action in ("recover", "cancel", "sweep"), "device is not active"
        )
    if args.action == "run" and "profile" in dev:
        reading = request(
            argparse.Namespace(action="probe", route=args.route, deadline=time.monotonic() + 9), dev
        )
        require(not profiles.reasons(dev["profile"], reading["resources"]), "worker load policy")
    if args.action == "recover":
        require(ID.fullmatch(args.attempt), "invalid attempt")
        folder = args.output.absolute() / args.attempt
        record = folder / "request.json"
        require(
            record.resolve() == record
            and record.is_file()
            and record.stat().st_nlink == 1
            and record.stat().st_size <= 65536,
            "unsafe recovery record",
        )
        stored = decode(record.read_bytes())
        require(
            stored["owner"] == dev["owner"]
            and stored["device"] == dev["id"]
            and stored["attempt"] == args.attempt,
            "wrong owner",
        )
        selected = stored["route"]
        require(args.route is None or selected == args.route, "different recovery route")
        identity = route_identity(dev, selected)
        # Earlier releases stored the route name, but no endpoint fingerprint.
        require(stored.get("route_identity", identity) == identity, "recovery endpoint changed")
        with connect(dev, selected, getattr(args, "deadline", None)) as (writer, reader, link):
            require(link["route"] == selected, "recovery route changed")
            send(
                writer,
                op="recover",
                owner=dev["owner"],
                attempt=args.attempt,
                snapshot=stored["snapshot"],
                operation=stored["operation"],
            )
            response = confirm(reader, writer, folder, stored)
            return dict(response, connection=link)
    with connect(dev, args.route, getattr(args, "deadline", None)) as (writer, reader, link):
        if args.action == "run":
            response = submit(args, dev, reader, writer, link)
        else:
            options = {}
            if args.action == "probe" and hasattr(args, "pairing"):
                options["pairing"] = args.pairing
            if args.action == 'probe' and getattr(args, 'inventory', False) is True:
                options['inventory'] = True
            if args.action == "cancel":
                require(ID.fullmatch(args.attempt), "invalid attempt")
                options["attempt"] = args.attempt
            sent = time.monotonic()
            send(writer, op=args.action, owner=dev["owner"], **options)
            response = expect(reader, "cancel-requested" if args.action == "cancel" else args.action)
            if args.action == "probe" and "worker_time" in response:
                # Subtract both remote age and full round-trip time. No synchronized clocks required.
                stamp, observed = response["resources"].get("sampled_at"), response.pop("worker_time")
                require(
                    all(
                        type(x) in (float, int) and 0 < x < 1e12 and math.isfinite(x)
                        for x in (stamp, observed)
                    )
                    and stamp <= observed,
                    "invalid worker clock",
                )
                elapsed = time.monotonic() - sent
                response["resources"]["sampled_at"] = time.time() - elapsed - (observed - stamp)
        return dict(response, connection=link)


def select_worker(
    registry, operation, fingerprint, *, route=None, source_name=None, include=None, report=None,
    transfer_bytes=0, estimates=None, measured_ms=None, measured_links=None
):
    """Probe remote devices only. Do not retry a request after selecting a worker."""
    from hermes_compute.network.routes import SHA

    require(isinstance(fingerprint, str) and SHA.fullmatch(fingerprint), "expected snapshot required")
    require(operation in OPERATIONS, "unknown operation")
    samples, reasons = probe_workers(registry, route, report=report, transfer_bytes=transfer_bytes)
    return rank_workers(
        registry, samples, reasons, operation, fingerprint, source_name, include, report=report,
        estimates=estimates, transfer_bytes=transfer_bytes, measured_ms=measured_ms, measured_links=measured_links
    )


def link_up(interface):
    """Local carrier only. Never infer a disconnected link from an SSH error."""
    import socket

    socket.if_nametoindex(interface)  # missing/unknown is not evidence that a link went down
    base = Path("/sys/class/net") / interface
    if (base / "operstate").read_text().strip() in ("down", "lowerlayerdown", "notpresent"):
        return False
    carrier = (base / "carrier").read_text().strip()
    require(carrier in ("0", "1"), "unknown carrier")
    return carrier == "1"


def transfer_ms(cost, byte_count):
    rate = 1000 * cost["mbps"]
    # One failed contact costs the 5 s connect budget. This is a penalty, not a retry.
    return (byte_count * 8 + rate - 1) // rate + (100 - cost["success_pct"]) * 50


def valid_duration(value):
    return type(value) is int and 0 < value <= 3_600_000


def valid_estimate(estimate):
    return (isinstance(estimate, dict) and set(estimate) == {"local_ms", "worker_ms", "mbps", "result_bytes"}
            and all(type(value) is int and 0 < value <= 2**31 for value in estimate.values()))


def predicted_ms(estimate, latency, byte_count, quality=None):
    require(valid_estimate(estimate), "invalid cost estimate")
    cost = quality or dict(mbps=estimate["mbps"], success_pct=100)
    return estimate["worker_ms"] + latency + transfer_ms(cost, byte_count)


def available_route(device, transfer_bytes=0):
    """Owner estimates order trusted links before the first network contact only."""
    profile = device.get("profile", {})
    links = profile.get("route_links")
    names = [r["name"] for r in device["routes"]]
    if "route_costs" in profile:
        costs = profile["route_costs"]
        names.sort(key=lambda name: costs[name]["connect_ms"] + transfer_ms(costs[name], transfer_bytes))
    return next((name for name in names if not links or link_up(links[name])), None)


def probe_workers(registry, route=None, *, deadline=None, monitor=False, report=None, transfer_bytes=0, inventory=False):
    import socket

    reasons = {}
    samples = {}
    # A slow SSH handshake must not spend the observation window of another host.
    # Keep admission checks and output order identical to the single-device path.
    if monitor and len(registry) > 1:
        from concurrent.futures import ThreadPoolExecutor

        def observe(item):
            key, device = item
            return probe_workers({key: device}, route, deadline=deadline, monitor=True,
                                 report=report, transfer_bytes=transfer_bytes, inventory=inventory)

        with ThreadPoolExecutor(max_workers=min(4, len(registry))) as pool:
            for rows, failures in pool.map(observe, registry.items()):
                samples.update(rows)
                reasons.update(failures)
        return samples, reasons
    local_host = socket.gethostname().casefold()
    for key, device in registry.items():
        if device_state(device) != "active":
            reasons[key] = [device_state(device)]
            continue
        if device["host"].casefold() == local_host or any(r.get("local") for r in device["routes"]):
            reasons[key] = ["local_reserved"]
            continue
        mode = profile_mode(device)
        if mode == "inference" or (mode in ("monitor", "agent") and not monitor):
            reasons[key] = ["profile_compute_disabled"]
            continue
        if route is not None and not any(r["name"] == route for r in device["routes"]):
            reasons[key] = ["route_missing"]
            continue
        if deadline is not None and time.monotonic() >= deadline:
            reasons[key] = ["unchecked"]
            continue
        try:
            selected = route
            links = device.get("profile", {}).get("route_links")
            if selected is None and links:
                size = transfer_bytes.get(key, 0) if isinstance(transfer_bytes, dict) else transfer_bytes
                require(type(size) is int and size >= 0, "invalid transfer estimate")
                selected = available_route(device, size)
                if selected is None:
                    reasons[key] = ["link_down"]
                    continue
            reading = request(
                argparse.Namespace(action="probe", route=selected, deadline=deadline, inventory=monitor or inventory), device
            )
            if links and route is None:
                require(reading["connection"]["route"] == selected, "unexpected route")
            samples[key] = reading
        except (ValueError, OSError, EOFError, sp.SubprocessError, KeyError, TypeError) as exc:
            expired = monitor and deadline is not None and time.monotonic() >= deadline
            reasons[key] = ["unchecked" if expired else "unavailable"]
            if report:
                report("probe", exc, device=key)
    return samples, reasons


def rank_workers(
    registry, samples, failures, operation, fingerprint, source_name=None, include=None, *,
    report=None, analysis_name=None, estimates=None, transfer_bytes=0, measured_ms=None, measured_links=None
):
    from hermes_compute.platform import meters

    reasons = dict(failures)
    ranked = []
    for key, entry in samples.items():
        try:
            if operation == "analysis" and not profiles.approved_agent(
                registry[key].get("profile", {}), analysis_name, fingerprint
            ):
                reasons[key] = ["agent_not_allowed"]
                continue
            if device_state(registry[key]) != "active":
                reasons[key] = [device_state(registry[key])]
                continue
            stats = entry["resources"]
            conn = entry["connection"]
            require(
                type(entry["reasons"]) is list
                and type(entry["attempts"]) is list
                and type(entry["operations"]) is list,
                "bad probe",
            )
            restrictions = profiles.agent_reasons if operation == "analysis" else profiles.reasons
            deny = restrictions(registry[key].get("profile", {}), stats) + meters.reasons(stats)
            if entry["reasons"] or conn["blocked"]:
                deny.append("worker_refusal")
            if entry["attempts"]:
                deny.append("pending")
            if operation == "analysis":
                require(source_name is None, "analysis requires pinned input")
            elif operation not in entry["operations"]:
                deny.append("unsupported")
            elif source_name is not None:
                if not source_allowed(conn.get("source_scopes", {}), source_name, operation, include):
                    deny.append("source")
            elif operation not in conn.get("fixed_operations", entry["operations"]):
                deny.append("unsupported")
            elif registry[key]["os"] == "windows" and not windows_allowed(
                operation, conn.get("windows_snapshot"), fingerprint
            ):
                deny.append("snapshot")
            require(
                all(type(entry[k]) is int and entry[k] >= 0 for k in ("limit", "used", "reserve")),
                "bad disk report",
            )
            required = (6 << 30) if operation == "android-release" else (1 << 20)
            if (
                entry["limit"] - entry["used"] < required
                or (stats["disk_free"] or 0) - entry["reserve"] < required
            ):
                deny.append("storage")
            if deny:
                reasons[key] = deny
                if report:
                    report("admission", device=key, sample=entry, reasons=deny)
                continue
            # A connection time is not a bandwidth estimate. Only break equal-load ties with it.
            latency = conn["connect_ms"]
            require(type(latency) is int and latency >= 0, "bad latency")
            ranked.append(
                (
                    max(stats["cpu_pct"], stats["gpu_pct"]),
                    stats["cpu_pct"] + stats["gpu_pct"],
                    -stats["ram_free"],
                    latency,
                    key,
                )
            )
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            reasons[key] = ["invalid_probe"]
            if report:
                report("invalid_probe", exc, device=key, sample=entry)
    # Never compare a measured candidate against an invented zero for another candidate.
    # Compare wall time only after admission and only when *every* eligible PC has an estimate.
    totals = {}
    if estimates and operation != "analysis":
        for candidate in ranked:
            latency, key = candidate[-2:]
            entry = estimates.get(key)
            if not valid_estimate(entry):
                break
            route = samples[key]["connection"].get("route")
            quality = registry[key].get("profile", {}).get("route_costs", {}).get(route)
            size = transfer_bytes[key] if isinstance(transfer_bytes, dict) else transfer_bytes
            totals[key] = predicted_ms(entry, latency, size, quality)
    if ranked and len(totals) == len(ranked):
        best = min(ranked, key=lambda x: (totals[x[-1]], x))
    elif (ranked and operation in OPERATIONS and not estimates and isinstance(measured_ms, dict)
          and all(valid_duration(measured_ms.get(x[-1])) for x in ranked)):
        # Add delivery time only when all candidates have fresh, route-matched samples.
        costs = dict(measured_ms)
        if measured_links and all(
            (link := measured_links.get(key)) and link["route"] == samples[key]["connection"].get("route")
            for *_, key in ranked
        ):
            for *_, latency, key in ranked:
                costs[key] += latency + measured_links[key]["transfer_ms"]
        best = min(ranked, key=lambda x: (costs[x[-1]], x))
    else:
        best = min(ranked) if ranked else None
    result = dict(selected=best[-1] if best else None, connect_ms=best[-2] if best else None, reasons=reasons)
    if best and registry[best[-1]].get("profile", {}).get("route_links"):
        result["route"] = samples[best[-1]]["connection"]["route"]
    return result


def run_auto(args, registry):
    choice = select_worker(registry, args.operation, args.expected_snapshot, route=args.route)
    selected = choice["selected"]
    if selected is None:
        return dict(status="waiting", **choice)
    if choice.get("route"):
        args = argparse.Namespace(**dict(vars(args), route=choice["route"]))
    return dict(request(args, registry[selected]), selected=selected)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("bundle").add_argument("archive", type=Path)
    sub.add_parser("bundle-receiver").add_argument("archive", type=Path)
    sub.add_parser("list")
    select = sub.add_parser("select")
    select.add_argument("--operation", choices=OPERATIONS, required=True)
    select.add_argument("--expected-snapshot", required=True)
    select.add_argument("--route")
    for name in ("probe", "sweep", "run", "recover", "cancel"):
        p = sub.add_parser(name)
        p.add_argument("device")
        p.add_argument("--route")
        if name in ("recover", "cancel"):
            p.add_argument("--attempt", required=True)
        if name in ("run", "recover"):
            p.add_argument("--output", type=Path, required=True)
        if name == "run":
            p.add_argument("--operation", choices=OPERATIONS, required=True)
            p.add_argument("--project", type=Path, required=True)
            p.add_argument("--expected-snapshot")
            p.add_argument("--include", nargs="+", required=True)
    args = parser.parse_args()
    if args.action in ("bundle", "bundle-receiver"):
        return bundle(args.archive, receiver=args.action == "bundle-receiver")
    require(args.config is not None and args.config.stat().st_size <= 1048576, "provide --config")
    registry = devices(decode(args.config.read_bytes()))
    if args.action == "list":
        return [
            dict(id=d["id"], os=d["os"], routes=[r["name"] for r in d["routes"]])
            for d in registry.values()
        ]
    if args.action == "select":
        return select_worker(registry, args.operation, args.expected_snapshot, route=args.route)
    if args.device == "auto" and args.action == "run":
        return run_auto(args, registry)
    require(args.device in registry, "unregistered device")
    return request(args, registry[args.device])


if __name__ == "__main__":
    try:
        reply = main()
        print(json.dumps(reply, allow_nan=False))
        sys.exit(1 if isinstance(reply, dict) and reply.get("status", "done") != "done" else 0)
    except (Exception, KeyboardInterrupt) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(json.dumps(dict(error=reason[:512], clean=None)))
        sys.exit(2)
