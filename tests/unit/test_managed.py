"""Validate the single-use control protocol without starting Windows or an external model."""

import http.client
import http.server
import json
import secrets
import socket
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.agents import agent_session
from hermes_compute.agents import managed_session
from hermes_compute.agents import session_receiver


class Managed(unittest.TestCase):
    def test_preflight_is_not_derived_from_role(self):
        from unittest.mock import patch
        self.assertTrue(hasattr(managed_session, 'preflight'), 'receiver is not checked')
        device = dict(host='lab', profile=dict(peer=dict(port=4000, launch=dict(model='m', model_port=8888))))
        with patch('hermes_compute.agents.managed_session._launch_command', return_value=['ssh', 'cmd']), \
                patch('hermes_compute.agents.managed_session.agent_runs.verify_route', return_value=['100.70.1.1']), \
                patch('hermes_compute.agents.managed_session.subprocess.run') as probe:
            probe.return_value.returncode = 0
            probe.return_value.stdout = b'{"ready":true,"host":"wrong","model":"m","port":4000}'
            self.assertEqual(managed_session.preflight(device), 'unverified')
            probe.return_value.stdout = b'{"ready":true,"host":"lab","model":"m","port":4000}'
            with patch('hermes_compute.controller.model_task.available', return_value=False):
                self.assertEqual(managed_session.preflight(device), 'no_model')
            with patch('hermes_compute.controller.model_task.available', return_value=True):
                self.assertEqual(managed_session.preflight(device), 'prepared')
            import time
            probe.reset_mock()
            self.assertEqual(managed_session.preflight(device, deadline=time.monotonic() + 2, model_present=True), 'prepared')
            self.assertLessEqual(probe.call_args.kwargs['timeout'], 2)
            self.assertTrue(probe.call_args.args[0][-1].endswith(' --check'))
            self.assertNotIn('input', probe.call_args.kwargs)
            probe.reset_mock()
            self.assertEqual(managed_session.preflight(device, deadline=time.monotonic() - 1), 'unverified')
            probe.assert_not_called()

    def test_control_message_cannot_choose_paths_model_or_endpoint(self):
        policy = dict(controller="100.80.1.1", address="100.80.1.5", model="test", api_port=51021)
        msg = dict(policy, port=49191, attempt=secrets.token_hex(16), api_key=secrets.token_hex(32),
                   relay_key=secrets.token_hex(32))

        def read(row):
            return session_receiver.receive(policy, json.dumps(row).encode() + b"\n")

        self.assertEqual(read(msg), msg)
        for change in (dict(port=80), dict(port=True), dict(controller="127.0.0.1"),
                       dict(model="other"), dict(cache="C:/outside"), dict(command="no"),
                       dict(address="100.80.1.2"), dict(relay_key=msg["api_key"]), dict(attempt="")):
            with self.assertRaises(ValueError):
                read(dict(msg, **change))

    def test_relay_enforces_sender_key_input_and_single_use(self):
        received = []

        class Model(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((body, self.headers.get("Authorization")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(agent_session.completion("test", "reviewed", body["stream"]))

        class TestRelay(managed_session._Server):
            # Loopback only in this test, without the production Tailscale binding.
            server_bind = http.server.HTTPServer.server_bind

        address = ("127.0.0.1", 0)
        with http.server.HTTPServer(address, Model) as model, TestRelay(address, managed_session.Relay) as relay:
            relay.gate = agent_session.TextGate("test", "approved")
            relay.secret = secrets.token_hex(32)
            relay.model_port = model.server_port
            relay.peer = address[0]
            with socket.socket() as incoming:
                self.assertFalse(relay.verify_request(incoming, ("192.168.10.1", 2222)))
            threads = [threading.Thread(target=s.serve_forever, args=(0.02,), daemon=True) for s in (relay, model)]
            for thread in threads:
                thread.start()

            def send(key, value):
                conn = http.client.HTTPConnection(address[0], relay.server_port, timeout=3)
                try:
                    body = dict(model="test", stream=False, messages=[dict(role="system", content="discard"),
                                                                      dict(role="user", content=value)])
                    conn.request("POST", "/v1/chat/completions", json.dumps(body), {"Authorization": "Bearer " + key})
                    reply = conn.getresponse()
                    reply.read()
                    return reply.status
                finally:
                    conn.close()

            try:
                self.assertEqual(send("wrong", "approved"), 403)
                self.assertEqual(send(relay.secret, "changed"), 403)
                self.assertFalse(received)
                self.assertEqual(send(relay.secret, "approved"), 200)
                self.assertEqual(send(relay.secret, "approved"), 403)
                self.assertEqual(len(received), 1)
                body, forwarded = received[0]
                self.assertIsNone(forwarded)
                self.assertEqual(body["messages"], [dict(role="user", content="approved")])
                self.assertEqual(relay.answer, managed_session.digest(b"reviewed"))
            finally:
                relay.shutdown()
                model.shutdown()
                for thread in threads:
                    thread.join(timeout=3)
                    self.assertFalse(thread.is_alive())
