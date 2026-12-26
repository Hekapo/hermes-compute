"""Use tests/e2e/run_kanban.py --panel. No user profile or network."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

if not (
    sys.flags.isolated
    and sys.flags.dont_write_bytecode
    and __debug__
    and os.environ.get("HERMES_HOME") == "/qa/profile"
    and os.environ.get("COMPUTE_QA_OUTER_NETNS")
    and os.readlink("/proc/self/ns/net") != os.environ["COMPUTE_QA_OUTER_NETNS"]
    and os.statvfs("/code").f_flag & os.ST_RDONLY
):
    raise RuntimeError("missing offline namespace")
sys.path.insert(0, "/src")
state = Path("/qa/state")
state.mkdir(mode=0o700)
(state / "board").mkdir(mode=0o700)
shutil.copytree("/code/plugins/hermes-compute", "/qa/profile/plugins/hermes-compute")
config = {
    "plugins": {
        "enabled": ["hermes-compute"],
        "auto_apply": False,
        "entries": {
            "hermes-compute": {
                "enabled": True,
                "settings": {
                    "controller": "/code/src/hermes_compute/controller/dispatch.py",
                    "root": "/qa/state",
                    "enable_panel": True,
                },
            }
        },
    }
}
with Path("/qa/profile/config.yaml").open("x") as f:
    json.dump(config, f)
(state / "recipes.json").write_text(
    json.dumps(
        {
            "hello": dict(
                project="/project",
                include=["Hello.java"],
                operation="java",
                snapshot="f" * 64,
                devices=["pc"],
            )
        }
    )
)
(state / "devices.json").write_text(
    json.dumps(
        {
            "devices": [
                dict(
                    id="pc",
                    host="lab-test",
                    os="windows",
                    owner="a" * 32,
                    user="private-name",
                    root="C:/private",
                    python="C:/private/python.exe",
                    routes=[dict(name="lan", alias="offline-lab")],
                )
            ]
        }
    )
)
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from hermes_cli import web_server_dashboard as dash  # noqa: E402


def stage_registration(root):
    registration = Path("/qa/owner-registration.json")
    registration.write_text(
        json.dumps(
            dict(
                device=dict(
                    id="builder",
                    host="travel-test",
                    os="linux",
                    user="private-user",
                    owner="b" * 32,
                    root="/private/installation",
                    python="/usr/bin/python3",
                    routes=[dict(name="local", local=True)],
                )
            )
        )
    )
    registration.chmod(0o600)
    result = subprocess.run(
        [
            sys.executable,
            "-IB",
            "/code/src/hermes_compute/controller/fleet.py",
            "--root",
            str(root),
            "stage",
            "portable",
            "--registration",
            str(registration),
            "--alias",
            "trusted-test-alias",
        ],
        capture_output=True,
        timeout=4,
    )
    assert result.returncode == 0, "owner stage did not accept a validated registration file"
    assert b"trusted-test-alias" not in result.stdout + result.stderr


app = FastAPI()
name = "hermes-compute"
plugins = [p for p in dash._discover_dashboard_plugins() if p["name"] == name]
assert len(plugins) == 1, "missing Compute dashboard"
with dash._plugin_api_mount_lock:
    assert dash._mount_one_plugin_api(app, plugins[0], *dash._plugin_enable_sets_here())
state_dir = state
with TestClient(app) as c:
    route = "/api/plugins/" + name

    def state():
        x = c.get(route + "/queue")
        print("GET", x.status_code, x.text[:210], flush=True)
        assert x.status_code == 200
        return x.json()

    reply = c.get(route + "/devices")
    assert reply.status_code == 200, reply.status_code
    info = reply.json()
    assert info["devices"][0].get("mode") == "compute", "missing device mode"
    assert info["devices"][0]["status"] == "offline" and info["plans"]["hello"]["selected"] is None
    assert info["plans"]["hello"]["files"] == 1 and info["server"]["host"]
    assert all(
        value not in reply.text
        for value in ("owner", "private", "alias", "offline-lab", "/project", "snapshot", "f" * 64)
    )
    assert c.post(route + "/devices", json={"id": "pc"}).status_code in (404, 405)
    assert info["plans"]["hello"].get("assignment") == "auto", "no assignment info"
    assert info.get("management") is False, "management must be explicit"
    assert "revision" not in info["devices"][0] and not info.get("pending")
    assert "permissions" not in info["devices"][0]
    stage_registration(state_dir)
    import_endpoint = route + "/device-import"
    assert not c.get(route + "/devices").json().get("enrollments")
    assert c.post(import_endpoint, json=dict(id="portable", revision="f" * 32)).status_code == 403
    frozen = (state_dir / "devices.json").read_bytes()
    endpoint = route + "/device-control"
    link_endpoint = route + "/device-link"
    assert c.post(link_endpoint, json=dict(id="pc", revision="1" * 32)).status_code == 403
    assert c.post(endpoint, json=dict(action="pause", id="pc", revision="c" * 32)).status_code == 403
    assert c.post(endpoint, json=dict(action="resume-agent", id="pc", revision="c" * 32)).status_code == 403
    assign_endpoint = route + "/project-assignment"
    assert (
        c.post(assign_endpoint, json=dict(recipe="hello", device="pc", revision="f" * 32)).status_code
        == 403
    )
    from copy import deepcopy
    from unittest.mock import patch

    settings: dict = deepcopy(config)
    settings["plugins"]["entries"][name]["settings"]["enable_device_management"] = True
    func = next(getattr(r, "endpoint", None) for r in app.routes if getattr(r, "path", None) == endpoint)
    assert func is not None
    with patch.dict(
        func.__globals__, {"load_config_readonly": lambda: settings, "_desktop_owner": lambda: False}
    ):
        assert c.get(route + "/devices").json()["management"] is False, (
            "management leaked to another service"
        )
        assert (
            c.post(
                route + "/device-control", json=dict(action="pause", id="pc", revision="a" * 32)
            ).status_code
            == 403
        )
    with patch.dict(
        func.__globals__, {"load_config_readonly": lambda: settings, "_desktop_owner": lambda: True}
    ):
        enabled = c.get(route + "/devices").json()
        assert enabled["management"] is True
        assert enabled["devices"][0]["permissions"] == {"compute": True}
        rev = enabled["devices"][0]["revision"]
        from types import SimpleNamespace
        link_request = dict(id="pc", revision=rev)
        link_result = dict(route="lan", connect_ms=115, rtt_ms=6, upload_mbps=35, download_mbps=63,
                           bytes_each=1048576, measured_at=1800000000, variation=dict(samples=3, spread_pct=15))
        def measure(controller, root, command, *, timeout):
            assert controller.name == "dispatch.py" and command == ["measure-link", "pc", rev] and timeout == 25
            return SimpleNamespace(returncode=0, stdout=json.dumps(dict(link_request, **link_result)))
        with patch.dict(func.__globals__, {"_run": measure}):
            for extra in (dict(route="wifi"), dict(host="other"), dict(command="measure"), dict(id="../server")):
                assert c.post(link_endpoint, json=dict(link_request, **extra)).status_code == 400
            got = c.post(link_endpoint, json=link_request)
            assert got.status_code == 200 and got.json() == dict(link_request, **link_result)
            for bad in (dict(upload_mbps=True), dict(bytes_each=1 << 30), dict(extra="private"), dict(rtt_ms=-1),
                        dict(variation=dict(samples=1, spread_pct=101)), dict(variation=None)):
                with patch.dict(link_result, bad):
                    assert c.post(link_endpoint, json=link_request).status_code == 503
        view_links = func.__globals__["_inventory"]
        sample_data: dict = dict(checked=1, server=dict(host="lab", metrics={}), plans={}, devices=[dict(
            id="pc", revision=rev, route="lan", metrics={}, link=link_result)])
        assert view_links(sample_data, True)["devices"][0]["link"] == link_result
        assert "link" not in view_links(sample_data, False)["devices"][0]
        model = dict(name='demo', available=True, running=False)
        sample_data['devices'][0]['local_model'] = dict(model, port=8000, task='not for UI')
        assert view_links(sample_data, True)['devices'][0]['local_model'] == model
        sample_data['devices'][0]['local_model']['running'] = 1
        assert 'local_model' not in view_links(sample_data, True)['devices'][0]
        observed = dict(names=['test-model'], approved=False, running=False, state='online', busy=None)
        sample_data['devices'][0].update(agent_check='prepared', model_inventory=dict(observed, secret_field='private'))
        actual = view_links(sample_data, True)['devices'][0]
        assert actual.get('agent_check') == 'prepared' and actual.get('model_inventory') == observed
        sample_data['devices'][0].update(agent_check='unexpected', model_inventory=dict(observed, names=['../path']))
        assert 'model_inventory' not in view_links(sample_data, True)['devices'][0]
        assert 'agent_check' not in view_links(sample_data, True)['devices'][0]
        assert c.post(link_endpoint, json=dict(id="pc", revision="f" * 32)).status_code == 409
        packet = dict(state="pending", id="portable", operations=[], revision="c" * 32, route="cable",
                      server="lab", number="cab012ab", consent="waiting", ticket="private")
        budgets = []
        def reply(*args, **kwargs):
            budgets.append(kwargs.get("timeout", 12))
            return SimpleNamespace(returncode=0, stdout=json.dumps(packet))
        with patch.dict(func.__globals__, {"_run": reply}):
            check = dict(action="check", id="portable", revision="f" * 32)
            for choice in ("waiting", "denied", "approved"):
                packet["consent"] = choice
                response = c.post(endpoint, json=check)
                assert response.status_code == 200 and response.json() == {
                    k: v for k, v in packet.items() if k != "ticket"
                }, "missing Windows confirmation fields"
            for key, invalid in (("consent", "consumed"), ("number", "!"), ("server", "bad/name")):
                with patch.dict(packet, {key: invalid}):
                    assert c.post(endpoint, json=check).status_code == 503
            assert c.post(endpoint, json=dict(check, consent="approved")).status_code == 400
            assert all(timeout == 12 for timeout in budgets)
            with patch.dict(packet, state="active"):
                assert c.post(endpoint, json=dict(check, action="activate")).status_code == 200
            assert budgets[-1] == 20, "allow two Windows probes plus process startup"
        request = dict(action="pause-compute", id="pc", revision=rev)
        for action in ("pause-agent", "resume-agent", "resume-compute"):
            assert c.post(endpoint, json=dict(request, action=action)).status_code == 409
        assert c.post(endpoint, json=dict(request, permissions={"agent": True})).status_code == 400
        assert (state_dir / "devices.json").read_bytes() == frozen
        held = c.post(endpoint, json=request)
        assert held.status_code == 200 and held.json()["state"] == "active"
        assert c.post(endpoint, json=request).status_code == 409
        view = c.get(route + "/devices").json()["devices"][0]
        assert view["permissions"] == {"compute": False} and view["mode"] == "monitor"
        assert held.json()["revision"] == view["revision"] != rev
        restored = c.post(endpoint, json=dict(request, action="resume-compute", revision=view["revision"]))
        assert restored.status_code == 200
        enabled = c.get(route + "/devices").json()
        assert enabled["devices"][0]["permissions"] == {"compute": True}
        assert enabled["devices"][0]["revision"] == restored.json()["revision"] != rev
        frozen = (state_dir / "devices.json").read_bytes()
        recipe_file = state_dir / "recipes.json"
        original_recipe = recipe_file.read_bytes()
        plan = enabled["plans"]["hello"].get("placement")
        assert plan and plan["device"] == "auto" and plan["devices"] == ["pc"], (
            "placement options missing"
        )
        pin = dict(recipe="hello", device="pc", revision=plan["revision"])
        for extra in (
            dict(path="/server/file"),
            dict(alias="private"),
            dict(device="../pc"),
            dict(recipe="-x"),
        ):
            assert c.post(assign_endpoint, json={**pin, **extra}).status_code == 400
        assert c.post(assign_endpoint, json=dict(pin, device="not-allowed")).status_code == 409
        pinned = c.post(assign_endpoint, json=pin)
        assert pinned.status_code == 200 and pinned.json() == dict(recipe="hello", device="pc")
        stored = (state_dir / "assignments.json").read_bytes()
        assert json.loads(stored)["hello"] == "pc"
        assert c.post(assign_endpoint, json=dict(pin, device="auto")).status_code == 409
        assert (state_dir / "assignments.json").read_bytes() == stored
        plan = c.get(route + "/devices").json()["plans"]["hello"]
        assert plan["assignment"] == "pc" and plan["placement"]["device"] == "pc"
        rev = enabled["devices"][0]["revision"]
        payload = dict(action="pause", id="pc", revision=rev)
        for extra in (
            dict(alias="arbitrary"),
            dict(id="../elsewhere"),
            dict(action="prepare"),
            dict(revision=""),
            dict(id=13),
            dict(action=["pause"]),
        ):
            assert c.post(endpoint, json={**payload, **extra}).status_code == 400
        assert (state_dir / "devices.json").read_bytes() == frozen
        paused = c.post(endpoint, json=payload)
        assert paused.status_code == 200
        assert set(paused.json()) == {"id", "state", "revision"} and paused.json()["state"] == "paused"
        assert c.post(endpoint, json=payload).status_code == 409
        assert c.get(route + "/devices").json()["devices"][0]["status"] == "paused"
        assert (
            c.post(
                assign_endpoint, json=dict(pin, device="auto", revision=plan["placement"]["revision"])
            ).status_code
            == 409
        )
        placement = c.get(route + "/devices").json()["plans"]["hello"]["placement"]
        assert placement["devices"] == [] and placement["device"] == "pc"
        request = dict(pin, revision=placement["revision"])
        assert c.post(assign_endpoint, json=request).status_code == 409
        assert c.post(assign_endpoint, json=dict(request, device="auto")).status_code == 200
        assert "hello" not in json.loads((state_dir / "assignments.json").read_bytes())
        assert c.get(route + "/devices").json()["plans"]["hello"]["assignment"] == "auto"
        assert recipe_file.read_bytes() == original_recipe
        auto_bytes = (state_dir / "assignments.json").read_bytes()
        assert (
            c.post(
                endpoint, json=dict(payload, action="resume", revision=paused.json()["revision"])
            ).status_code
            == 409
        )
        assert c.get(route + "/devices").json()["devices"][0]["status"] == "paused"
        inventory = c.get(route + "/devices")
        catalog = state_dir / "trusted-workers.json"
        template = dict(id="station", os="linux", host="Desktop-lab", user="private-user",
                        root="/private/installation", python="/usr/bin/python3",
                        routes=[dict(name="lan", alias="private-connection")])
        catalog.write_text(json.dumps({"workers": [template], "discover_tailnet": True, "discover_lan": ["eth0"]}))
        catalog.chmod(0o600)
        candidates = c.get(route + "/devices")
        found = [x for x in candidates.json()["enrollments"] if x["id"] == "station"]
        assert len(found) == 1 and found[0].get("source") == "trusted", "missing trusted connection"
        assert all(x not in candidates.text for x in ("private-connection", "private-user", "/private/installation"))
        assert not candidates.json()["pending"]
        assert candidates.json().get("nearby") == [], "offline discovery must have no candidates"
        assert candidates.json().get("lan_unavailable") is True, "offline LAN service not reported"
        catalog.unlink()
        [offer] = inventory.json()["enrollments"]
        assert set(offer) == {"id", "host", "os", "route", "revision"}
        assert offer["id"] == "portable" and not inventory.json()["pending"]
        assert all(
            value not in inventory.text
            for value in (
                "trusted-test-alias",
                "private-user",
                "/private/installation",
                "b" * 32,
            )
        )
        request = {k: offer[k] for k in ("id", "revision")}
        for extra in (
            dict(registration={"device": {}}),
            dict(path="/server/file"),
            dict(owner="b" * 32),
            dict(alias="trusted-test-alias"),
            dict(command="no"),
            dict(id="../portable"),
        ):
            assert c.post(import_endpoint, json={**request, **extra}).status_code == 400
        for change in (dict(id="unstaged"), dict(revision="f" * 32)):
            assert c.post(import_endpoint, json={**request, **change}).status_code == 409
        assert not c.get(route + "/devices").json()["pending"]
        assert c.post(import_endpoint, json=request).json()["state"] == "pending"
        imported = c.get(route + "/devices").json()
        assert [x["id"] for x in imported["pending"]] == ["portable"] and not imported["enrollments"]
        assert not (state_dir / "enrollments/portable.json").exists()
        assert c.post(import_endpoint, json=request).status_code == 409
        assert (state_dir / "assignments.json").read_bytes() == auto_bytes
        assert recipe_file.read_bytes() == original_recipe
    first = state()
    assert first["recipes"] == ["hello"] and not first["tasks"] and first["watching"] is False
    for obj in (
        {"recipe": "../private"},
        {"recipe": "hello", "cmd": "no"},
        {"recipe": "unknown"},
        {"operation": "java"},
    ):
        assert c.post(route + "/submit", json=obj).status_code in (400, 403, 422)
    assert not state()["tasks"]
    record = c.post(route + "/submit", json={"recipe": "hello"})
    assert record.status_code == 200, record.status_code
    assert record.json() == c.post(route + "/submit", json={"recipe": "hello"}).json()
    second = state()
    assert (
        second["tasks"] == [record.json()]
        and set(record.json()) == {"task_id", "recipe", "status"}
        and record.json()["status"] == "ready"
    )
    assert c.post(route + "/once").status_code in (404, 405)
    assert not Path("/qa/profile/kanban.db").exists()
    access = route + '/chat-access'
    toggle = route + '/chat-permission'
    chat = dict(profile='default', session='20260102_010203_aabbccdd')
    assert c.post(access, json=chat).status_code == 403, 'missing owner-only chat permissions'
    import sqlite3
    test_home = Path('/qa/profile')
    with sqlite3.connect(test_home / 'state.db') as db:
        db.execute('create table sessions(id text primary key, source text)')
        db.execute('insert into sessions values (?, ?)', (chat['session'], 'desktop'))
        db.execute('insert into sessions values (?, ?)', ('local-only', 'cli'))
    linked = state_dir / 'catalog-chats.json'
    linked.write_text(json.dumps({'hello': dict(session='another', profile='default', operation='java', snapshot='f'*64)}))
    linked.chmod(0o600)
    settings['plugins']['entries'][name]['settings'].update(enable_tools=True, enable_chat_catalog=True,
                                                             enable_chat_builds=True, enable_chat_reviews=True)
    with patch.dict(func.__globals__, {'load_config_readonly': lambda: settings, '_desktop_owner': lambda: True}), \
            patch('hermes_constants.profile_name_for_home', return_value='default'):
        denied = c.post(access, json=dict(chat, profile='other'))
        assert denied.status_code == 403, (denied.status_code, denied.text[:120])
        assert c.post(access, json=dict(chat, session='local-only')).status_code == 403
        assert c.post(access, json=dict(chat, session='missing')).status_code == 403
        assert c.post(access, json=dict(chat, path='/x')).status_code == 400
        # The previous scenario deliberately left the only approved PC paused.
        paused_view = c.post(access, json=chat).json()
        assert paused_view['projects'][0]['available'] is False
        stale = dict(chat, recipe='hello', enabled=True, revision=paused_view['revision'])
        assert c.post(toggle, json=stale).status_code == 409
        (state_dir / 'devices.json').write_bytes(frozen)
        assert c.post(toggle, json=stale).status_code == 409
        result = c.post(access, json=chat)
        assert result.status_code == 200 and result.headers['cache-control'] == 'no-store'
        view = result.json()
        assert view['projects'] == [dict(recipe='hello', operation='java', enabled=False,
                                         available=True, files=1, snapshot='f'*64)]
        assert not any(v in result.text for v in ('/project', 'another', chat['session']))
        change = dict(chat, recipe='hello', enabled=True, revision=view['revision'])
        assert c.post(toggle, json=dict(change, enabled=1)).status_code == 400
        assert c.post(toggle, json=dict(change, command='no')).status_code == 400
        new = c.post(toggle, json=change)
        assert new.status_code == 200 and new.json()['projects'][0]['enabled']
        assert c.post(access, json=chat).json() == new.json()
        assert c.post(toggle, json=change).status_code == 409
        revoke = dict(change, revision=new.json()['revision'], enabled=False)
        assert c.post(toggle, json=revoke).json()['projects'][0]['enabled'] is False
        assert c.post(access, json=chat).json()['projects'][0]['enabled'] is False
        assert state()['tasks'] == second['tasks']
    # SSH is replaced with /usr/bin/false inside this namespace.
    check = subprocess.run([sys.executable, '-IB', '/code/src/hermes_compute/controller/dispatch.py',
                            '--root', str(state_dir), 'once'], capture_output=True, timeout=6)
    assert check.returncode == 0 and json.loads(check.stdout)['status'] == 'waiting', check.stderr
    assert state()['tasks'] == [dict(record.json(), reason='no_online_device')], 'missing queue reason'
    print("panel verified")
