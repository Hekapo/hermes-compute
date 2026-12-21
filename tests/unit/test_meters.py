import json
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_compute.platform import meters


class Admission(unittest.TestCase):
    def setUp(self):
        clock = patch.object(meters.time, "time", return_value=100)
        clock.start()
        self.addCleanup(clock.stop)
        self.good = dict(
            cpu_pct=12, gpu_pct=0, ram_free=2**31, ram_total=2**32, disk_free=2**30, sampled_at=99
        )

    def test_valid_and_unknown_optional(self):
        self.assertEqual(meters.reasons(self.good), [])

    def test_invalid_required_fields(self):
        cases = [
            ("cpu_pct", True, "cpu_unknown"),
            ("cpu_pct", -1, "cpu_unknown"),
            ("gpu_pct", float("nan"), "gpu_unknown"),
            ("gpu_pct", 101, "gpu_unknown"),
            ("ram_total", None, "ram_unknown"),
            ("ram_total", 1, "ram_unknown"),
            ("ram_free", 2.0, "ram_unknown"),
            ("disk_free", -1, "disk_unknown"),
            ("disk_free", None, "disk_unknown"),
        ]
        for key, value, code in cases:
            with self.subTest(key=key, value=value):
                self.assertEqual(meters.reasons(self.good | {key: value}), [code])

    def test_timestamp(self):
        for stamp, code in [
            (None, "time_invalid"),
            ("99", "time_invalid"),
            (float("inf"), "time_invalid"),
            (True, "time_invalid"),
            (0, "time_invalid"),
            (100.001, "time_future"),
            (79.9, "time_stale"),
        ]:
            with self.subTest(stamp=stamp):
                self.assertEqual(meters.reasons(self.good | {"sampled_at": stamp}), [code])
        self.assertEqual(meters.reasons(self.good | {"sampled_at": 80}), [])

    def test_limits_and_order(self):
        snapshot = self.good | dict(
            cpu_pct=80, gpu_pct=80, ram_free=2**30, disk_free=2**29, cpu_c=90, gpu_c=92, ac_power=False
        )
        self.assertEqual(
            meters.reasons(snapshot),
            ["cpu_high", "gpu_high", "ram_low", "disk_low", "cpu_hot", "gpu_hot", "on_battery"],
        )
        self.assertEqual(meters.reasons(self.good | {"cpu_pct": 12}, max_cpu=12), ["cpu_high"])

    def test_power_policy(self):
        for value in (None, 1, "true"):
            self.assertEqual(
                meters.reasons(self.good | {"ac_power": value}, require_ac=True), ["ac_unknown"]
            )
        self.assertEqual(meters.reasons(self.good | {"ac_power": True}, require_ac=True), [])


KEYS = set(
    "cpu_pct gpu_pct cpu_c gpu_c ram_free ram_total vram_free vram_total "
    "disk_free ac_power idle_seconds link_mbps sampled_at".split()
)
ROOT = Path(__file__).resolve().parent
CARD = "/sys/class/drm/card0"
GPU = CARD + "/device"
POWER = "/sys/class/power_supply/"


class LinuxSample(unittest.TestCase):
    def setUp(self):
        self.stats = iter(["cpu 10 0 0 70 10 0 0 0 900 0", "cpu 35 0 0 140 15 0 0 0 1800 0"])
        self.files = {
            "/proc/meminfo": "MemTotal: 8192 kB\nMemFree: 1 kB\nMemAvailable: 6000 kB",
            GPU + "/gpu_busy_percent": "38",
            GPU + "/mem_info_vram_total": "1048576",
            GPU + "/mem_info_vram_used": "65536",
            GPU + "/hwmon/hwmon1/temp1_input": "68000",
            "/sys/class/hwmon/hwmon0/name": "k10temp",
            "/sys/class/hwmon/hwmon0/temp1_input": "63000",
            POWER + "AC/type": "Mains",
            POWER + "AC/online": "1",
        }
        self.globs = {
            ("/sys/class/drm", "card[0-9]*"): [CARD, CARD + "-DP-1"],
            (GPU, "hwmon/hwmon*/temp*_input"): [GPU + "/hwmon/hwmon1/temp1_input"],
            ("/sys/class/hwmon", "hwmon*"): ["/sys/class/hwmon/hwmon0"],
            ("/sys/class/hwmon/hwmon0", "temp*_input"): ["/sys/class/hwmon/hwmon0/temp1_input"],
            (POWER.rstrip("/"), "*"): [POWER + "AC"],
        }
        self.disk = 777

    def collect(self):
        def text(path):
            name = path.as_posix()
            return next(self.stats, None) if name == "/proc/stat" else self.files.get(name)

        def disk(root):
            self.assertEqual(root, ROOT)
            if self.disk is None:
                raise OSError
            return type("Usage", (), {"free": self.disk})()

        with (
            patch.object(meters.sys, "platform", "linux"),
            patch.object(meters, "_text", text),
            patch.object(
                meters.Path, "glob", lambda p, g: map(Path, self.globs.get((p.as_posix(), g), []))
            ),
            patch.object(meters.time, "sleep"),
            patch.object(meters.time, "time", return_value=123.25),
            patch.object(meters.shutil, "disk_usage", disk),
        ):
            result = meters.sample(ROOT)
        self.assertEqual(set(result), KEYS)
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)
        return result

    def test_apu_metrics_and_exact_schema(self):
        self.assertEqual(
            self.collect(),
            dict(
                cpu_pct=25,
                gpu_pct=38,
                cpu_c=63,
                gpu_c=68,
                ram_free=6144000,
                ram_total=8388608,
                vram_free=983040,
                vram_total=1048576,
                disk_free=777,
                ac_power=True,
                idle_seconds=None,
                link_mbps=None,
                sampled_at=123.25,
            ),
        )

    def test_counter_reset_partial_gpu_unavailable_ram_and_disk(self):
        self.stats = iter(["cpu 10 10 10 90 10 10 10 10", "cpu 50 0 10 150 10 10 10 10"])
        self.files["/proc/meminfo"] = "MemTotal: 4000 kB\nMemFree: 1000 kB"
        self.globs[("/sys/class/drm", "card[0-9]*")].append("/sys/class/drm/card1")
        self.disk = None
        result = self.collect()
        for key in (
            "cpu_pct",
            "gpu_pct",
            "ram_free",
            "ram_total",
            "disk_free",
            "vram_free",
            "vram_total",
        ):
            self.assertIsNone(result[key], key)
        self.assertEqual(result["gpu_c"], 68)

    def test_battery_without_online_system_supply(self):
        self.globs[(POWER.rstrip("/"), "*")] += [POWER + "BAT0", POWER + "USB"]
        self.files.update(
            {
                POWER + "AC/online": "0",
                POWER + "BAT0/type": "Battery",
                POWER + "BAT0/status": "Discharging",
                POWER + "USB/type": "USB",
                POWER + "USB/online": "1",
                POWER + "USB/scope": "Device",
            }
        )
        self.assertIs(self.collect()["ac_power"], False)

    def test_battery_discharge_is_not_hidden_by_online_charger(self):
        self.globs[(POWER.rstrip("/"), "*")].append(POWER + "BAT0")
        self.files.update({POWER + "BAT0/type": "Battery", POWER + "BAT0/status": "Discharging"})
        self.assertIs(self.collect()["ac_power"], False)


