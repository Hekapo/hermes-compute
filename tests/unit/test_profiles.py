import importlib.util
import json
import socket
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


class PolicyCase(unittest.TestCase):
    def api(self, module, name):
        if importlib.util.find_spec(module) is None:
            self.fail(f"Public entry point {module}.{name} has not been implemented")
        action = getattr(importlib.import_module(module), name, None)
        self.assertTrue(callable(action), f"Public entry point {module}.{name} is missing")
        return action


class ProfileSchema(PolicyCase):
    def test_empty_profile_preserves_legacy_compute(self):
        validate = self.api("hermes_compute.common.profiles", "validate")
        profile = {}
        expected = dict(mode="compute", protect_game=False, protect_model=False)
        self.assertEqual(validate(profile), expected)
        self.assertEqual(profile, {})
        self.assertEqual(validate(expected), expected)
        self.assertIsNot(validate(expected), expected)

    def test_optional_numbers_are_preserved_at_both_admitted_bounds(self):
        validate = self.api("hermes_compute.common.profiles", "validate")
        for cpu, gpu, ram in ((1, 100, 0), (100, 1, 1048576)):
            with self.subTest(cpu=cpu, gpu=gpu, ram=ram):
                profile = dict(
                    mode="hybrid", cpu_max=cpu, gpu_max=gpu, ram_min_mib=ram,
                    protect_game=True, protect_model=True,
                )
                self.assertEqual(validate(profile), profile)

    def test_rejects_non_dict_and_unknown_fields_including_endpoint(self):
        validate = self.api("hermes_compute.common.profiles", "validate")
        for profile in (None, [], "compute", {"endpoint": "local"}, {1: "compute"}):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                validate(profile)

    def test_rejects_wrong_types_and_out_of_range_values(self):
        validate = self.api("hermes_compute.common.profiles", "validate")
        invalid = {
            "mode": ("COMPUTE", "", " compute", "auto", None, True, []),
            "cpu_max": (0, 101, 1.0, True, "1", None),
            "gpu_max": (0, 101, 100.0, False, "100", None),
            "ram_min_mib": (-1, 1048577, 0.0, False, "0", None),
            "protect_game": (0, 1, "false", None),
            "protect_model": (0, 1, "true", None),
        }
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    validate({field: value})


class ModePolicy(PolicyCase):
    def test_exact_capability_matrix(self):
        capabilities = self.api("hermes_compute.common.profiles", "capabilities")
        for mode, compute, inference in (
            ("compute", True, False),
            ("monitor", False, False),
            ("inference", False, True),
            ("hybrid", True, True),
        ):
            with self.subTest(mode=mode):
                self.assertEqual(
                    capabilities({"mode": mode}),
                    dict(compute=compute, inference=inference, monitor=True),
                )
        self.assertEqual(capabilities({}), capabilities({"mode": "compute"}))
        with self.assertRaises(ValueError):
            capabilities({"mode": None})

    def test_compute_mode_denial_is_independent_of_telemetry(self):
        reasons = self.api("hermes_compute.common.profiles", "reasons")
        for mode in ("monitor", "inference"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    reasons(dict(mode=mode, protect_game=True), {}), ["profile_compute_disabled"]
                )
        self.assertEqual(reasons({}, {}), [])
        self.assertEqual(reasons({"mode": "hybrid"}, {}), [])
        with self.assertRaises(ValueError):
            reasons({"mode": "unknown"}, {})
        self.assertEqual(reasons({}, None), ["profile_stats_invalid"])


