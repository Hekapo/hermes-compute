"""Run with tests/e2e/run_kanban.py --review. Real registry and queue, offline Peer fixture."""

import json
import threading
import time
import os
import shutil
import sys
from pathlib import Path
from unittest.mock import Mock, patch

if not (sys.flags.isolated and sys.flags.dont_write_bytecode and __debug__
        and os.environ.get("HERMES_HOME") == "/qa/profile"
        and os.environ.get("COMPUTE_QA_OUTER_NETNS")
        and os.readlink("/proc/self/ns/net") != os.environ["COMPUTE_QA_OUTER_NETNS"]
        and os.statvfs("/code").f_flag & os.ST_RDONLY):
    raise RuntimeError("missing offline namespace")
sys.path[:0] = ["/src", "/code/src"]
from hermes_compute.controller import dispatch as d  # noqa: E402
from hermes_compute.projects import snapshot  # noqa: E402

root = Path("/qa/state")
root.mkdir(mode=0o700)
(root / "board").mkdir(mode=0o700)
project = Path("/qa/project")
project.mkdir(mode=0o700)
(project / "check.py").write_text("def add(a,b): return a-b\n")
pin = snapshot.key(snapshot.collect(project, ["check.py"])[0])
rule = dict(operation="analysis", project=str(project), include=["check.py"], snapshot=pin, devices=["node"])
peer = dict(address="100.111.222.33", port=51021, recipes={"review": pin, "other": pin})
dev = dict(id="node", host="offline-peer", user="fixture", os="linux", owner="a" * 32,
           root="/worker", python="/usr/bin/python3", routes=[dict(name="lan", alias="offline")],
           profile=dict(mode="agent", peer=peer))
d.compute.save(root / "devices.json", dict(devices=[dev]))
d.compute.save(root / "recipes.json", dict(review=rule, other=rule))
policy = root / "review-chats.json"
allowed = dict(session="origin-chat", profile="default", snapshot=pin)
d.compute.save(policy, dict(review=allowed, other=allowed))
shutil.copytree("/code/plugins/hermes-compute", "/qa/profile/plugins/hermes-compute")
settings = dict(controller="/code/src/hermes_compute/controller/dispatch.py", root=str(root), enable_tools=True, enable_chat_reviews=True, enable_chat_catalog=True, enable_chat_builds=True, review_wait_seconds=2)
entry = dict(enabled=True, settings=settings)
config = dict(plugins=dict(enabled=["hermes-compute"], auto_apply=False, entries={"hermes-compute": entry}))
Path("/qa/profile/config.yaml").write_text(json.dumps(config))
from gateway.session_context import set_session_vars, clear_session_vars  # noqa: E402
from hermes_cli.plugins import discover_plugins  # noqa: E402
from tools.registry import registry  # noqa: E402
from hermes_compute.controller.compute_kanban import Queue  # noqa: E402

discover_plugins()
assert registry.get_entry("compute_status"), "existing Compute tool unavailable"
assert registry.get_entry("compute_review"), "no review delivery tool"
assert registry.get_entry("compute_catalog"), "catalog not available in chat"
assert "сначала уточни" in registry.get_entry("compute_catalog").schema["description"].lower()
assert registry.get_entry("compute_build"), "build result not available in chat"
board = Queue(root / "board")
reg = d.devices(d.load(root / "devices.json"))


def call(session="origin-chat", profile="default", source="desktop", name="review", **extra):
    tokens = set_session_vars(session_id=session, profile=profile, source=source)
    try:
        return json.loads(registry.dispatch("compute_review", dict(recipe=name, **extra)))
    finally:
        clear_session_vars(tokens)


os.environ["HERMES_SESSION_ID"] = "origin-chat"
assert "error" in json.loads(registry.dispatch("compute_review", {"recipe": "review"}))
assert "error" in call("stranger") and "error" in call(profile="other")
assert "error" in call(source="telegram") and "error" in call(task_id="t_12345678")
assert not board.ready()
for identity, expected in (("origin-chat", ["other", "review"]), ("stranger", [])):
    ctx = set_session_vars(session_id=identity, profile="default", source="desktop")
    try:
        catalog = json.loads(registry.dispatch("compute_catalog", {}))
        assert [x["recipe"] for x in catalog["projects"]] == expected
        assert all(x["tool"] == "compute_review" and x["allowed_devices"] == 1 for x in catalog["projects"])
        assert "offline-peer" not in str(catalog) and "check.py" not in str(catalog)
    finally:
        clear_session_vars(ctx)
