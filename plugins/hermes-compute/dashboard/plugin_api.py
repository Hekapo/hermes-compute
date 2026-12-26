"""Hermes Desktop transport: only approved recipes and pre-authorized device transitions."""

import json
import hashlib
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response
from hermes_cli.config import load_config_readonly

router = APIRouter()
RECIPE = re.compile("[a-z][a-z0-9_-]{0,47}")


DEVICE = re.compile("[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
REV = re.compile("[a-f0-9]{32}")
ROLE_ACTIONS = ("pause-compute", "resume-compute", "pause-agent", "resume-agent")


def _run(controller, root, command, *, timeout=12):
    return subprocess.run(
        [sys.executable, "-IB", str(controller), "--root", str(root), *command],
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(root)},
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        timeout=timeout,
    )


def _desktop_owner():
    # The profile is shared by multiple services. Only the authenticated Desktop
    # listener can change registrations and existing project assignments.
    import os

    try:
        from gateway import host_rendezvous as hr

        record = hr.read_record(hr.ROLE_DESKTOP_SERVE)
        return bool(
            record
            and record.pid == os.getpid()
            and record.role == hr.ROLE_DESKTOP_SERVE
            and hr.dial_host(record) in ("127.0.0.1", "::1")
            and hr.record_names_live_owner(record)
        )
    except (ImportError, OSError, AttributeError, ValueError, RuntimeError):
        return False


def _call(response, recipe=None, *, monitor=False, control=None, assignment=None):
    cfg = (
        load_config_readonly()
        .get("plugins", {})
        .get("entries", {})
        .get("hermes-compute", {})
        .get("settings", {})
    )
    if cfg.get("enable_panel") is not True:
        raise HTTPException(403, "Panel disabled")
    controller = Path(cfg.get("controller", ""))
    root = Path(cfg.get("root", ""))
    if not controller.is_absolute() or controller.name != "dispatch.py" or not root.is_absolute():
        raise HTTPException(503, "Compute configuration unavailable")
    response.headers["Cache-Control"] = "no-store"
    command = ["monitor"] if monitor else (["overview"] if recipe is None else ["submit", recipe])
    manage = cfg.get("enable_device_management") is True and _desktop_owner()
    if control is not None or assignment is not None:
        if not manage:
            raise HTTPException(403, "Device management disabled")
        if control is None or control["action"] != "measure-link":
            controller = controller.with_name("fleet.py")
        if assignment is not None:
            command = [
                "assign",
                assignment["recipe"],
                assignment["device"],
                "--revision",
                assignment["revision"],
            ]
        elif control is not None:
            command = [control["action"], control["id"], control["revision"]]
    try:
        # Windows activation may need two seven-second probes and CLI startup.
        timeout = {"activate": 20, "measure-link": 25}.get(control["action"], 12) if control else 12
        proc = _run(controller, root, command, timeout=timeout)
        if proc.returncode:
            if assignment is not None:
                raise HTTPException(409, "Refresh project placement and check approved devices")
            if control is not None:
                raise HTTPException(409, "Refresh devices and check the connection")
            raise HTTPException(
                400
                if recipe is not None and json.loads(proc.stdout).get("error") == "ValueError"
                else 503,
                "Compute refused request",
            )
        data = json.loads(proc.stdout)
        if monitor:
            view = _inventory(data, manage)
            if manage:
                try:
                    _add_management(view, controller, root)
                except (
                    OSError,
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    subprocess.TimeoutExpired,
                ):
                    pass  # A failed local policy read does not hide telemetry or disable the queue.
            return view
        if assignment is not None:
            if data["recipe"] != assignment["recipe"] or data["device"] != assignment["device"]:
                raise ValueError
            return {k: data[k] for k in ("recipe", "device")}
        if control is not None:
            if control["action"] == "measure-link":
                if (not isinstance(data, dict) or data.pop("id") != control["id"]
                        or data.pop("revision") != control["revision"]):
                    raise ValueError
                return dict(_link(data), id=control["id"], revision=control["revision"])
            expected = {
                "check": "pending",
                "activate": "active",
                "pause": "paused",
                "resume": "active",
                "import-staged": "pending",
                **dict.fromkeys(ROLE_ACTIONS, "active"),
            }[control["action"]]
            if (
                data["state"] != expected
                or data["id"] != control["id"]
                or not REV.fullmatch(data["revision"])
            ):
                raise ValueError
            result = {k: data[k] for k in ("id", "state", "revision")}
            if control["action"] == "check":
                result["operations"] = data["operations"]
                if DEVICE.fullmatch(data["route"]):
                    result["route"] = data["route"]
                if "consent" in data:
                    state = data["consent"]
                    if state not in ("waiting", "approved", "denied", "unsupported") or data["operations"] != []:
                        raise ValueError
                    result["consent"] = state
                    if state != "unsupported":
                        if not DEVICE.fullmatch(data["server"]) or not re.fullmatch("[a-f0-9]{8}", data["number"]):
                            raise ValueError
                        result.update(server=data["server"], number=data["number"])
            return result
        if recipe is not None:
            if data["recipe"] != recipe:
                raise ValueError
            return _public(data)
        if type(data["watching"]) is not bool or not all(RECIPE.fullmatch(x) for x in data["recipes"]):
            raise ValueError
        return dict(
            watching=data["watching"],
            recipes=data["recipes"],
            tasks=[_public(row) for row in data["tasks"]],
        )
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired):
        raise HTTPException(503, "Compute unavailable") from None


