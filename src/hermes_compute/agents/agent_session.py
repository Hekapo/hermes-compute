"""Per-run profile and one-request text boundary for a dedicated Hermes Gateway.

The supervisor owns process lifetime. This is not an OS sandbox for arbitrary agents.
"""

import json
import os
import secrets
import stat
import sys
import threading
from pathlib import Path

from hermes_compute.worker import storage


class Profile:
    """One unique private directory under an existing, owner-selected cache."""

    def __init__(self, base):
        self.base = Path(base)
        self.path = self.base / ("hc-session-" + secrets.token_hex(12))
        self.home = self.path / "peer"
        self.work = self.path / "work"
        self.cleaned = self.active = False
        self._identity = None

    def __enter__(self):
        if self._identity is not None:
            raise RuntimeError("profile already used")
        if os.name == "nt" and sys.version_info < (3, 13):
            raise RuntimeError("private directory support required")
        if not self.base.is_absolute() or self.base.resolve(strict=True) != self.base:
            raise ValueError("unsafe session base")
        for path in self.base.parents:
            storage._inspect(path, kind=stat.S_IFDIR)
        anchor = storage._inspect(self.base, kind=stat.S_IFDIR)
        self.path.mkdir(mode=0o700, exist_ok=False)
        self._identity = storage._inspect(self.path, anchor.mount, stat.S_IFDIR).identity()
        self._anchor = anchor
        self._root = self.path
        try:
            for name in ("peer", "home", "tmp", "work", "runtime", "desktop"):
                (self.path / name).mkdir(mode=0o700)
        except BaseException:
            self.remove()
            raise
        return self

    def environment(self, install, python_dir):
        if not self._identity or self.cleaned:
            raise RuntimeError("profile unavailable")
        home = self.path / "home"
        temp = self.path / "tmp"
        # Never pass ambient provider, plugin or SSH credentials to the child.
        keys = ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "SystemDrive", "USERNAME",
                "PROGRAMFILES", "PROGRAMDATA", "COMPUTERNAME", "NUMBER_OF_PROCESSORS",
                "PROCESSOR_ARCHITECTURE")
        env = {k: os.environ[k] for k in keys if k in os.environ}
        search = [str(python_dir)]
        if os.name == "nt":
            windows = Path(env["SystemRoot"])
            search.extend([str(windows / "System32"), str(windows)])
        env.update(
            PATH=os.pathsep.join(search), HOME=str(home), USERPROFILE=str(home),
            TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp), APPDATA=str(home), LOCALAPPDATA=str(home),
            HERMES_HOME=str(self.home), HERMES_BASE_HOME=str(self.home),
            HERMES_SHARED_AUTH_DIR=str(home), HERMES_INSTALL_ROOT=str(install),
            HERMES_RUNTIME_DIR=str(self.path / "runtime"), HERMES_DESKTOP_USER_DATA_DIR=str(self.path / "desktop"),
            HERMES_DESKTOP_CWD=str(self.work), HERMES_DESKTOP_TMPDIR=str(temp),
            HERMES_DESKTOP_ISOLATED_BACKEND="1", HERMES_DESKTOP_SKIP_PROTOCOL_REGISTRATION="1",
            HERMES_DESKTOP_CDP_PORT="off", HERMES_DISABLE_LAZY_INSTALLS="1", HERMES_NO_TELEMETRY="1",
            HERMES_SKIP_UPDATE_CHECK="1", HERMES_NO_AUTO_UPDATE="1", PYTHONUTF8="1",
            PYTHONDONTWRITEBYTECODE="1", NO_PROXY="localhost,127.0.0.1",
            CODEX_HOME=str(home / "codex"), XDG_CACHE_HOME=str(temp / "cache"),
        )
        return env

    def remove(self):
        if self.active or os.path.lexists(self.home / "gateway.pid"):
            raise RuntimeError("gateway still running or unconfirmed")
        if not self._identity or self.cleaned or self.path != self._root:
            raise RuntimeError("unexpected session directory")
        if self.base.resolve(strict=True) != self.base:
            raise ValueError("session base changed")
        anchor = storage._inspect(self.base, self._anchor.mount, stat.S_IFDIR)
        entry = storage._inspect(self.path, anchor.mount, stat.S_IFDIR)
        if anchor.identity() != self._anchor.identity() or entry.identity() != self._identity:
            raise ValueError("session directory changed")
        storage._erase(self.path, anchor.mount)
        self.cleaned = True

    def __exit__(self, *_):
        self.remove()


