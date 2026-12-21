"""One private Windows Hermes 1.0.8 Gateway per analysis. Not a service or a Worker command.

Use a dedicated supervisor process with the trusted payload's psutil and the owner-selected
cache directory. Admission and the text-only model relay belong to the controller.
"""

import hashlib
import ipaddress
import json
import os
import queue
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from hermes_compute.agents import agent_session


def _check(ok, message):
    if not ok:
        raise RuntimeError(message)


class Gateway:
    def __init__(self, payload, model, relay, api_address, api_port, local_port, api_key, model_key):
        import psutil

        _check(os.name == "nt" and sys.version_info >= (3, 13), "unsupported runtime")
        self.proc = self.adapter = self.profile = None
        self.ps = psutil
        self.supervisor = psutil.Process()
        self.owner = self.supervisor.username()
        self.payload = Path(payload)
        self.agent = self.payload / "hermes-agent"
        self.lib = self.payload / "venv/Lib/site-packages"
        self.cli = self.payload / "bin/hermes.exe"
        self.python = Path(sys.executable)
        for path in (self.agent, self.lib, self.cli, self.python, Path(psutil.__file__)):
            _check(path.resolve(strict=True) == path and path.is_relative_to(self.payload),
                   "foreign installation")
        endpoint = urlsplit(relay)
        tailnet = ipaddress.ip_network("100.64.0.0/10")
        _check(ipaddress.IPv4Address(api_address) in tailnet
               and ipaddress.IPv4Address(endpoint.hostname) in tailnet
               and endpoint.hostname != api_address and endpoint.scheme == "http"
               and relay == f"http://{endpoint.hostname}:{endpoint.port}/v1"
               and all(type(p) is int and 1024 <= p <= 65535 for p in (api_port, local_port, endpoint.port))
               and api_port != local_port, "invalid private endpoints")
        _check(model and len(api_key) >= 32 and len(model_key) >= 32 and api_key != model_key,
               "invalid session credentials")
        self.address, self.port, self.local = api_address, api_port, local_port
        self.model, self.relay = model, relay
        self._api_key, self._model_key = api_key, model_key

    def _children(self):
        return {p.pid: p.create_time() for p in self.supervisor.children(recursive=True)
                if p.is_running() and p.username() == self.owner}

    def _listeners(self):
        return [(c.laddr.ip, c.laddr.port, c.pid) for c in self.ps.net_connections(kind="tcp")
                if c.status == "LISTEN" and c.laddr.port in (self.port, self.local)]

    def start(self, profile):
        _check(self.profile is None and not self._children() and not self._listeners(), "busy receiver")
        self.profile = profile
        env = profile.environment(self.agent, self.python.parent)
        self.opts = dict(cwd=profile.work, stdin=subprocess.DEVNULL, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW)
        for name, value in (
            ("model.default", self.model), ("model.provider", "custom"), ("model.base_url", self.relay),
            ("platform_toolsets.api_server", "[]"), ("platform_toolsets.desktop", "[]"),
            ("platform_toolsets.cli", "[]"), ("tools.tool_search.enabled", "off"), ("toolsets", "[]"),
            ("plugins.auto_apply", "false"), ("agent.max_turns", "1"),
            ("auxiliary.title_generation.enabled", "false"),
        ):
            subprocess.run([self.cli, "config", "set", name, value], timeout=30, check=True, **self.opts)
        _check(not self._listeners() and not (profile.home / "gateway.pid").exists(), "busy receiver")
        env.update(API_SERVER_KEY=self._api_key, API_SERVER_HOST=self.address,
                   API_SERVER_PORT=str(self.port), OPENAI_API_KEY=self._model_key, OPENAI_BASE_URL=self.relay)
        self.proc = subprocess.Popen([self.cli, "gateway", "run", "--listen",
                                     f"127.0.0.1:{self.local}", "--external-supervisor"], **self.opts)
        deadline = time.monotonic() + 42
        while time.monotonic() < deadline and self.proc.poll() is None:
            sockets = self._listeners()
            children = self._children()
            for ip, port, pid in sockets:
                _check(pid in children and ((port == self.port and ip == self.address)
                       or (port == self.local and ip in ("127.0.0.1", "::1"))), "foreign listener")
                if port == self.port:
                    exe = Path(self.ps.Process(pid).exe()).resolve(strict=True)
                    _check(exe.is_relative_to(self.payload), "foreign Gateway")
                    self.adapter = pid, children[pid]
            if self.adapter:
                return dict(ready=True, host=socket.gethostname(), pid=self.adapter[0],
                            born=self.adapter[1], session=profile.path.name)
            time.sleep(0.35)
        raise RuntimeError("Gateway startup failed")

    def stop(self):
        if self.proc is None:
            return dict(free=True, left=len(self._children()), exit=None)
        home = self.profile.home
        marker = home / "gateway.pid"
        if self.proc.poll() is None and marker.is_file():
            pid = json.loads(marker.read_bytes())["pid"]
            current = self._children()
            _check(pid in current and self.adapter == (pid, current[pid]), "Gateway changed")
            _check(Path(self.ps.Process(pid).exe()).resolve().is_relative_to(self.payload), "foreign PID")
            code = (
                "import sys;sys.path[:0]=" + repr([str(self.agent), str(self.lib)])
                + ";from gateway.status import get_running_pid;"
                + "from hermes_cli.gateway_windows import _drain_gateway_pid;"
                + f"sys.exit(0 if get_running_pid()=={pid} and _drain_gateway_pid({pid},22) else 1)"
            )
            subprocess.run([self.python, "-IB", "-c", code], timeout=32, check=True, **self.opts)
        status = self.proc.wait(timeout=15)
        _check(not self._children() and not self._listeners() and not os.path.lexists(marker),
               "unconfirmed Gateway shutdown")
        receipt = dict(exit=status, free=True, left=0, rows={}, answers=[])
        db = home / "state.db"
        if db.is_file():
            _check(db.resolve() == db and db.stat().st_nlink == 1, "unexpected database")
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                _check(conn.execute("pragma quick_check").fetchall() == [("ok",)], "invalid history")
                receipt["rows"] = dict(conn.execute("select role,count(*) from messages group by role"))
                receipt["answers"] = [hashlib.sha256(text.encode()).hexdigest() for text, in conn.execute(
                    "select content from messages where role='assistant' and content is not null")]
        return receipt


def serve(cache, gateway, *, lifetime=300):
    """The SSH control pipe can acknowledge completion, never submit commands or paths."""
    _check(type(lifetime) is int and 10 <= lifetime <= 600, "invalid lifetime")

    def receive(info):
        replies = queue.Queue(maxsize=1)
        print(json.dumps(info), flush=True)
        threading.Thread(target=lambda: replies.put(sys.stdin.buffer.readline(64)), daemon=True).start()
        deadline = time.monotonic() + lifetime
        try:
            reply = replies.get(timeout=lifetime)
        except queue.Empty:
            return
        if reply != b"close\n":
            # Keep the existing run observable if the initiating connection is lost.
            time.sleep(max(0, deadline - time.monotonic()))

    return agent_session.supervise(agent_session.Profile(cache), gateway, receive)