class WindowsSample(unittest.TestCase):
    def test_fixed_script_does_not_import_modules(self):
        self.assertIn("[wmisearcher]", meters._PS.lower())
        self.assertNotIn("import-module", meters._PS.lower())
        self.assertNotIn("add-type", meters._PS.lower())

    def collect(self, stdout="", error=None, power=255):
        import base64
        import subprocess
        from types import SimpleNamespace

        def run(args, **kw):
            self.assertEqual(Path(args[0]), system / "WindowsPowerShell/v1.0/powershell.exe")
            self.assertEqual(args[1:5], ["-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand"])
            script = base64.b64decode(args[5], validate=True).decode("utf-16le")
            self.assertEqual(script, meters._PS)
            self.assertNotIn(str(ROOT), script)
            self.assertTrue(0 < kw["timeout"] <= 8)
            self.assertEqual(kw["cwd"], system)
            self.assertNotIn("env", kw)
            self.assertFalse(kw.get("shell", False))
            if error is not None:
                raise error
            return subprocess.CompletedProcess(args, 0, stdout)

        def power_status(buffer):
            buffer[0] = power
            return 1

        system = Path("/Windows/System32").absolute()
        kernel = SimpleNamespace(GetSystemPowerStatus=power_status)
        with (
            patch.object(meters.sys, "platform", "win32"),
            patch.object(meters, "_system_dir", return_value=system),
            patch.object(meters, "_kernel32", return_value=kernel),
            patch.object(meters.subprocess, "run", run),
            patch.object(meters.shutil, "disk_usage", return_value=SimpleNamespace(free=777)),
        ):
            result = meters.sample(ROOT)
        self.assertEqual(set(result), KEYS)
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)
        return result

    def test_numeric_only_payload_and_power(self):
        result = self.collect('{"cpu_pct":33,"gpu_pct":82,"ram_free":1000,"ram_total":2000}', power=0)
        self.assertEqual((result["cpu_pct"], result["gpu_pct"]), (33, 82))
        self.assertEqual((result["ram_free"], result["ram_total"]), (1024000, 2048000))
        self.assertIs(result["ac_power"], False)
        for key in ("cpu_c", "gpu_c", "vram_free", "vram_total", "idle_seconds", "link_mbps"):
            self.assertIsNone(result[key])

    def test_timeout_preserves_disk_and_ac(self):
        import subprocess

        result = self.collect(error=subprocess.TimeoutExpired([], 6), power=1)
        self.assertEqual(result["disk_free"], 777)
        self.assertIs(result["ac_power"], True)
        for key in ("cpu_pct", "gpu_pct", "ram_free", "ram_total", "idle_seconds"):
            self.assertIsNone(result[key])

    def test_invalid_payloads_are_not_invented(self):
        for raw in (
            "bad json",
            "[]",
            '{"cpu_pct":NaN,"gpu_pct":110,"ram_free":2,"ram_total":1}',
            '{"cpu_pct":true,"gpu_pct":"42","ram_free":true,"ram_total":1}',
        ):
            with self.subTest(raw=raw):
                result = self.collect(raw)
                for key in ("cpu_pct", "gpu_pct", "ram_free", "ram_total", "ac_power"):
                    self.assertIsNone(result[key], key)