class LoadPolicy(PolicyCase):
    def test_stricter_limits_deny_at_boundaries_without_rounding(self):
        reasons = self.api("hermes_compute.common.profiles", "reasons")
        profile = dict(mode="hybrid", cpu_max=35, gpu_max=60, ram_min_mib=2048)
        stats = dict(cpu_pct=34.9, gpu_pct=59.9, ram_free=(2048 << 20) + 1, ram_total=4096 << 20)
        self.assertEqual(reasons(profile, stats), [])
        self.assertEqual(
            reasons(profile, stats | dict(cpu_pct=35, gpu_pct=60, ram_free=2048 << 20)),
            ["profile_cpu_high", "profile_gpu_high", "profile_ram_low"],
        )
        self.assertEqual(reasons(profile, stats | {"ram_free": (2048 << 20) - 1}), ["profile_ram_low"])

    def test_unknown_metrics_deny_only_when_configured(self):
        reasons = self.api("hermes_compute.common.profiles", "reasons")
        for profile, stats, code in (
            ({"cpu_max": 10}, {"cpu_pct": True}, "profile_cpu_unknown"),
            ({"cpu_max": 10}, {"cpu_pct": 101}, "profile_cpu_unknown"),
            ({"gpu_max": 10}, {"gpu_pct": float("nan")}, "profile_gpu_unknown"),
            ({"gpu_max": 10}, {}, "profile_gpu_unknown"),
            ({"ram_min_mib": 0}, {"ram_free": True, "ram_total": 2}, "profile_ram_unknown"),
            ({"ram_min_mib": 0}, {"ram_free": 3, "ram_total": 2}, "profile_ram_unknown"),
            ({"ram_min_mib": 0}, {"ram_free": 1}, "profile_ram_unknown"),
        ):
            with self.subTest(profile=profile, stats=stats):
                self.assertEqual(reasons(profile, stats), [code])
                self.assertEqual(reasons({}, stats), [])

    def test_policy_composes_with_all_legacy_denials_and_never_relaxes_them(self):
        from hermes_compute.platform import meters

        reasons = self.api("hermes_compute.common.profiles", "reasons")
        stats = dict(
            cpu_pct=80, gpu_pct=80, ram_free=1 << 30, ram_total=4 << 30, disk_free=1 << 29,
            cpu_c=90, sampled_at=1,
        )
        policy = dict(cpu_max=100, gpu_max=100, ram_min_mib=0)
        with patch.object(meters.time, "time", return_value=100):
            legacy = meters.reasons(stats, require_ac=True)
        self.assertEqual(
            legacy,
            ["time_stale", "cpu_high", "gpu_high", "ram_low", "disk_low", "cpu_hot", "ac_unknown"],
        )
        self.assertEqual(reasons(policy, stats), [])
        self.assertEqual(legacy + reasons(policy, stats), legacy)
        self.assertEqual(
            legacy + reasons(policy | {"cpu_max": 70}, stats), [*legacy, "profile_cpu_high"]
        )

    def test_activity_protection_fails_closed_independently(self):
        reasons = self.api("hermes_compute.common.profiles", "reasons")
        for kind in ("game", "model"):
            field = f"{kind}_active"
            profile = {f"protect_{kind}": True}
            for value in (None, 0, 1, "false", "true", [], {}):
                with self.subTest(kind=kind, value=value):
                    self.assertEqual(reasons(profile, {field: value}), [f"profile_{kind}_unknown"])
            self.assertEqual(reasons(profile, {}), [f"profile_{kind}_unknown"])
            self.assertEqual(reasons(profile, {field: True}), [f"profile_{kind}_active"])
            self.assertEqual(reasons(profile, {field: False}), [])
            self.assertEqual(reasons({}, {field: True}), [])

    def test_resource_then_activity_code_order(self):
        reasons = self.api("hermes_compute.common.profiles", "reasons")
        policy = dict(cpu_max=12, gpu_max=1, ram_min_mib=4096, protect_game=True, protect_model=True)
        stats = dict(cpu_pct=13, gpu_pct=0, ram_free=2 << 30, ram_total=8 << 30, model_active=True)
        self.assertEqual(
            reasons(policy, stats),
            ["profile_cpu_high", "profile_ram_low", "profile_game_unknown", "profile_model_active"],
        )


def fake_reply(model="test-model", text="OK", finish="stop"):
    body = json.dumps({"model": model, "choices": [
        {"message": {"role": "assistant", "content": text}, "finish_reason": finish}
    ]}).encode()
    return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body


def serve_fixture(listener, response):
    with listener.accept()[0] as peer:
        peer.settimeout(2)
        with peer.makefile("rb") as wire:
            request_line = wire.readline(1024).strip()
            headers = {}
            for line in iter(lambda: wire.readline(1024), b"\r\n"):
                if not line:
                    raise EOFError("incomplete fixture request")
                key, value = line.split(b":", 1)
                headers[key.lower()] = value.strip()
            size = int(headers[b"content-length"])
            if not 0 < size < 4096:
                raise ValueError("unexpected fixture request size")
            payload = json.loads(wire.read(size))
        peer.sendall(response)
    return request_line, headers, payload