class TextGate:
    """The trusted model relay, not the remote caller, supplies approved text and model."""

    def __init__(self, model, approved):
        if not isinstance(model, str) or not model or not isinstance(approved, str) or not approved:
            raise ValueError("missing approval")
        self.model, self.approved = model, approved
        self._lock = threading.Lock()
        self._sent = False

    def request(self, body):
        messages = body.get("messages")
        stream = body.get("stream", False)
        if (body.get("model") != self.model or type(stream) is not bool
                or any(body.get(k) for k in ("tools", "tool_choice", "functions", "function_call"))
                or type(messages) is not list or not messages
                or any(type(m) is not dict or m.get("role") != "system" for m in messages[:-1])
                or messages[-1] != {"role": "user", "content": self.approved}):
            raise ValueError("not an approved text request")
        with self._lock:
            if self._sent:
                raise ValueError("model request already consumed")
            self._sent = True
        # Do not export the Gateway system prompt, local settings or unknown extension fields.
        return dict(model=self.model, stream=stream, max_tokens=1024,
                    messages=[dict(role="user", content=self.approved)])


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate model field")
    return obj


def checked_text(raw, stream):
    """Buffer before release. Only the returned text may cross back to the Gateway."""
    if not raw or len(raw) > 1024 * 1024:
        raise ValueError("invalid model response size")
    if stream:
        lines = [line for line in raw.splitlines() if line.strip()]
        if not lines or lines[-1] != b"data: [DONE]" or not all(line.startswith(b"data: ") for line in lines):
            raise ValueError("incomplete model response")
        chunks = [line[6:] for line in lines[:-1]]
    else:
        chunks = [raw]
    result = []
    for chunk in chunks:
        packet = json.loads(chunk, object_pairs_hook=_unique)
        choices = packet.get("choices") if type(packet) is dict else None
        if type(choices) is not list or len(choices) > 1 or packet.get("error"):
            raise ValueError("invalid model response")
        if not choices:
            continue
        choice = choices[0]
        if type(choice) is not dict or choice.get("finish_reason") not in (None, "stop"):
            raise ValueError("incomplete model answer")
        msg = choice.get("delta" if stream else "message")
        if (type(msg) is not dict or msg.get("role", "assistant") != "assistant"
                or msg.get("function_call") or msg.get("tool_calls")):
            raise ValueError("non-text model response")
        content = msg.get("content")
        if content is not None:
            if not isinstance(content, str):
                raise ValueError("non-text model content")
            result.append(content)
    text = "".join(result)
    if not text.strip() or len(text.encode()) > 65536:
        raise ValueError("invalid model output")
    return text


def completion(model, text, stream):
    """Encode a validated answer, never forward raw upstream bytes or hidden fields."""
    import time

    header = dict(id="chatcmpl-" + secrets.token_hex(12), created=int(time.time()), model=model)
    msg = dict(role="assistant", content=text)
    if not stream:
        return json.dumps(dict(header, object="chat.completion", choices=[
            dict(index=0, message=msg, finish_reason="stop")])).encode()
    chunks = []
    for delta, reason in ((msg, None), ({}, "stop")):
        chunk = dict(header, object="chat.completion.chunk", choices=[
            dict(index=0, delta=delta, finish_reason=reason)])
        chunks.append(b"data: " + json.dumps(chunk).encode() + b"\n\n")
    return b"".join(chunks) + b"data: [DONE]\n\n"


def supervise(profile, peer, receive):
    """Run one bounded control session; never erase a live or unverified profile."""
    with profile:
        profile.active = True
        try:
            info = peer.start(profile)
            if info.get("ready") is not True:
                raise RuntimeError("Gateway not ready")
            receive(info)
        finally:
            closed = peer.stop()
            if closed.get("free") is not True or closed.get("left") != 0:
                raise RuntimeError("unconfirmed Gateway shutdown")
            profile.active = False
    return dict(closed, removed=profile.cleaned)