assert not board.ready()
row = call()
assert row.get("status") == "ready", list(row)
assert call() == row and len(board.ready()) == 1
assert "origin-chat" not in str(board.recent())
with patch.object(d.compute, 'request', side_effect=EOFError('private host')):
    assert d.once(root, board, reg)['status'] == 'waiting'
    waiting = dict(row, reason='no_online_device')
    assert d.status(root, board, row['task_id']) == waiting, 'missing offline reason'
    assert d.overview(root, board)['tasks'] == [waiting]
    assert call() == waiting and len(board.ready()) == 1
    status_reply = registry.dispatch('compute_status', {'task_id': row['task_id']})
    assert isinstance(status_reply, str) and json.loads(status_reply) == waiting
with patch.object(d, '_agent_choice', return_value={'selected': None, 'reasons': {'node': ['cpu_high']}}):
    assert d.once(root, board, reg)['status'] == 'waiting'
    assert d.status(root, board, row['task_id']) == row, 'stale offline reason'
with patch.object(d.compute, 'request', side_effect=EOFError):
    assert d.once(root, board, reg)['status'] == 'waiting'
    assert d.status(root, board, row['task_id']) == waiting
api = Mock()
run = "run_" + "7" * 32
api.start.return_value = dict(run_id=run, status="started", replayed=False)
api.status.return_value = dict(run_id=run, status="completed", output="Private review: use +")
with patch.object(d, "agent_transport", return_value=api), \
        patch.object(d, "_agent_choice", return_value={"selected": "node"}):
    replies = []
    waiter = threading.Thread(target=lambda: replies.append(call()))
    waiter.start()
    try:
        time.sleep(0.65)
        assert waiter.is_alive(), "review tool returned before dispatcher finished"
        assert d.once(root, board, reg)["status"] == "done"
        assert d.once(root, board, reg) == {"status": "empty"}
        api.start.assert_called_once()
        assert 'reason' not in d.status(root, board, row['task_id'])
    finally:
        waiter.join(timeout=4)
    result, = replies
    assert result["task_id"] == row["task_id"] and result["analysis_text"] == api.status.return_value["output"]
    assert call() == result and "error" in call("stranger")
    assert "Private review" not in json.dumps(d.overview(root, board))
    assert "Private review" not in registry.dispatch("compute_status", {"task_id": row["task_id"]})
    # A grant for a second chat cannot transfer an existing reply. Revocation before
    # the network handoff must block the new task, not fall back to another executor.
    second_origin = d._grant_origin(dict(session="second-chat", profile="default"))
    before = d.chat_access(root, second_origin)
    enabled = d.chat_access(root, second_origin, dict(recipe="review", revision=before["revision"], enabled=True))
    ctx = set_session_vars(session_id="second-chat", profile="default", source="desktop")
    try:
        projects = json.loads(registry.dispatch("compute_catalog", {}))["projects"]
        assert [p["recipe"] for p in projects] == ["review"]
    finally:
        clear_session_vars(ctx)
    second = d.chat_review(root, board, "review", second_origin)
    assert second["status"] == "ready" and second["task_id"] != row["task_id"]
    api.check.side_effect = lambda: d.chat_access(
        root, second_origin, dict(recipe="review", revision=enabled["revision"], enabled=False))
    assert d.once(root, board, reg)["status"] == "blocked"
    api.start.assert_called_once()
    assert "error" in call("second-chat") and call() == result
    assert not (root / "results" / second["task_id"]).exists()
    api.check.side_effect = None
    policy.write_text(json.dumps(dict(review=dict(allowed, session="stranger"), other=allowed)))
    assert "error" in call() and "error" in call("stranger")
    policy.write_text(json.dumps(dict(review=allowed, other=allowed)))
    other = call(name="other")
    assert other["status"] == "ready"
    api.check.side_effect = lambda: policy.write_text(json.dumps(dict(review=allowed)))
    assert d.once(root, board, reg)["status"] == "blocked"
    api.start.assert_called_once()
    payload = next((root / "results" / row["task_id"]).glob("*/analysis.txt"))
    payload.write_text("tampered")
    assert "error" in call()
    print("review: registry, origin binding, one run, private delivery, revocation and integrity verified")
