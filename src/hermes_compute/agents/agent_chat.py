"""Visible-chat delegation to a full peer Hermes. Controller only; never bundled with a Worker.

A run executes inside the peer's own Hermes session (``session_id`` = ``compute-<job>``), so a
human can open that chat, watch it, stop it, or continue it later in the same session. Progress
travels as narrow status transitions (state changes and counters), never as a log stream.
"""
import time

from hermes_compute.common.wire import digest

MAX_TASK = 32 * 1024
MAX_OUTPUT = 256 * 1024
DEFAULT_DEADLINE = 900.0
ACTIVE = ("queued", "started", "running", "waiting_for_approval")
FAILED_STATES = ("failed", "cancelled", "interrupted")


class AgentTaskError(RuntimeError):
    pass


def session_for(job):
    slug = job.casefold().replace("_", "-")
    assert slug.startswith("compute-") and len(slug) <= 56, "invalid job id"
    return slug


def launch(client, task, session_id, attempt):
    if not (isinstance(task, str) and task.strip() and len(task.encode()) <= MAX_TASK):
        raise AgentTaskError("invalid agent task")
    response = client.start(task, attempt, session_id=session_id)
    run_id = response.get("run_id")
    from hermes_compute.agents.agent_runs import RUN
    if not (isinstance(run_id, str) and RUN.fullmatch(run_id)):
        raise AgentTaskError("invalid agent run")
    return run_id


KNOWN = ACTIVE + ("completed",) + FAILED_STATES


def watch(client, run_id, *, deadline=None, report=lambda **_: None, poll=5.0, clock=time.monotonic):
    """Poll one run; report every state change; return the completed status view.

    ``report`` receives narrow events (``state``, ``elapsed``) — the panel shows these, not logs.
    """
    limit = deadline if deadline is not None else clock() + DEFAULT_DEADLINE
    previous = None
    errors = 0
    while True:
        remaining = limit - clock()
        if remaining <= 0:
            raise AgentTaskError("agent deadline exceeded")
        try:
            view = client.status(run_id)
            errors = 0
        except (OSError, ValueError):
            errors += 1
            if errors > 3:
                raise AgentTaskError("agent status lost")
            time.sleep(min(remaining, poll * 2 ** errors))
            continue
        state = view.get("status")
        if state not in KNOWN:
            raise AgentTaskError("unexpected agent state")
        if state != previous:
            report(event="state", state=state, elapsed=round(clock(), 3))
            previous = state
        if state == "completed":
            output = view.get("output")
            if not (isinstance(output, str) and output.strip()
                    and len(output.encode()) <= MAX_OUTPUT):
                raise AgentTaskError("invalid agent output")
            return view
        if state in FAILED_STATES:
            raise AgentTaskError("agent " + state)
        time.sleep(min(poll, max(0.0, limit - clock())))


def stop(client, run_id):
    return client.stop(run_id)


def receipt(run_id, session_id, view, task):
    output = view["output"]
    return {
        "run_id": run_id,
        "session_id": session_id,
        "status": "done",
        "task_sha256": digest(task.encode()),
        "output": output,
        "sha256": digest(output.encode()),
        "usage": view.get("usage"),
    }