def _public(row):
    if (
        not re.fullmatch("t_[0-9a-f]{8}", row["task_id"])
        or not RECIPE.fullmatch(row["recipe"])
        or not re.fullmatch("[a-z_]{1,24}", row["status"])
    ):
        raise ValueError
    result = {
        k: row[k]
        for k in (
            "task_id",
            "recipe",
            "status",
            "size",
            "clean",
            "sha256",
            "operation",
            "device",
            "started",
            "finished",
        )
        if k in row
    }
    if row['status'] == 'ready' and row.get('reason') == 'no_online_device':
        result['reason'] = row['reason']
    return result


def _enrollment(row):
    if (
        not DEVICE.fullmatch(row["id"])
        or not REV.fullmatch(row["revision"])
        or row["os"] not in ("linux", "windows")
        or not DEVICE.fullmatch(row["route"])
        or not row["host"].isprintable()
        or not 1 <= len(row["host"]) <= 255
    ):
        raise ValueError
    offer = {k: row[k] for k in ("id", "host", "os", "route", "revision")}
    if row.get("source") == "trusted":
        offer["source"] = "trusted"
    return offer


def _add_management(view, controller, root):
    proc = _run(controller.with_name("fleet.py"), root, ["panel-options"], timeout=3)
    if proc.returncode:
        return
    options = json.loads(proc.stdout)
    if "enrollments" in options:
        shown = {x["id"].casefold() for x in view["devices"] + view["pending"]}
        view["enrollments"] = [
            _enrollment(row) for row in options["enrollments"] if row["id"].casefold() not in shown
        ]
    if options.get("lan_unavailable") is True:
        view["lan_unavailable"] = True
    for network in ("nearby", "lan"):
        if type(options.get(network)) is list:
            view[network] = [dict(host=p["host"], os=p["os"]) for p in options[network][:32]
                             if isinstance(p, dict) and isinstance(p.get("host"), str)
                             and DEVICE.fullmatch(p["host"]) and p.get("os") in ("windows", "linux")]
    for name, plan in view["plans"].items():
        placement = options["placements"].get(name)
        if (
            placement
            and placement["device"] == plan.get("assignment")
            and DEVICE.fullmatch(placement["device"])
            and REV.fullmatch(placement["revision"])
            and type(placement["devices"]) is list
            and all(DEVICE.fullmatch(key) and key != "auto" for key in placement["devices"])
        ):
            plan["placement"] = {k: placement[k] for k in ("device", "devices", "revision")}


def _saved_chat(payload):
    from hermes_constants import get_hermes_home, profile_name_for_home

    profile, session = payload['profile'], payload['session']
    if not all(type(v) is str and 0 < len(v) <= 255 and v.isprintable() for v in (profile, session)):
        raise HTTPException(400, 'Invalid chat')
    home = get_hermes_home()
    db = home / 'state.db'
    if profile != profile_name_for_home(home) or not db.is_file() or db.is_symlink():
        raise HTTPException(403, 'Select a saved Desktop chat')
    try:
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
            conn.execute('PRAGMA query_only=ON')
            row = conn.execute('SELECT source FROM sessions WHERE id=?', (session,)).fetchone()
    except sqlite3.Error:
        raise HTTPException(503, 'Chat unavailable') from None
    if row != ('desktop',):
        raise HTTPException(403, 'Select a saved Desktop chat')
    return hashlib.sha256(json.dumps([profile, session]).encode()).hexdigest()