@unittest.skipUnless(sys.platform == "linux", "Linux local IPC only")
class OwnerProbe(PolicyCase):
    def setUp(self):
        self.probe = self.api("hermes_compute.agents.model_probe", "run_probe")
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.config = self.directory / "model-probe.json"
        self.configure()
        self.good = dict(cpu_pct=4, gpu_pct=5, ram_free=2 << 30, ram_total=4 << 30, disk_free=1 << 30)

    def configure(self, profile=None, **extra):
        if profile is None:
            profile = {"mode": "inference"}
        self.config.write_text(json.dumps(dict(profile=profile, model="test-model") | extra))
        self.config.chmod(0o600)

    def run_with_responder(self, response):
        # Local IPC only: this fixture has no IP socket, subprocess or inference backend.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.settimeout(2)
            listener.bind(str(self.directory / "model.sock"))
            listener.listen(1)
            sample = self.good | {"sampled_at": time.time()}
            try:
                with ThreadPoolExecutor(1) as pool, patch("hermes_compute.platform.meters.sample", return_value=sample):
                    served = pool.submit(serve_fixture, listener, response)
                    result = self.probe(self.directory, confirmed=True)
                    return result, served.result(timeout=2)
            finally:
                (self.directory / "model.sock").unlink()

    def test_explicit_confirmation_is_required_before_any_config_access(self):
        self.config.unlink()
        for value in (False, None, 1, "yes"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "confirmation_required"):
                self.probe(self.directory, confirmed=value)

    def test_cli_will_not_run_without_a_terminal_and_matching_confirmation(self):
        main = self.api("hermes_compute.agents.model_probe", "main")
        for is_tty, text in ((False, "RUN MODEL TEST"), (True, "no")):
            with (
                self.subTest(is_tty=is_tty),
                patch("sys.stdin.isatty", return_value=is_tty),
                patch("sys.stdout.isatty", return_value=is_tty),
                patch("builtins.input", return_value=text),
                patch("hermes_compute.agents.model_probe.run_probe") as probe,
                self.assertRaisesRegex(SystemExit, "confirmation_required"),
            ):
                main(["--config-dir", str(self.directory), "--run-test"])
            probe.assert_not_called()

    def test_config_uses_only_trusted_mode_and_model_no_endpoint(self):
        for profile in ({}, {"mode": "monitor"}):
            self.configure(profile)
            with self.assertRaisesRegex(ValueError, "inference_disabled"):
                self.probe(self.directory, confirmed=True)
        self.configure(endpoint="invalid")
        with self.assertRaisesRegex(ValueError, "config_invalid"):
            self.probe(self.directory, confirmed=True)

    def test_probe_preserves_resource_denials_before_connecting(self):
        self.configure({"mode": "hybrid", "gpu_max": 6, "protect_model": True})
        unhealthy = self.good | dict(gpu_pct=6, ac_power=False, sampled_at=time.time())
        with patch("hermes_compute.platform.meters.sample", return_value=unhealthy), self.assertRaisesRegex(
            ValueError, "on_battery,profile_gpu_high,profile_model_unknown"
        ):
            self.probe(self.directory, confirmed=True)

    def test_requires_private_non_symlink_config(self):
        self.directory.chmod(0o755)
        try:
            with self.assertRaisesRegex(ValueError, "config_untrusted"):
                self.probe(self.directory, confirmed=True)
        finally:
            self.directory.chmod(0o700)
        self.config.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "config_untrusted"):
            self.probe(self.directory, confirmed=True)
        target = self.directory / "other.json"
        self.config.rename(target)
        target.chmod(0o600)
        self.config.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "config_untrusted"):
            self.probe(self.directory, confirmed=True)

    def test_returns_observed_answer_to_one_bounded_request_over_local_ipc(self):
        result, (line, headers, payload) = self.run_with_responder(fake_reply())
        self.assertEqual(result, "OK")
        self.assertEqual(line, b"POST /v1/chat/completions HTTP/1.1")
        self.assertEqual(headers[b"connection"], b"close")
        self.assertEqual(payload, {
            "model": "test-model", "max_tokens": 16, "stream": False,
            "messages": [{"role": "user", "content": "Reply with exactly OK."}],
        })

    def test_rejects_wrong_model_incomplete_and_unexpected_answer(self):
        for response in (
            fake_reply(model="not-allowed"), fake_reply(finish="length"), fake_reply(text="NO")
        ):
            with self.subTest(response=response), self.assertRaisesRegex(ValueError, "response_invalid"):
                self.run_with_responder(response)

    def test_rejects_oversize_or_truncated_response(self):
        for response, code in ((b"x" * (16 * 1024 + 1), "response_too_large"),
                               (fake_reply()[:-1], "response_invalid")):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, code):
                self.run_with_responder(response)

    def test_bounds_parsing_even_when_response_declares_huge_length(self):
        response = fake_reply().split(b"\r\n\r\n", 1)[1]
        for field in (b"Content-Length: 9999999999999999999999999\r\n\r\n",
                      b"Transfer-Encoding: chunked\r\n\r\nFFFFFFFFFFFFFFFFFFFFFFFF\r\n"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "response_invalid"):
                self.run_with_responder(b"HTTP/1.1 200 OK\r\n" + field + response)

    def test_rejects_wrong_peer_before_sending_request_bytes(self):
        sample = self.good | {"sampled_at": time.time()}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.settimeout(2)
            listener.bind(str(self.directory / "model.sock"))
            listener.listen(1)
            with (
                patch("hermes_compute.platform.meters.sample", return_value=sample),
                patch("hermes_compute.agents.model_probe._peer_uid", return_value=-1),
                self.assertRaisesRegex(ValueError, "peer_untrusted"),
            ):
                self.probe(self.directory, confirmed=True)
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                self.assertEqual(peer.recv(1024), b"")


if __name__ == "__main__":
    unittest.main()
