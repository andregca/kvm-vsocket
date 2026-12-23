# SPDX-License-Identifier: Apache-2.0
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from ipaddress import ip_interface
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location("installer", ROOT / "kvm-vsocket.py")
app = module_from_spec(spec)
spec.loader.exec_module(app)


def output(value):
    return Mock(stdout=json.dumps(value))


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.config = app.read_config(ROOT / "examples/ibm-cloud.yaml")
        self.raw = self.config["interfaces"]
        self.entries = app.parse_interfaces(self.raw)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_bootstrap_and_preview(self):
        self.config["serial"] = "synthetic-test"
        data = app.render_user_data(self.config)
        self.assertIn('serial = "synthetic-test"', data)
        self.assertIn('address = "192.168.200.20"', data)
        self.assertNotIn("default_gw", data)
        self.assertNotIn("dns", data)
        with redirect_stdout(StringIO()) as plan:
            app.preview("create", self.config, "vm", self.root, self.root / "state", False, False)
        self.assertNotIn("synthetic-test", plan.getvalue())
        self.assertNotIn("rm -f", plan.getvalue())
        args = app.install_command(self.config, "vm", None, "disk", "seed")
        for token in ("pc-q35-8.0", "host-passthrough", "--autostart",
                      "path=disk,format=qcow2,bus=virtio",
                      "path=seed,device=cdrom,format=raw,bus=sata,target.dev=sdc,readonly=on"):
            self.assertIn(token, args)
        for path in app.DEFAULT_FIRMWARE.values():
            self.assertIn(path, args[args.index("--boot") + 1])
        self.assertIn("cidata", app.seed_command("seed", "data"))
        self.assertEqual([s for s in args if s.startswith("network=")],
                         [f"network=kvm-{r},model=virtio" for r in ("wan1", "lan1", "mgmt")])

    def test_overlap_and_nic_reuse(self):
        lan = self.raw["lan1"]
        lan["host"]["bridge_port"] = "ens3"
        with self.assertRaisesRegex(app.ConfigError, "uplink"):
            app.parse_interfaces(self.raw)
        lan["host"]["bridge_port"] = "ens4"
        lan["bridge"]["expected_host_ipv4"] = "192.168.60.19/26"
        with self.assertRaisesRegex(app.ConfigError, "overlaps"):
            app.parse_interfaces(self.raw)
        del lan["bridge"]["expected_host_ipv4"]
        self.config["seed_network"]["LAN1"]["address"] = "192.168.50.20"
        with self.assertRaisesRegex(app.ConfigError, "overlaps"):
            app.seed_network_settings(self.config)

    @patch.object(app, "run")
    def test_secondary_host_address(self, run):
        for dev in ("kvmlan1", "ens4", "lo"):
            run.return_value = output([dict(ifname=dev, addr_info=[
                dict(local="192.168.200.19"), dict(local="192.168.200.20", secondary=True)])])
            with self.assertRaisesRegex(app.ConfigError, dev):
                app.check_lan(self.config, self.entries)

    @patch.object(app, "run")
    def test_routes(self, run):
        direct = dict(dst="192.168.200.0/26", dev="kvmlan1")
        run.side_effect = [output([]), output([direct]), output([dict(dev="kvmlan1")])]
        app.check_lan(self.config, self.entries)
        for routes, lookup in (([], []), ([direct, dict(dst="192.168.200.20", dev="ens4")], []),
                               ([direct], [dict(dev="ens3")]), ([direct], [dict(dev="kvmlan1", gateway="x")])):
            run.side_effect = [output([]), output(routes), output(lookup)]
            with self.assertRaisesRegex(app.ConfigError, "route"):
                app.check_lan(self.config, self.entries)

    def test_dhcp_warning_scope(self):
        for name in ("ens3", "ens4"):
            (self.root / name).mkdir()
        task = self.root / "123"
        task.mkdir()
        (task / "comm").write_text("dhclient\n")
        for arg, warn in (("ens3", False), ("ens4", True), ("", True)):
            (task / "cmdline").write_bytes(f"dhclient\0{arg}\0".encode())
            with patch.object(app, "NET_DIR", self.root), redirect_stderr(StringIO()) as err:
                app.warn_dhcp_clients("ens4", self.root)
            self.assertEqual("PID 123" in err.getvalue(), warn)

    def test_existing_console_preserved(self):
        log = self.root / "vm.log"
        log.write_text("history")
        with patch.object(app, "firmware_paths", return_value=[]):
            with self.assertRaisesRegex(app.ConfigError, "Preserving"):
                app.validate_install(self.config, "vm", log, Path(__file__))
        self.assertEqual(log.read_text(), "history")

    @unittest.skipUnless(shutil.which("xmllint"), "optional XPath verification needs xmllint")
    def test_reuse_xpath(self):
        for entry in self.entries:
            xml = app.network_xml(entry, "test")
            xpath = app.forwarding_command(entry)[-2]

            def matches(source):
                return subprocess.check_output(["xmllint", "--xpath", f"boolean({xpath})", "-"],
                                               input=source, text=True).strip() == "true"

            self.assertTrue(matches(xml))
            if entry["role"] != "lan1":
                self.assertTrue(matches(xml.replace('prefix="24"', 'netmask="255.255.255.0"')))
                for value in ("guest_dhcp_start", "guest_dhcp_end"):
                    self.assertFalse(matches(xml.replace(entry[value], "10.0.0.2")))
                self.assertFalse(matches(xml.replace('prefix="24"', 'prefix="25"')))

    @patch.object(app.time, "sleep")
    @patch.object(app, "run")
    @patch.object(app, "global_addresses")
    def test_rollback_requires_original_prefix(self, addresses, run, sleep):
        with patch.object(app, "NETPLAN_DIR", self.root), patch.object(app, "NET_DIR", self.root):
            path, record = app.host_bridge_files(self.root, "vm")
            app.write_private(record, json.dumps(dict(bridge="br", port="eth1", yaml="test",
                              original_had_ipv4=True, original_addresses=["192.168.200.19/26"])))
            app.write_private(path, "test")
            addresses.return_value = {ip_interface("192.168.200.19/24")}
            with self.assertRaisesRegex(app.ConfigError, "original IPv4"):
                app.restore_host_bridge(self.root, "vm")
            self.assertTrue(record.exists())
            addresses.return_value = {ip_interface("192.168.200.19/26")}
            app.restore_host_bridge(self.root, "vm")
            self.assertFalse(record.exists())

    def test_wan2_without_mgmt(self):
        wan2 = self.raw.pop("mgmt")
        wan2["host"] = {"uplink_nic": "ens5"}
        wan2["libvirt"]["name"] = "second"
        self.raw["wan2"] = wan2
        args = app.install_command(self.config, "vm", None, "disk", "seed")
        self.assertEqual([s for s in args if s.startswith("network=")],
                         [f"network={r},model=virtio" for r in ("kvm-wan1", "kvm-lan1", "second")])
        wan2["host"]["uplink_nic"] = "ens4"
        with self.assertRaisesRegex(app.ConfigError, "uplink"):
            app.parse_interfaces(self.raw)

    @patch.object(app, "remove_networks")
    @patch.object(app, "provision_networks", side_effect=app.ConfigError("failed"))
    @patch.object(app, "owned_network_records", side_effect=[["old"], ["old", "new"]])
    def test_rollback_excludes_existing_resources(self, records, provision, remove):
        _, record = app.host_bridge_files(self.root, "vm")
        record.touch()
        with self.assertRaises(app.ConfigError):
            app.ensure_networks(self.config, "vm", self.root)
        remove.assert_called_once_with(self.root, "vm", records=["new"], restore_host=False)

    @patch.object(app, "run")
    def test_changed_netplan_preserved(self, run):
        with patch.object(app, "NETPLAN_DIR", self.root):
            path, record = app.host_bridge_files(self.root, "vm")
            app.write_private(record, json.dumps(dict(bridge="br", port="eth1", yaml="original",
                                                      original_had_ipv4=True)))
            app.write_private(path, "local edits")
            with self.assertRaisesRegex(app.ConfigError, "changed"):
                app.restore_host_bridge(self.root, "vm")
            self.assertEqual(path.read_text(), "local edits")
            self.assertTrue(record.exists())
            run.assert_not_called()

    def test_malformed_yaml_hides_values(self):
        path = self.root / "bad.yaml"
        path.write_text("serial: [synthetic-test")
        with self.assertRaises(app.ConfigError) as error:
            app.read_config(path)
        self.assertNotIn("synthetic-test", str(error.exception))