def _chat_permissions(payload, response, *, change=False):
    cfg = load_config_readonly().get('plugins', {}).get('entries', {}).get('hermes-compute', {}).get('settings', {})
    if not _desktop_owner() or not all(cfg.get(k) is True for k in (
            'enable_panel', 'enable_device_management', 'enable_tools', 'enable_chat_catalog')):
        raise HTTPException(403, 'Chat management disabled')
    fields = {'recipe', 'enabled', 'revision'} if change else set()
    if set(payload) != {'profile', 'session'} | fields or (change and not (
            type(payload['enabled']) is bool and type(payload['recipe']) is str
            and RECIPE.fullmatch(payload['recipe']) and type(payload['revision']) is str
            and REV.fullmatch(payload['revision']))):
        raise HTTPException(400, 'Invalid request')
    body = dict(origin=_saved_chat(payload), **{k: payload[k] for k in fields})
    controller = Path(cfg.get('controller', ''))
    root = Path(cfg.get('root', ''))
    if not controller.is_absolute() or controller.name != 'dispatch.py' or not root.is_absolute():
        raise HTTPException(503, 'Compute configuration unavailable')
    response.headers['Cache-Control'] = 'no-store'
    try:
        action = 'chat-permission' if change else 'chat-access'
        proc = subprocess.run([sys.executable, '-IB', str(controller), '--root', str(root), action],
                              input=json.dumps(body).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': str(root)}, timeout=6)
        if proc.returncode:
            raise HTTPException(409, 'Refresh chat permissions')
        data = json.loads(proc.stdout)
        if not REV.fullmatch(data['revision']) or type(data['projects']) is not list or len(data['projects']) > 64:
            raise ValueError
        projects = []
        for item in data['projects']:
            if not (RECIPE.fullmatch(item['recipe']) and item['operation'] in (
                    'pycheck', 'py-test', 'java', 'android-release', 'analysis')
                    and type(item['files']) is int and item['files'] > 0
                    and type(item['enabled']) is bool and type(item['available']) is bool
                    and re.fullmatch('[a-f0-9]{64}', item['snapshot'])):
                raise ValueError
            projects.append({k: item[k] for k in ('recipe', 'operation', 'enabled', 'available', 'files', 'snapshot')})
        if change and not any(p['recipe'] == body['recipe'] and p['enabled'] == body['enabled'] for p in projects):
            raise ValueError
        return dict(revision=data['revision'], projects=projects)
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired):
        raise HTTPException(503, 'Refresh chat permissions') from None


@router.post('/chat-access')
def chat_access(payload: dict, response: Response):
    return _chat_permissions(payload, response)


@router.post('/chat-permission')
def chat_permission(payload: dict, response: Response):
    return _chat_permissions(payload, response, change=True)


@router.get("/queue")
def queue(response: Response):
    return _call(response)


@router.post("/submit")
def submit(payload: dict, response: Response):
    if (
        set(payload) != {"recipe"}
        or not isinstance(payload["recipe"], str)
        or not RECIPE.fullmatch(payload["recipe"])
    ):
        raise HTTPException(400, "Expected approved recipe name")
    return _call(response, payload["recipe"])


def _link(data):
    limits = {"connect_ms": (0, 60000), "rtt_ms": (0, 60000), "upload_mbps": (1, 1000000),
              "download_mbps": (1, 1000000), "bytes_each": (1, 2 << 20), "measured_at": (1, 2**40)}
    if (type(data) is not dict or set(data) - {"variation"} != set(limits) | {"route"}
            or not DEVICE.fullmatch(data["route"])
            or any(type(data[k]) is not int or not low <= data[k] <= high for k, (low, high) in limits.items())):
        raise ValueError
    if "variation" in data:
        variation = data["variation"]
        if (type(variation) is not dict or set(variation) != {"samples", "spread_pct"}
                or any(type(v) is not int for v in variation.values())
                or not 2 <= variation["samples"] <= 5 or not 0 <= variation["spread_pct"] <= 100):
            raise ValueError
    return data


