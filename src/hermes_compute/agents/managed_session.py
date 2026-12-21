"""One short-lived Windows Gateway under a running Compute dispatcher, not a shared API."""

import hmac
import http.client
import http.server
import ipaddress
import json
import re
import secrets
import socket
import subprocess
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from typing import cast

from hermes_compute.agents import agent_runs
from hermes_compute.agents import agent_session
from hermes_compute.network.routes import ID, command, decode, require
from hermes_compute.common.wire import digest, send


class Relay(http.server.BaseHTTPRequestHandler):
    """The peer may consume exactly one approved question. Never forward its HTTP headers."""

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        try:
            server = cast(_Server, self.server)
            require(self.client_address[0] == server.peer and self.path == '/v1/chat/completions',
                    'wrong caller')
            auth = self.headers.get_all('Authorization', [])
            require(len(auth) == 1 and hmac.compare_digest(auth[0], 'Bearer ' + server.secret),
                    'wrong session')
            lengths = self.headers.get_all('Content-Length', [])
            require(len(lengths) == 1 and not self.headers.get_all('Transfer-Encoding')
                    and lengths[0].isascii() and lengths[0].isdecimal(), 'invalid request framing')
            length = int(lengths[0])
            require(0 < length <= 1048576, 'invalid request size')
            raw = self.rfile.read(length)
            require(len(raw) == length, 'short request')
            clean = server.gate.request(decode(raw))
            conn = http.client.HTTPConnection('127.0.0.1', server.model_port, timeout=60)
            try:
                conn.request('POST', '/v1/chat/completions', json.dumps(clean).encode(),
                             {'Content-Type': 'application/json'})
                result = conn.getresponse()
                require(result.status == 200, 'local model refused')
                text = agent_session.checked_text(result.read(1048577), clean['stream'])
            finally:
                conn.close()
            payload = agent_session.completion(clean['model'], text, clean['stream'])
            server.answer = digest(text.strip().encode())
        except Exception:
            self.send_error(403)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream' if clean['stream'] else 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class _Server(http.server.HTTPServer):
    allow_reuse_address = False
    peer: str
    model_port: int
    gate: agent_session.TextGate
    secret: str
    answer: str | None

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b'tailscale0\0')
        socket.socket.bind(self.socket, self.server_address)
        self.server_address = self.socket.getsockname()

    def verify_request(self, request, client_address):
        request.settimeout(8)
        return client_address[0] == self.peer

    def handle_error(self, request, client_address):
        # Never log headers, bodies or session material, including on broken pipes.
        pass


@contextmanager
def _relay(address, peer, launch, text):
    with _Server((address, 0), Relay) as server:
        server.peer = peer
        server.model_port = launch['model_port']
        server.gate = agent_session.TextGate(launch['model'], text)
        server.secret = secrets.token_hex(32)
        server.answer = None
        worker = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def _read(proc, timeout):
    timer = threading.Timer(timeout, proc.kill)
    timer.daemon = True
    timer.start()
    try:
        line = proc.stdout.readline(8193)
        require(len(line) <= 8192 and line.endswith(b'\n'), 'missing session response')
        return decode(line)
    finally:
        timer.cancel()
        timer.join()


def _launch_command(device):
    launch = device['profile']['peer']['launch']
    argv = command(device, launch['route'])
    require(device['os'] == 'windows' and argv[0] == 'ssh', 'not a remote Windows receiver')
    # These two Windows paths were normalized by profiles.validate, never taken from the task.
    return [*argv[:-1], f'"{launch["python"]}" -ISB "{launch["receiver"]}"']


def preflight(device, *, deadline=None, model_present=None):
    """Check launch prerequisites. Never claim a running Gateway from a successful probe."""
    import time
    from hermes_compute.controller import model_task

    try:
        peer = device['profile']['peer']
        launch = peer['launch']
        remaining = 8 if deadline is None else deadline - time.monotonic()
        if remaining < 0.4:
            return 'unverified'
        agent_runs.verify_route(device, timeout=min(4, remaining / 2))
        cmd = _launch_command(device)
        budget = 4 if deadline is None else min(4, deadline - time.monotonic())
        if budget < 0.2:
            return 'unverified'
        result = subprocess.run([*cmd[:-1], cmd[-1] + ' --check'], timeout=budget,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        require(result.returncode == 0 and len(result.stdout) <= 1024, 'probe failed')
        receipt = decode(result.stdout)
        require(type(receipt.get('ready')) is bool and receipt['model'] == launch['model']
                and receipt['host'] == device['host'] and receipt['port'] == peer['port'], 'wrong receiver')
        if not receipt['ready']:
            return 'unavailable'
        if model_present is None:
            model_present = model_task.available(dict(model=launch['model'], port=launch['model_port']))
        return 'prepared' if model_present else 'no_model'
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return 'unverified'


@contextmanager
def open_session(device, text, attempt):
    require(ID.fullmatch(attempt), 'invalid session attempt')
    peer = device['profile']['peer']
    launch = peer['launch']
    addresses = agent_runs.verify_route(device)
    source, = [ip for ip in addresses if ipaddress.ip_address(ip) in ipaddress.ip_network('100.64.0.0/10')]
    api_key = secrets.token_hex(32)
    handle = SimpleNamespace(client=agent_runs.Client(device, session_key=api_key), closed=None)
    with _relay(source, peer['address'], launch, text) as relay:
        proc = subprocess.Popen(_launch_command(device), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        assert proc.stdin is not None and proc.stdout is not None
        try:
            send(proc.stdin, attempt=attempt, controller=source, port=relay.server_address[1],
                 address=peer['address'], api_port=peer['port'], model=launch['model'],
                 api_key=api_key, relay_key=relay.secret)
            ready = _read(proc, 150)
            require(ready.get('ready') is True and ready.get('host') == device['host']
                    and type(ready.get('pid')) is int and ready['pid'] > 0
                    and type(ready.get('born')) in (int, float) and ready['born'] > 0
                    and re.fullmatch(r'hc-session-[0-9a-f]{24}', ready.get('session', '')),
                    'unexpected receiver')
            try:
                yield handle
            finally:
                proc.stdin.write(b'close\n')
                proc.stdin.flush()
                proc.stdin.close()
                closed = _read(proc, 65)
                require(proc.wait(timeout=10) == 0 and closed.get('attempt') == attempt,
                        'unconfirmed session')
                require(relay.answer and closed.get('answers') == [relay.answer], 'model reply mismatch')
                handle.closed = {k: closed[k] for k in ('attempt', 'removed', 'free', 'left', 'exit', 'answers', 'rows')}
        finally:
            try:
                proc.stdin.close()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdout.close()
