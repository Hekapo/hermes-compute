import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "src"))
from hermes_compute.controller import compute  # noqa: E402
from hermes_compute.controller import dispatch as d  # noqa: E402
from hermes_compute.network.routes import devices  # noqa: E402


class Fleet(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / "devices.json"
        self.file.write_text('{"devices":[]}')
        self.file.chmod(0o600)
        (self.root / "recipes.json").write_text("{}")
        self.board = Mock()
        self.board.recent.return_value = []
        self.registration = self.root / "import.json"
        self.raw = dict(
            id="builder",
            host="TEST-LAPTOP",
            os="windows",
            owner="a" * 32,
            python="C:/Python314/python.exe",
            root="C:/Compute",
            user="not-public",
            routes=[dict(name="local", local=True)],
        )
        self.registration.write_text(json.dumps(dict(device=self.raw)))
        self.registration.chmod(0o600)

    def load(self):
        return devices(json.loads(self.file.read_bytes()))

    def test_check_pins_available_route_and_resume_uses_the_same_policy(self):
        from hermes_compute.controller import fleet

        dev = dict(self.raw, id="mobile", routes=[dict(name="cable", alias="wired"),
                   dict(name="wifi", alias="wireless")],
                   profile=dict(route_links={"cable": "eno1", "wifi": "wlan0"}))
        fleet.set_state(dev, "pending")
        self.file.write_text(json.dumps(dict(devices=[dev])))
        rev = fleet.revision(self.load()["mobile"])
        online = {"eno1": False, "wlan0": True}

        def probe(args, device):
            chosen = args.route or device["routes"][0]["name"]
            state = "consumed" if "consume" in getattr(args, "pairing", {}) else "approved"
            return dict(kind="probe", connection=dict(host=dev["host"], route=chosen,
                        operations=["java"]), operations=["java"], attempts=[],
                        pairing=dict(state=state, ticket="a" * 32))

        with patch.object(compute, "link_up", side_effect=online.get), \
                patch.object(compute, "request", side_effect=probe) as send:
            proof = fleet.action(self.root, "check", "mobile", rev)
            self.assertEqual(proof["route"], "wifi")
            online["eno1"] = True
            with self.assertRaises(ValueError):
                fleet.action(self.root, "activate", "mobile", proof["revision"])
            self.assertEqual(fleet.revision(self.load()["mobile"]), rev)
            online["eno1"] = False
            active = fleet.action(self.root, "activate", "mobile", proof["revision"])
            paused = fleet.action(self.root, "pause", "mobile", active["revision"])
            online["wlan0"] = False
            send.reset_mock()
            with self.assertRaises(ValueError):
                fleet.action(self.root, "resume", "mobile", paused["revision"])
            send.assert_not_called()
            online["wlan0"] = True
            fleet.action(self.root, "resume", "mobile", paused["revision"])
            self.assertEqual(send.call_args.args[0].route, "wifi")

    def trusted(self, template=None):
        template = dict(self.raw, id="mobile", routes=[dict(name="lan", alias="wired")]) if template is None else template
        target = self.root / "trusted-workers.json"
        target.write_text(json.dumps({"workers": [{k: v for k, v in template.items() if k != "owner"}]}))
        target.chmod(0o600)
        return target

    def test_trusted_connection_learns_identity_only_after_click_and_grants_no_project(self):
        import socket
        import subprocess
        from hermes_compute.controller import fleet

        folder = self.root / "worker"
        folder.mkdir(mode=0o700)
        bundle = folder / "worker.pyz"
        compute.bundle(bundle)
        reg = subprocess.run([sys.executable, "-ISB", bundle, "init"], check=True,
                             capture_output=True, timeout=10)
        worker = json.loads(reg.stdout)["device"]
        self.assertEqual(socket.gethostname(), worker["host"])
        entry = dict(worker, id="mobile", routes=[dict(name="cable", alias="testwire"),
                     dict(name="wifi", alias="testradio")], links={"cable": "eth0", "wifi": "wifi0"})
        self.trusted(entry)
        before = self.file.read_bytes()
        online = {"eth0": False, "wifi0": True}
        with patch.object(socket, "gethostname", return_value="controller"), \
                patch.object(compute, "link_up", side_effect=online.get), \
                patch.object(compute, "command", return_value=[sys.executable, "-ISB", str(bundle)]) as dial:
            offers = fleet.panel_options(self.root)["enrollments"]
            self.assertEqual([x["id"] for x in offers], ["mobile"])
            offer = offers[0]
            self.assertEqual(offer["route"], "wifi")
            self.assertEqual(offer["source"], "trusted")
            self.assertNotIn(worker["owner"], json.dumps(offers))
            self.assertNotIn("testradio", json.dumps(offers))
            online["eth0"] = True
            with self.assertRaises(ValueError):
                fleet.import_staged(self.root, "mobile", offer["revision"])
            online["eth0"] = False
            dial.assert_not_called()
            self.assertEqual(self.file.read_bytes(), before)
            pending = fleet.import_staged(self.root, "mobile", offer["revision"])
            self.assertEqual(dial.call_count, 1)
            self.assertEqual(dial.call_args.args[1], "wifi")
            self.assertEqual(pending["state"], "pending")
            self.assertEqual(self.load()["mobile"]["owner"], worker["owner"])
            self.assertEqual(fleet.panel_options(self.root)["enrollments"], [])
            proof = fleet.action(self.root, "check", "mobile", pending["revision"])
            self.assertEqual(proof["operations"], [])
            fleet.action(self.root, "activate", "mobile", proof["revision"])
            self.assertEqual(compute.profile_mode(self.load()["mobile"]), "monitor")
            self.assertIsNone(compute.select_worker(self.load(), "pycheck", "a" * 64)["selected"])
            self.assertEqual(dial.call_count, 3)
            self.assertFalse(list((folder / "data/jobs").iterdir()))

    def ssh_setup(self, registration, *extra, alias="trusted-wire", key="mobile"):
        from hermes_compute.controller import fleet
        import os
        from contextlib import redirect_stderr
        from io import StringIO

        umask = os.umask(0o077)
        args = ["fleet.py", "--root", str(self.root), "ssh-setup", key,
                "--registration", str(registration), "--alias=" + alias, *extra]
        try:
            with patch.object(sys, "argv", args), redirect_stderr(StringIO()):
                return fleet.main()
        finally:
            os.umask(umask)

    def windows_registration(self):
        record = dict(self.raw, python=r"D:\Рабочий ПК\Python\python.exe",
                      root=r"D:\Рабочий ПК\Hermes Compute Worker\worker")
        selected = self.root / ("registration-" + "7" * 32 + ".json")
        selected.write_text(json.dumps({"device": record}))
        selected.chmod(0o600)
        return selected

    def test_owner_wizard_binds_confirmation_to_selected_registration(self):
        from hermes_compute.controller import fleet
        selected = self.windows_registration()
        self.assertTrue(hasattr(fleet, "ssh_wizard"), "owner GUI missing")
        catalog = self.root / "trusted-workers.json"
        with patch.object(fleet.subprocess, "run", side_effect=AssertionError("no network")):
            ask = Mock(side_effect=[str(selected), "office", None])
            self.assertIsNone(fleet.ssh_wizard(self.root, ask))
            self.assertFalse(catalog.exists())
            self.assertIn(self.raw["host"], str(ask.call_args))
            self.assertNotIn(self.raw["owner"], str(ask.call_args_list))
            def replace(*args):
                selected.write_text(selected.read_text().replace("TEST-LAPTOP", "OTHER-HOST"))
                return ""
            answers = iter([str(selected), "office"])
            with self.assertRaises(ValueError):
                fleet.ssh_wizard(self.root, lambda *args: next(answers) if args[0] != "--question" else replace())
            self.assertFalse(catalog.exists())
            result = fleet.ssh_wizard(self.root, Mock(side_effect=[str(selected), "office", ""]))
            self.assertEqual((result["id"], result["host"], result["mode"]), ("office", "OTHER-HOST", "monitor"))
            self.assertNotIn(self.raw["owner"], catalog.read_text())
            self.assertFalse(self.load())

    def test_ssh_setup_uses_real_linux_installer_output_without_remote_calls(self):
        from hermes_compute.controller import fleet
        import socket
        import subprocess
        from hermes_compute.common.wire import digest

        private = self.root / "installation"
        private.mkdir(mode=0o700)
        registration = private / "hermes-registration.json"
        worker = private / "native worker"
        archive = private / "release.pyz"
        compute.bundle(archive)
        install = subprocess.run(
            [sys.executable, "-IB", BASE / "src/hermes_compute/worker/install_worker.py", "install", "--root", worker,
             "--archive", archive, "--sha256", digest(archive.read_bytes()), "--registration-out",
             registration, "--operations", "pycheck", "--reserve-mib", "1"],
            capture_output=True, timeout=10,
        )
        self.assertEqual(install.returncode, 0, "local installer fixture did not complete")
        record = registration.read_bytes()
        worker_data = json.loads(record)["device"]
        self.assertEqual(worker_data["root"], str(worker))
        self.assertEqual(worker_data["host"], socket.gethostname())
        self.assertEqual(registration.stat().st_mode & 0o777, 0o600)
        before = self.file.read_bytes()
        catalog = self.root / "trusted-workers.json"
        with patch.object(socket, "gethostname", return_value="separate-controller"), \
                patch.object(fleet.subprocess, "run", side_effect=AssertionError("no discovery or SSH")), \
                patch.object(compute, "identify", side_effect=AssertionError("no connection")), \
                patch.object(compute, "request", side_effect=AssertionError("no probe")):
            try:
                result = self.ssh_setup(registration, "--confirm", "--route", "wifi")
            except SystemExit as exc:
                self.fail(f"owner CLI could not prepare installer output (exit {exc.code})")
            [offer] = fleet.panel_options(self.root)["enrollments"]
        self.assertEqual((result["id"], result["state"], result["mode"]), ("mobile", "prepared", "monitor"))
        self.assertEqual((offer["id"], offer["route"], offer["source"]), ("mobile", "wifi", "trusted"))
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(registration.read_bytes(), record)
        self.assertEqual(catalog.stat().st_mode & 0o777, 0o600)
        [template] = json.loads(catalog.read_bytes())["workers"]
        self.assertEqual(template, dict({k: worker_data[k] for k in ("os", "host", "user", "python", "root")},
                                        id="mobile", routes=[dict(name="wifi", alias="trusted-wire")]))
        for forbidden in (worker_data["owner"], worker_data["python"], str(worker), "trusted-wire"):
            if forbidden in json.dumps([result, offer]):
                self.fail("SSH setup exposed private registration metadata")
        # Exercise the unchanged Worker protocol with the installed archive via local pipes only.
        with patch.object(socket, "gethostname", return_value="separate-controller"), \
                patch.object(compute, "command", return_value=[sys.executable, "-ISB", str(worker / "worker.pyz")]):
            pending = fleet.import_staged(self.root, "mobile", offer["revision"])
            checked = fleet.action(self.root, "check", "mobile", pending["revision"])
            self.assertEqual(checked["operations"], [])
            active = fleet.action(self.root, "activate", "mobile", checked["revision"])
            self.assertEqual((active["state"], active["mode"]), ("active", "monitor"))
            self.assertEqual(self.load()["mobile"]["routes"], template["routes"])
            self.assertFalse(list((worker / "data/jobs").iterdir()))

    def test_ssh_setup_rejects_unconfirmed_unsafe_sources_and_aliases(self):
        from hermes_compute.controller import fleet
        import os

        registration = self.windows_registration()
        catalog = self.root / "trusted-workers.json"
        outside = self.root / "outside"
        outside.mkdir(mode=0o755)
        outside.chmod(0o755)
        public = outside / registration.name
        public.write_bytes(registration.read_bytes())
        public.chmod(0o600)
        private_ssh = self.root / ".ssh"  # Test data only. Do not read the file.
        private_ssh.mkdir(mode=0o700)
        keyfile = private_ssh / "config"
        keyfile.touch(mode=0o600)
        original = self.file.read_bytes()
        with patch.object(fleet, "_read", wraps=fleet._read) as read, \
                patch.object(fleet.subprocess, "run", side_effect=AssertionError("no discovery or SSH")):
            with self.assertRaises(SystemExit) as exc:
                self.ssh_setup(registration)
            self.assertEqual(exc.exception.code, 2)
            read.assert_not_called()
            for alias in ("10.203.45.8", "127.1", "LOCALHOST.", "ops@host", "-oProxyCommand"):
                with self.subTest(alias=alias), self.assertRaises(ValueError):
                    self.ssh_setup(registration, "--confirm", alias=alias)
            with self.assertRaises(ValueError):
                self.ssh_setup(keyfile, "--confirm")
            self.assertNotIn(keyfile, [call.args[0] for call in read.call_args_list])
            symlink = self.root / "symlink.json"
            symlink.symlink_to(registration)
            hardlink = self.root / "hardlink.json"
            os.link(registration, hardlink)
            for source in (public, symlink, hardlink, registration):
                with self.subTest(source=source.name), self.assertRaises((ValueError, OSError)):
                    self.ssh_setup(source, "--confirm")
            hardlink.unlink()
            registration.chmod(0o644)
            with self.assertRaises(ValueError):
                self.ssh_setup(registration, "--confirm")
        self.assertFalse(catalog.exists())
        self.assertEqual(self.file.read_bytes(), original)

    def test_ssh_setup_rejects_windows_layout_without_pairing_support(self):
        with self.assertRaises(ValueError):
            self.ssh_setup(self.registration, "--confirm")
        self.assertFalse((self.root / "trusted-workers.json").exists())

    def test_ssh_setup_refuses_to_edit_a_malformed_catalog(self):
        registration = self.windows_registration()
        catalog = self.trusted(dict(self.raw, id="existing", host=123, routes=[dict(name="lan", alias="existing")]))
        before = catalog.read_bytes()
        with self.assertRaises(ValueError):
            self.ssh_setup(registration, "--confirm")
        self.assertEqual(catalog.read_bytes(), before)

    def test_ssh_setup_reserves_against_registry_staging_and_offline_catalog(self):
        from hermes_compute.controller import fleet

        registration = self.windows_registration()
        other = dict(self.raw, id="existing", host="OTHER", root="C:/Worker", owner="b" * 32,
                     routes=[dict(name="lan", alias="already-used")])
        original = self.file.read_bytes()
        staged = self.root / "another.json"
        staged.write_text(json.dumps({"device": dict(other, id="builder", routes=[dict(name="local", local=True)])}))
        staged.chmod(0o600)
        with patch.object(fleet, "_tailnet_presence", side_effect=AssertionError("no discovery")), \
                patch.object(fleet, "_lan_presence", side_effect=AssertionError("no LAN")), \
                patch.object(compute, "identify", side_effect=AssertionError("no probe")):
            self.file.write_text(json.dumps({"devices": [other]}))
            with self.assertRaisesRegex(ValueError, "repeated SSH alias"):
                self.ssh_setup(registration, "--confirm", alias="ALREADY-USED")
            self.file.write_bytes(original)
            offer = fleet.stage(self.root, "reserved", staged, "staged-alias", "lan")
            with self.assertRaisesRegex(ValueError, "already registered"):
                self.ssh_setup(registration, "--confirm", key="RESERVED")
            fleet.import_staged(self.root, "reserved", offer["revision"])
            self.file.write_bytes(original)
            catalog = self.trusted(dict(other, node="offline-node"))
            cfg = dict(json.loads(catalog.read_bytes()), discover_tailnet=True, discover_lan=["eth2"])
            catalog.write_text(json.dumps(cfg))
            frozen = catalog.read_bytes()
            with self.assertRaisesRegex(ValueError, "repeated SSH alias"):
                self.ssh_setup(registration, "--confirm", alias="ALREADY-USED")
            self.assertEqual(catalog.read_bytes(), frozen)
            self.ssh_setup(registration, "--confirm")
            updated = json.loads(catalog.read_bytes())
            self.assertEqual(dict(updated, workers=updated["workers"][:-1]), cfg)
            with self.assertRaisesRegex(ValueError, "already registered"):
                self.ssh_setup(registration, "--confirm", key="new-id", alias="another-alias")
        self.assertEqual(self.file.read_bytes(), original)

    def test_tailnet_presence_is_local_optional_and_cannot_authorize_login(self):
        from hermes_compute.controller import fleet
        import subprocess

        linux = dict(self.raw, id="build", host="toolbox", os="linux", user="builder",
                     python="/usr/bin/python3", root="/opt/worker", node="approved-node",
                     routes=[dict(name="tailscale", alias="checked-linux")])
        path = self.trusted(linux)
        peer = dict(ID=linux["node"], HostName=linux["host"], OS="linux", Online=True)
        state = dict(BackendState="Running", TUN=True, Peer={"item": peer}, Self={"ID": "other"})

        def inventory(cmd, **kwargs):
            self.assertEqual(cmd, ["/usr/bin/tailscale", "status", "--json"])
            self.assertLessEqual(kwargs["timeout"], 1)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(state).encode())

        with patch.object(fleet.subprocess, "run", side_effect=inventory) as query, \
                patch.object(compute, "identify", side_effect=AssertionError("unexpected SSH")):
            offers = fleet.panel_options(self.root)["enrollments"]
            self.assertEqual([x["id"] for x in offers], ["build"])
            self.assertNotIn("approved-node", json.dumps(offers))
            self.assertEqual(query.call_count, 1)
            for change in (dict(Online=False), dict(OS="windows"), dict(ID="replacement"),
                           dict(HostName="different")):
                state["Peer"]["item"] = dict(peer, **change)
                self.assertEqual(fleet.panel_options(self.root)["enrollments"], [])
                with self.assertRaises(ValueError):
                    fleet.import_staged(self.root, "build", offers[0]["revision"])
            state["Peer"]["item"] = peer
            state["Self"]["ID"] = peer["ID"]
            self.assertEqual(fleet.panel_options(self.root)["enrollments"], [])
            path.chmod(0o644)
            query.reset_mock()
            self.assertEqual(fleet.panel_options(self.root)["enrollments"], [])
            query.assert_not_called()
            self.assertEqual(self.load(), {})

    def test_trusted_admission_refuses_changed_identity_and_duplicate_host(self):
        from hermes_compute.controller import fleet

        target = self.trusted()
        original = self.file.read_bytes()
        offer, = fleet.panel_options(self.root)["enrollments"]
        with patch.object(compute, "identify", side_effect=EOFError):
            with self.assertRaises(EOFError):
                fleet.import_staged(self.root, "mobile", offer["revision"])
        self.assertEqual(self.file.read_bytes(), original)
        with patch.object(compute, "identify", return_value=self.raw["owner"]) as dial:
            self.trusted(dict(self.raw, id="mobile", routes=[dict(name="lan", alias="changed")]))
            with self.assertRaises(ValueError):
                fleet.import_staged(self.root, "mobile", offer["revision"])
            dial.assert_not_called()
            fleet.prepare(self.root, "first", self.registration, "existing", "lan")
            self.assertEqual(fleet.panel_options(self.root)["enrollments"], [])
            self.trusted(dict(self.raw, id="mobile", host="OTHER", routes=[dict(name="lan", alias="other")]))
            second, = fleet.panel_options(self.root)["enrollments"]
            with self.assertRaises(ValueError):
                fleet.import_staged(self.root, "mobile", second["revision"])
            self.assertEqual(list(self.load()), ["first"])
            self.assertTrue(target.is_file())

    def test_tailnet_discovery_lists_only_unregistered_peers_without_dialing(self):
        from hermes_compute.controller import fleet
        import subprocess

        path = self.trusted()
        state: dict = dict(BackendState="Running", TUN=True, Self={"ID": "self"}, Peer={})
        for name, host, system, live in [
            ("linux-node", "lab-one", "linux", True), ("other-node", "lab-two", "windows", True),
            ("off", "sleeping", "linux", False), ("phone", "phone", "android", True),
            ("mine", "test-laptop", "windows", True), ("self", "not-remote", "linux", True),
            ("bad", "host/../../x", "linux", True), ("dup1", "duplicate", "linux", True),
            ("dup2", "DUPLICATE", "linux", True),
        ]:
            state["Peer"][name] = dict(ID=name, HostName=host, OS=system, Online=live,
                                      TailscaleIPs=["100.111.222.33"], DNSName="never-public")
        with patch.object(fleet.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(state).encode())) as local, \
                patch.object(compute, "identify", side_effect=AssertionError("no SSH")):
            self.assertNotIn("nearby", fleet.panel_options(self.root))
            local.assert_not_called()
            catalog = json.loads(path.read_bytes())
            path.write_text(json.dumps(dict(catalog, discover_tailnet=True)))
            view = fleet.panel_options(self.root)
            self.assertEqual(view.get("nearby"), [dict(host="lab-one", os="linux"),
                                                  dict(host="lab-two", os="windows")])
            self.assertEqual(local.call_count, 1)
            self.assertEqual([x["id"] for x in view["enrollments"]], ["mobile"])
            with self.assertRaises(ValueError):
                fleet.import_staged(self.root, "lab-one", "f" * 32)
            self.assertEqual(self.load(), {})
            path.write_text(json.dumps(dict(catalog, discover_tailnet="true")))
            self.assertNotIn("nearby", fleet.panel_options(self.root))

    def test_lan_offers_are_scoped_untrusted_deduplicated_and_never_dialed(self):
        from hermes_compute.controller import fleet

        path = self.trusted()
        original = self.file.read_bytes()
        policy = json.loads(path.read_bytes())
        with patch.object(fleet, "_lan_presence", create=True) as listen, \
                patch.object(compute, "identify", side_effect=AssertionError("no contact")):
            self.assertNotIn("lan", fleet.panel_options(self.root))
            listen.assert_not_called()
            listen.return_value = [["report-pc", "windows"], ["report-pc", "windows"],
                                   ["TEST-LAPTOP", "windows"], ["unsafe/path", "linux"],
                                   ["collision", "linux"], ["Collision", "windows"]]
            path.write_text(json.dumps(dict(policy, discover_lan=["eth2"])))
            rows = fleet.panel_options(self.root)
            self.assertEqual(rows.get("lan"), [dict(host="report-pc", os="windows")])
            listen.assert_called_once_with(["eth2"])
            with self.assertRaises(ValueError):
                fleet.import_staged(self.root, "report-pc", "b" * 32)
            listen.assert_called_once()
            with patch.object(fleet, "_tailnet_presence", return_value={("node", "report-pc", "windows")}):
                path.write_text(json.dumps(dict(policy, discover_lan=["eth2"], discover_tailnet=True)))
                view = fleet.panel_options(self.root)
                self.assertEqual(len(view["nearby"] + view["lan"]), 1)
            for invalid in ([], True, ["lo"], ["eth1", "eth1"], ["--any"], ["*"]):
                listen.reset_mock()
                path.write_text(json.dumps(dict(policy, discover_lan=invalid)))
                self.assertNotIn("lan", fleet.panel_options(self.root))
                listen.assert_not_called()
            self.assertEqual(self.file.read_bytes(), original)

    def test_change_lan_address_preserves_key_order_and_cannot_replay_approval(self):
        from hermes_compute.controller import fleet

        route = dict(name="wifi", alias="station", trust="station-key", target="10.203.45.8", source="10.203.45.7")
        item = dict(self.raw, id="mobile", routes=[dict(name="lan", alias="office"), route])
        fleet.set_state(item, "paused")
        self.file.write_text(json.dumps(dict(devices=[item])))
        dev = self.load()["mobile"]
        rev = fleet.revision(dev)
        old = self.file.read_bytes()
        self.assertTrue(hasattr(fleet, "readdress"), "missing safe address replacement")
        with patch.object(compute, "request") as dial:
            for bad in ("8.8.8.8", "127.0.0.1", "10.203.45.7", "10.203.45.8"):
                with self.assertRaises(ValueError):
                    fleet.readdress(self.root, "mobile", rev, "wifi", bad)
            with patch.object(d, "reserved_devices", return_value={"mobile"}), self.assertRaises(ValueError):
                fleet.readdress(self.root, "mobile", rev, "wifi", "10.203.45.9")
            dial.assert_not_called()
            dial.return_value = dict(kind="probe", connection=dict(host="wrong", operations=[], route="wifi"),
                                     operations=[], attempts=[])
            with self.assertRaises(ValueError):
                fleet.readdress(self.root, "mobile", rev, "wifi", "10.203.45.9")
            self.assertEqual(self.file.read_bytes(), old)
            dial.return_value["connection"]["host"] = item["host"]
            result = fleet.readdress(self.root, "mobile", rev, "wifi", "10.203.45.9")
            self.assertEqual(result["state"], "paused")
            self.assertNotEqual(result["revision"], rev)
            self.assertEqual(dial.call_args.args[0].route, "wifi")
            self.assertEqual(self.load()["mobile"]["routes"], [item["routes"][0], dict(route, target="10.203.45.9")])
            with self.assertRaises(ValueError):
                fleet.readdress(self.root, "mobile", rev, "wifi", "10.203.45.10")
            self.assertEqual(dial.call_count, 2)

    def test_discovery_does_not_block_scheduler_registry_claim(self):
        from hermes_compute.controller import fleet

        path = self.trusted()
        path.write_text(json.dumps({"workers": [], "discover_lan": ["eth0"]}))
        entered = []

        def browse(interfaces):
            with fleet.transaction(self.root):
                entered.append(interfaces)
            return []

        with patch.object(fleet, "_lan_presence", side_effect=browse):
            options = fleet.panel_options(self.root)
        self.assertEqual(entered, [["eth0"]])
        self.assertEqual(options["lan"], [])

    def test_no_contact_before_confirmation(self):
        self.file.write_text(
            json.dumps(
                dict(
                    devices=[
                        dict(
                            self.raw,
                            id="laptop",
                            routes=[dict(name="lan", alias="trusted")],
                            control=dict(state="pending", revision="b" * 32),
                        )
                    ]
                )
            )
        )
        with patch.object(compute, "request", side_effect=AssertionError("unexpected network")) as send:
            try:
                info = d.monitor(self.root, self.board)
            except ValueError:
                self.fail("the queue cannot represent pending devices")
            self.assertEqual(info["devices"], [])
            self.assertEqual(info["pending"][0]["id"], "laptop")
            send.assert_not_called()
            self.assertIsNone(compute.select_worker(self.load(), "java", "f" * 64)["selected"])
        self.assertNotIn("not-public", json.dumps(info))
        self.assertNotIn("trusted", json.dumps(info))
        self.assertNotIn("a" * 32, json.dumps(info))

    def prepare(self):
        import subprocess

        result = subprocess.run(
            [
                sys.executable,
                "-IB",
                BASE / "src/hermes_compute/controller/fleet.py",
                "--root",
                self.root,
                "prepare",
                "laptop",
                "--registration",
                self.registration,
                "--alias",
                "trusted",
                "--route",
                "wifi",
            ],
            capture_output=True,
            timeout=4,
        )
        self.assertEqual(result.returncode, 0, "registration import unavailable")
        self.assertNotIn(b"not-public", result.stdout + result.stderr)
        self.assertNotIn(b"a" * 32, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_pending_windows_requires_current_local_consent_on_all_import_paths(self):
        from hermes_compute.controller import fleet

        for source in ("staged", "trusted", "ssh-setup"):
            with self.subTest(source=source):
                self.file.write_text('{"devices":[]}')
                if source == "trusted":
                    self.trusted()
                    [offer] = fleet.panel_options(self.root)["enrollments"]
                elif source == "ssh-setup":
                    (self.root / "trusted-workers.json").unlink()
                    self.ssh_setup(self.windows_registration(), "--confirm", alias="wired")
                    [offer] = fleet.panel_options(self.root)["enrollments"]
                else:
                    offer = fleet.stage(self.root, "mobile", self.registration, "wired", "lan")
                with patch.object(compute, "identify", return_value=self.raw["owner"]):
                    pending = fleet.import_staged(self.root, "mobile", offer["revision"])
                original = self.file.read_bytes()
                sample = dict(kind="probe", connection=dict(host=self.raw["host"], route="lan", operations=[]),
                              operations=[], attempts=[])
                def act(verb, row):
                    return fleet.action(self.root, verb, "mobile", row["revision"])
                with patch.object(compute, "request", return_value=sample):
                    old = act("check", pending)
                    with self.assertRaises(ValueError, msg="legacy Worker cannot confirm Windows consent"):
                        act("activate", old)
                    self.assertEqual(old.get("consent"), "unsupported")
                    for state in ("waiting", "denied"):
                        sample["pairing"] = dict(state=state, ticket="a" * 32)
                        check = act("check", pending)
                        self.assertEqual(check["consent"], state)
                        self.assertNotIn("ticket", check)
                        with self.assertRaises(ValueError):
                            act("activate", check)
                    sample["pairing"] = dict(state="approved", ticket="b" * 32)
                    approved = act("check", pending)
                    self.assertEqual(approved["consent"], "approved")
                    self.assertNotIn("b" * 32, json.dumps(approved))
                    with self.assertRaises(ValueError):
                        act("activate", check)
                    with self.assertRaises(ValueError):
                        act("activate", approved)  # Worker did not acknowledge consumption
                    sample["pairing"]["ticket"] = "c" * 32
                    with self.assertRaises(ValueError):
                        act("activate", approved)
                    self.assertEqual(self.file.read_bytes(), original)
                    approved = act("check", pending)
                def finish(args, dev):
                    self.assertEqual(args.pairing["route"], "lan")
                    if "consume" not in args.pairing:
                        self.assertEqual(args.pairing.get("peek"), "only")
                        return sample
                    self.assertEqual(args.pairing["consume"], "c" * 32)
                    return dict(sample, pairing=dict(state="consumed", ticket="c" * 32))
                with patch.object(compute, "request", side_effect=finish):
                    active = act("activate", approved)
                    self.assertEqual((active["state"], active["mode"]), ("active", "monitor"))
                    self.assertEqual(compute.profile_mode(self.load()["mobile"]), "monitor")
                    if source == "ssh-setup":
                        self.assertEqual(self.load()["mobile"]["root"], "D:/Рабочий ПК/Hermes Compute Worker/worker")
                        self.assertNotIn("owner", (self.root / "trusted-workers.json").read_text())
                    with self.assertRaises(ValueError):
                        act("activate", approved)

    def test_slow_windows_verification_does_not_spend_the_consumption_timeout(self):
        from hermes_compute.controller import fleet

        pending = self.prepare()
        sample = dict(kind="probe", connection=dict(host=self.raw["host"], route="wifi", operations=[]),
                      operations=[], attempts=[], pairing=dict(state="approved", ticket="d" * 32))
        with patch.object(compute, "request", return_value=sample):
            checked = fleet.action(self.root, "check", "laptop", pending["revision"])
        clock = [100.0]
        steps = []

        def probe(args, device):
            consume = "consume" in args.pairing
            steps.append("consume" if consume else "peek")
            self.assertEqual(args.route, "wifi")
            clock[0] += 4.0
            self.assertGreater(args.deadline, clock[0], "shared timeout cut off the second Windows response")
            return dict(sample, pairing=dict(state="consumed", ticket="d" * 32)) if consume else sample

        with patch.object(fleet.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(compute, "request", side_effect=probe):
            result = fleet.action(self.root, "activate", "laptop", checked["revision"])
            self.assertEqual(result["mode"], "monitor")
            self.assertEqual(steps, ["peek", "consume"])

    def test_operator_prepare_and_two_step_approval(self):
        self.assertTrue((BASE / "src/hermes_compute/controller/fleet.py").is_file(), "missing private registration import")
        pending = self.prepare()
        self.assertEqual(pending["state"], "pending")
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        from hermes_compute.controller import fleet

        dev = self.load()["laptop"]
        self.assertEqual(dev["routes"], [dict(name="wifi", alias="trusted")])
        before = self.file.read_bytes()
        sample: dict = dict(
            kind="probe",
            operations=["java"],
            connection=dict(
                operations=["java"], route="wifi", host="TEST-LAPTOP", pid=18, started=45, connect_ms=91
            ),
            attempts=[],
        )

        def act(verb, rev=None):
            return fleet.action(self.root, verb, "laptop", rev or pending["revision"])

        with patch.object(compute, "request", side_effect=EOFError()):
            with self.assertRaises((ValueError, EOFError)):
                act("check")
        self.assertEqual(self.file.read_bytes(), before)
        def answer(args, dev):
            state = "consumed" if "consume" in getattr(args, "pairing", {}) else "approved"
            return dict(sample, pairing=dict(state=state, ticket="f" * 32))

        with patch.object(compute, "request", side_effect=answer) as send:
            view = act("check")
            self.assertEqual(view["operations"], [])
            self.assertEqual(view["consent"], "approved")
            self.assertEqual(send.call_args.args[0].action, "probe")
            self.assertEqual(self.file.read_bytes(), before)
            with self.assertRaises(ValueError):
                act("activate")
            online = act("activate", view["revision"])
            self.assertEqual(online["state"], "active")
            self.assertEqual(self.load()["laptop"]["control"]["state"], "active")
            paused = act("pause", online["revision"])
            self.assertEqual(paused["state"], "paused")
            self.assertEqual(send.call_count, 4)
            with self.assertRaises(ValueError):
                act("pause", online["revision"])
            self.assertEqual(act("resume", paused["revision"])["state"], "active")
        with self.assertRaises(ValueError):
            fleet.prepare(self.root, "other", self.registration, "wifi2", "lan")

    def test_untrusted_registration_and_implicit_local_routes_refused(self):
        self.assertTrue((BASE / "src/hermes_compute/controller/fleet.py").is_file(), "missing private registration import")
        from hermes_compute.controller import fleet

        before = self.file.read_bytes()
        self.registration.chmod(0o644)
        with self.assertRaises(ValueError):
            fleet.prepare(self.root, "laptop", self.registration, "trusted", "lan")
        self.registration.chmod(0o600)
        for name, value in [
            ("os", "ios"),
            ("python", "C:/Bad & invalid/python.exe"),
            ("host", "bad\nhost"),
            ("routes", [dict(name="x", alias="other")]),
        ]:
            self.registration.write_text(json.dumps(dict(device=dict(self.raw, **{name: value}))))
            with self.assertRaises(ValueError):
                fleet.prepare(self.root, "laptop", self.registration, "trusted", "lan")
        self.assertEqual(self.file.read_bytes(), before)

    def test_real_worker_capability_confirmation(self):
        import socket
        import subprocess

        from hermes_compute.controller import fleet

        folder = self.root / "node"
        folder.mkdir(mode=0o700)
        bundle = folder / "worker.pyz"
        compute.bundle(bundle)
        reg = subprocess.run(
            [sys.executable, "-ISB", bundle, "init"], check=True, capture_output=True, timeout=10
        )
        self.registration.write_bytes(reg.stdout)
        real = socket.gethostname()
        self.assertEqual(json.loads(reg.stdout)["device"]["host"], real)
        with (
            patch.object(socket, "gethostname", return_value="separate-controller"),
            patch.object(
                compute, "command", return_value=[sys.executable, "-ISB", str(bundle)]
            ) as transport,
        ):
            fleet.prepare(self.root, "laptop", self.registration, "trusted", "lan")
            info = d.monitor(self.root, self.board)
            transport.assert_not_called()
            pending = info["pending"][0]
            self.assertEqual(pending["revision"], fleet.revision(self.load()["laptop"]))
            check = fleet.action(self.root, "check", "laptop", pending["revision"])
            self.assertIn("pycheck", check["operations"])
            self.assertEqual(transport.call_count, 1)
            result = fleet.action(self.root, "activate", "laptop", check["revision"])
            self.assertEqual(transport.call_count, 2)
            info = d.monitor(self.root, self.board)
            self.assertEqual(info["devices"][0]["revision"], result["revision"])
            self.assertEqual(len(info["pending"]), 0)
            fleet.action(self.root, "pause", "laptop", result["revision"])
            transport.reset_mock()
            self.assertEqual(d.monitor(self.root, self.board)["devices"][0]["status"], "paused")
            transport.assert_not_called()
            with self.assertRaises(ValueError):
                compute.request(SimpleNamespace(action="run", route=None), self.load()["laptop"])
            transport.assert_not_called()
            self.assertFalse(list((folder / "data/jobs").iterdir()))

    def test_registration_recovers_unicode_paths_offline(self):
        from hermes_compute.controller import fleet

        raw = dict(self.raw, python="D:/Сборки ПК/runtime/python.exe",
                   root="D:/Сборки ПК/Hermes Compute Worker/worker")
        self.registration.write_text(json.dumps({"device": raw}))
        with patch.object(compute, "request", side_effect=AssertionError("unexpected SSH")), \
                patch.object(compute, "identify", side_effect=AssertionError("no remote path lookup")):
            offer = fleet.stage(self.root, "travel", self.registration, "wired", "lan")
            pending = fleet.import_staged(self.root, "travel", offer["revision"])
            self.assertEqual(pending["state"], "pending")
            self.assertEqual(self.load()["travel"]["python"], raw["python"])
            self.assertEqual(self.load()["travel"]["root"], raw["root"])
            self.assertNotIn("runtime", json.dumps(pending))

    def test_server_stage_reserves_identity_without_contact_and_refuses_unsafe_offer(self):
        from hermes_compute.controller import fleet

        frozen = self.file.read_bytes()
        with patch.object(compute, "request", side_effect=AssertionError("unexpected probe")):
            offer = fleet.stage(self.root, "laptop", self.registration, "trusted", "lan")
            self.assertEqual(self.file.read_bytes(), frozen)
            self.assertEqual(fleet.panel_options(self.root)["enrollments"], [offer])
            with self.assertRaises(ValueError):
                fleet.stage(self.root, "duplicate", self.registration, "other-alias", "lan")
            directory = self.root / "enrollments"
            path = directory / "laptop.json"
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.chmod(0o644)
            self.assertEqual(fleet.panel_options(self.root)["enrollments"], [])
            with self.assertRaises(ValueError):
                fleet.import_staged(self.root, "laptop", offer["revision"])
            path.chmod(0o600)
            renamed = path.with_suffix(".saved")
            path.rename(renamed)
            path.symlink_to(renamed)
            self.assertEqual(fleet.panel_options(self.root)["enrollments"], [])
            with self.assertRaises(ValueError):
                fleet.import_staged(self.root, "laptop", offer["revision"])
            path.unlink()
            renamed.rename(path)
            self.assertEqual(self.file.read_bytes(), frozen)
            pending = fleet.import_staged(self.root, "laptop", offer["revision"])
            self.assertNotEqual(pending["revision"], offer["revision"])
            self.assertEqual(self.load()["laptop"]["control"]["state"], "pending")
            self.assertFalse(path.exists())
            self.assertTrue(self.registration.is_file())

    def test_different_capabilities_cannot_be_confirmed_and_legacy_id_pauses(self):
        from hermes_compute.controller import fleet

        pending = self.prepare()
        sample: dict = dict(
            kind="probe",
            operations=["java"],
            connection=dict(
                operations=["java"], route="wifi", host="TEST-LAPTOP", pid=18, started=45, connect_ms=91
            ),
            attempts=[],
        )
        sample["pairing"] = dict(state="approved", ticket="d" * 32)
        with patch.object(compute, "request", return_value=sample):
            view = fleet.action(self.root, "check", "laptop", pending["revision"])
            self.assertEqual(view["consent"], "approved")
            sample["connection"]["windows_snapshot"] = "b" * 64
            with self.assertRaises(ValueError):
                fleet.action(self.root, "activate", "laptop", view["revision"])
            self.assertEqual(self.load()["laptop"]["control"]["state"], "pending")
        dev = self.load()["laptop"]
        del dev["control"]
        self.file.write_text(json.dumps(dict(devices=[dev])))
        rev = fleet.revision(dev)
        self.assertEqual(fleet.action(self.root, "pause", "laptop", rev)["state"], "paused")
        self.assertEqual(self.load()["laptop"]["routes"], dev["routes"])

    def test_owner_assignment_never_falls_back_to_another_worker(self):
        from hermes_compute.controller import fleet

        self.assertTrue(hasattr(fleet, "assign"), "no owner placement control")
        a = dict(self.raw, id="one", routes=[dict(name="lan", alias="trusted")])
        b = dict(a, id="two", host="other", owner="d" * 32, routes=[dict(name="lan", alias="other")])
        self.file.write_text(json.dumps(dict(devices=[a, b])))
        rule = dict(
            project="/project",
            include=["Hello.java"],
            snapshot="f" * 64,
            operation="java",
            devices=["one", "two"],
        )
        (self.root / "recipes.json").write_text(json.dumps(dict(hello=rule)))
        with self.assertRaises(ValueError):
            fleet.assign(self.root, "hello", "unknown")
        fleet.assign(self.root, "hello", "two")
        key = d.recipe(self.root, "hello")[1]
        self.board.ready.return_value = [
            dict(task_id="t_1234abcd", recipe="hello", key=key, snapshot=rule["snapshot"])
        ]
        with patch.object(compute, "select_worker", return_value=dict(selected=None)) as pick:
            self.assertEqual(d.once(self.root, self.board, self.load())["status"], "waiting")
            self.assertEqual(list(pick.call_args.args[0]), ["two"])
            fleet.assign(self.root, "hello", "auto")
            self.assertEqual(d.once(self.root, self.board, self.load())["status"], "waiting")
            self.assertEqual(list(pick.call_args.args[0]), ["one", "two"])
        self.board.claim.assert_not_called()

    def test_pause_between_probe_and_claim_does_not_dispatch(self):
        from hermes_compute.controller import fleet

        a = dict(self.raw, id="one", routes=[dict(name="lan", alias="trusted")])
        self.file.write_text(json.dumps(dict(devices=[a])))
        rule = dict(
            project="/project",
            include=["Hello.java"],
            snapshot="f" * 64,
            operation="java",
            devices=["one"],
        )
        (self.root / "recipes.json").write_text(json.dumps(dict(hello=rule)))
        self.board.ready.return_value = [
            dict(
                task_id="t_1234abcd",
                recipe="hello",
                key=d.recipe(self.root, "hello")[1],
                snapshot=rule["snapshot"],
            )
        ]

        def select(*args, **kwargs):
            fleet.action(self.root, "pause", "one", fleet.revision(a))
            return dict(selected="one")

        with (
            patch.object(compute, "select_worker", side_effect=select),
            patch.object(compute, "request") as send,
        ):
            result = d.once(self.root, self.board, self.load())
            self.board.claim.assert_not_called()
            send.assert_not_called()
            self.assertEqual(result["status"], "waiting")

    def test_assignment_options_keep_owner_policy_and_reject_old_revision_after_auto_cycle(self):
        from hermes_compute.controller import fleet

        def worker(key, **extra):
            return dict(self.raw, id=key, host=key, routes=[dict(name="lan", alias=key)], **extra)

        active = worker("active")
        paused = worker("paused", control=dict(state="paused", revision="a" * 32))
        monitor = worker("monitor", profile=dict(mode="monitor"))
        local = worker("local")
        local["routes"] = [dict(name="local", local=True)]
        entries = [active, paused, monitor, local, worker("unknown-to-project")]
        for i, row in enumerate(entries):
            row["owner"] = f"{i:032x}"
        self.file.write_text(json.dumps(dict(devices=entries)))
        rule = dict(project="/project", include=["Hello.java"], snapshot="f" * 64,
                    operation="java", devices=["active", "paused", "monitor", "local"])
        recipe_file = self.root / "recipes.json"
        recipe_file.write_text(json.dumps(dict(hello=rule)))
        with patch.object(compute, "request", side_effect=AssertionError("unexpected probe")):
            options = fleet.panel_options(self.root).get("placements", {}).get("hello")
            self.assertIsNotNone(options, "no owner placement metadata")
            self.assertEqual(options["devices"], ["active"])
            for key in ("paused", "monitor", "local", "unknown-to-project"):
                with self.assertRaises(ValueError):
                    fleet.assign(self.root, "hello", key, options["revision"])
            fleet.assign(self.root, "hello", "active", options["revision"])
            rev = fleet.panel_options(self.root)["placements"]["hello"]["revision"]
            fleet.assign(self.root, "hello", "auto", rev)
            with self.assertRaises(ValueError):
                fleet.assign(self.root, "hello", "active", options["revision"])
            fresh = fleet.panel_options(self.root)["placements"]["hello"]
            self.assertEqual(fresh["device"], "auto")
            recipe_file.write_text(json.dumps(dict(hello=dict(rule, devices=["active"]))))
            with self.assertRaises(ValueError):
                fleet.assign(self.root, "hello", "active", fresh["revision"])
            self.assertEqual(fleet.placement(self.root, "hello"), "auto")

    def test_owner_route_recheck_and_safe_removal(self):
        from hermes_compute.controller import fleet

        pending = self.prepare()
        self.assertTrue(hasattr(fleet, "change_route"), "no controlled route switch")
        with self.assertRaises(ValueError):
            fleet.change_route(self.root, "laptop", pending["revision"], "lan", "wired")
        dev = self.load()["laptop"]
        dev["control"]["state"] = "paused"
        self.file.write_text(json.dumps(dict(devices=[dev])))
        rev = fleet.revision(dev)
        before = self.file.read_bytes()
        with patch.object(compute, "request", side_effect=EOFError()) as send:
            with self.assertRaises(EOFError):
                fleet.change_route(self.root, "laptop", rev, "lan", "wired")
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[1]["routes"][0]["alias"], "wired")
            self.assertEqual(before, self.file.read_bytes())
        sample = dict(
            kind="probe",
            operations=["java"],
            connection=dict(
                operations=["java"], route="lan", host="TEST-LAPTOP", pid=18, started=45, connect_ms=91
            ),
            attempts=["f" * 32],
        )
        with patch.object(compute, "request", return_value=sample):
            with self.assertRaises(ValueError):
                fleet.change_route(self.root, "laptop", rev, "lan", "wired")
            sample["attempts"] = []
            result = fleet.change_route(self.root, "laptop", rev, "lan", "wired")
            self.assertEqual(result["state"], "paused")
            self.assertEqual(list(self.load()), ["laptop"])
            self.assertEqual([r["name"] for r in self.load()["laptop"]["routes"]], ["lan", "wifi"])
            with self.assertRaises(ValueError):
                fleet.forget(self.root, "laptop", rev)
            (self.root / "recipes.json").write_text(json.dumps(dict(hello=dict(devices=["laptop"]))))
            with self.assertRaises(ValueError):
                fleet.forget(self.root, "laptop", result["revision"])
            (self.root / "recipes.json").write_text("{}")
            fleet.forget(self.root, "laptop", result["revision"])
            self.assertEqual(self.load(), {})
            self.assertTrue(self.registration.is_file())

    def test_cancel_pending_without_contact(self):
        from hermes_compute.controller import fleet

        item = self.prepare()
        self.assertTrue(hasattr(fleet, "forget"), "owner cannot cancel enrollment")
        with patch.object(compute, "request", side_effect=AssertionError("unexpected network")):
            self.assertEqual(fleet.forget(self.root, item["id"], item["revision"])["state"], "removed")
            self.assertEqual(self.load(), {})

    def test_only_local_operator_can_set_stricter_profile_on_paused_device(self):
        from hermes_compute.controller import fleet

        pending = self.prepare()
        self.assertTrue(hasattr(fleet, "configure"), "missing profile configuration")
        profile = self.root / "limits.json"
        profile.write_text(json.dumps(dict(mode="monitor", cpu_max=25)))
        profile.chmod(0o600)
        changed = fleet.configure(self.root, "laptop", pending["revision"], profile)
        self.assertNotEqual(changed["revision"], pending["revision"])
        self.assertEqual(self.load()["laptop"]["profile"]["mode"], "monitor")
        with self.assertRaises(ValueError):
            fleet.configure(self.root, "laptop", pending["revision"], profile)
        with self.assertRaises(ValueError):
            fleet.action(self.root, "profile", "laptop", changed["revision"])
        dev = self.load()["laptop"]
        dev["control"]["state"] = "active"
        self.file.write_text(json.dumps(dict(devices=[dev])))
        with self.assertRaises(ValueError):
            fleet.configure(self.root, "laptop", fleet.revision(dev), profile)
        with patch.object(compute, "request", side_effect=AssertionError("disallowed")):
            self.assertIsNone(fleet.claim_current(self.root, self.board, "t_1234abcd", "hello", dev))
            self.board.claim.assert_not_called()

    def test_device_panel_and_owner_agree_on_orphan_recovery(self):
        from hermes_compute.controller import fleet

        dev = dict(self.raw, id="one", routes=[dict(name="lan", alias="trusted")])
        self.file.write_text(json.dumps(dict(devices=[dev])))
        task = "t_acdc1234"
        attempt = "b" * 32
        snap = "f" * 64
        claim = dict(task_id=task, key="e" * 64, snapshot=snap, attempt=attempt)
        d._reserve(self.root, claim, dev, d._host_keys(dev))
        folder = self.root / "results" / task / attempt
        folder.mkdir(mode=0o700)
        rule = dict(
            project="/project", include=["Hello.java"], snapshot=snap, operation="java", devices=["one"]
        )
        (self.root / "recipes.json").write_text(json.dumps(dict(hello=rule)))
        with patch.object(
            compute, "request", side_effect=AssertionError("should not contact an unresolved host")
        ):
            view = d.monitor(self.root, self.board)
            self.assertEqual(view["devices"][0]["status"], "reserved")
            self.assertEqual(view["plans"]["hello"]["reasons"]["one"], ["unconfirmed"])
            self.assertIsNone(view["plans"]["hello"]["selected"])
        paused = fleet.action(self.root, "pause", "one", fleet.revision(dev))
        cfg = self.root / "limits.json"
        cfg.write_text("{}")
        cfg.chmod(0o600)
        with self.assertRaises((ValueError, OSError)):
            fleet.configure(self.root, "one", paused["revision"], cfg)
        compute.save(
            folder / "request.json",
            dict(device="one", attempt=attempt, snapshot=snap, owner=dev["owner"]),
        )
        compute.save(folder / "cleanup.json", dict(attempt=attempt, clean=True))
        self.assertEqual(fleet.configure(self.root, "one", paused["revision"], cfg)["state"], "paused")


if __name__ == "__main__":
    unittest.main()
