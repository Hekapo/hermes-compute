"""Build the two pinned, flat zipapps without shipping controller-only files."""
import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
# The first file in each allowlist supplies __main__.py. Order is part of the digest.
WORKER = (
    "worker/worker_main.py",
    "controller/model_task.py",
    "agents/project_agent.py",
    "repository/repo_client.py",
    "repository/repo_policy.py",
    "repository/repo_scope.py",
    "repository/source_tree.py",
    "repository/source_git.py",
    "repository/source_channel.py",
    "agents/agent_session.py",
    "projects/project_wire.py",
    "projects/project_space.py",
    "network/routes.py",
    "common/wire.py",
    "worker/storage.py",
    "projects/snapshot.py",
    "platform/meters.py",
    "worker/tasks.py",
    "platform/linuxbox.py",
    "platform/native_windows.py",
    "platform/android.py",
)
RECEIVER = (
    "agents/session_receiver.py",
    "agents/session_windows.py",
    "agents/agent_session.py",
    "worker/storage.py",
)


def flat_source(relative):
    """Restore the original zipapp imports, not the package layout on the host."""
    data = (PACKAGE / relative).read_bytes().replace(b"\r\n", b"\n")
    # Only import statements at the start of a line, never inline child scripts.
    data = re.sub(rb"(?m)^([ \t]*)from hermes_compute\.\w+ import (\w+)",
                  rb"\1import \2", data)
    data = re.sub(rb"(?m)^([ \t]*)from hermes_compute\.\w+\.(\w+) import ",
                  rb"\1from \2 import ", data)
    if relative == "controller/model_task.py":
        data = data.replace(b"Path(__file__).resolve().parents[2]", b"Path(__file__).resolve().parent")
    if b"from hermes_compute." in data or b"import hermes_compute" in data:
        raise ValueError(f"unsupported package import in {relative}")
    return data


def contents_for(*, receiver=False):
    files = RECEIVER if receiver else WORKER
    contents = {}
    for number, relative in enumerate(files):
        name = Path(relative).name if number else "__main__.py"
        if name in contents:
            raise ValueError(f"duplicate zipapp entry: {name}")
        contents[name] = flat_source(relative)
    return contents