def _inventory(data, manage=False):
    # Isolate the REST surface from controller diagnostics and registration fields.
    def metrics(node):
        names = (
            "cpu_pct",
            "gpu_pct",
            "ram_free",
            "ram_total",
            "disk_free",
            "cpu_c",
            "gpu_c",
            "sampled_at",
        )
        return {k: v for k, v in node["metrics"].items() if k in names and type(v) in (float, int)}

    def capabilities(node):
        public = {}
        check = node.get('agent_check')
        if check in ('detected', 'prepared', 'no_model', 'unavailable', 'unverified'):
            public['agent_check'] = check
        inv = node.get('model_inventory')
        if type(inv) is dict:
            names = inv.get('names')
            if (inv.get('state') in ('online', 'unknown', 'empty', 'offline')
                    and type(names) is list and len(names) <= 8 and bool(names) == (inv['state'] == 'online')
                    and all(type(n) is str and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}', n) for n in names)
                    and type(inv.get('approved')) is bool and (not inv['approved'] or names)
                    and (inv.get('busy') is None or inv.get('busy') is True) and type(inv.get('running')) is bool):
                public['model_inventory'] = {k: inv.get(k) for k in ('names', 'state', 'approved', 'busy', 'running')}
        return public

    server = data["server"]
    workers = []
    for node in data["devices"]:
        item = {
            k: node[k]
            for k in ("id", "host", "os", "route", "mode", "status", "operations", "connect_ms")
            if k in node
        }
        if manage:
            item["revision"] = node["revision"]
            if "link" in node and node["link"]["route"] == node["route"]:
                item["link"] = _link(node["link"])
            flags = node.get("permissions")
            if (type(flags) is dict and flags.keys() <= {"compute", "agent"}
                    and all(type(value) is bool for value in flags.values())):
                item["permissions"] = flags
        model = node.get('local_model')
        if (type(model) is dict and type(model.get('name')) is str
                and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}', model['name'])
                and type(model.get('available')) is bool and type(model.get('running')) is bool):
            item['local_model'] = {k: model[k] for k in ('name', 'available', 'running')}
        workers.append(dict(item, metrics=metrics(node), **capabilities(node)))
    plans = {}
    for name, p in data["plans"].items():
        if not RECIPE.fullmatch(name):
            raise ValueError
        plans[name] = {
            k: p[k]
            for k in (
                "operation",
                "files",
                "pinned",
                "selected",
                "assignment",
                "reasons",
                "existing",
                "error",
            )
            if k in p
        }
    return dict(
        management=manage,
        pending=[
            {k: dev[k] for k in ("id", "host", "os", "revision", "route", "mode")}
            for dev in data.get("pending", [])
        ]
        if manage
        else [],
        checked=data["checked"],
        server=dict(host=server["host"], metrics=metrics(server), **capabilities(server)),
        devices=workers,
        plans=plans,
    )


@router.get("/devices")
def device_status(response: Response):
    return _call(response, monitor=True)


@router.post("/device-link")
def device_link(payload: dict, response: Response):
    if (set(payload) != {"id", "revision"} or not all(type(v) is str for v in payload.values())
            or not DEVICE.fullmatch(payload["id"]) or not REV.fullmatch(payload["revision"])):
        raise HTTPException(400, "Expected current device ID and revision")
    return _call(response, control=dict(payload, action="measure-link"))


@router.post("/device-control")
def device_control(payload: dict, response: Response):
    if (
        set(payload) != {"action", "id", "revision"}
        or not all(type(v) is str for v in payload.values())
        or payload["action"] not in ("check", "activate", "pause", "resume", *ROLE_ACTIONS)
        or not DEVICE.fullmatch(payload["id"])
        or not REV.fullmatch(payload["revision"])
    ):
        raise HTTPException(400, "Expected a registered device, action and revision")
    return _call(response, control=payload)


@router.post("/device-import")
def device_import(payload: dict, response: Response):
    if (
        set(payload) != {"id", "revision"}
        or not all(type(v) is str for v in payload.values())
        or not DEVICE.fullmatch(payload["id"])
        or not REV.fullmatch(payload["revision"])
    ):
        raise HTTPException(400, "Expected a staged device ID and revision")
    return _call(response, control=dict(payload, action="import-staged"))


@router.post("/project-assignment")
def project_assignment(payload: dict, response: Response):
    if (
        set(payload) != {"recipe", "device", "revision"}
        or not all(type(v) is str for v in payload.values())
        or not RECIPE.fullmatch(payload["recipe"])
        or not DEVICE.fullmatch(payload["device"])
        or not REV.fullmatch(payload["revision"])
    ):
        raise HTTPException(400, "Expected an approved recipe, a device ID or auto, and a revision")
    return _call(response, assignment=payload)
