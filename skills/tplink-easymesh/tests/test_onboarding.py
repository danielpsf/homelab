from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import onboarding as flow
import tplink_mesh as cli


class Onboarding(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.y, self.e = self.root / "easymesh.yaml", self.root / "network.env"
        self.doc = {
            "controller": {"host": "192.0.2.1"}, "system": {}, "wifi": {},
            "easymesh": {"enabled": True, "nodes": [
                {"name": "Main", "role": "main_router", "mac": "${MAIN}", "ip": "192.0.2.1"}]},
            "lan": {"ip": "192.0.2.1", "netmask": "255.255.255.0"},
            "dhcp": {"enabled": True, "pool_start": "192.0.2.100", "pool_end": "192.0.2.253",
                     "reservations": []}}
        self.y.write_text(yaml.safe_dump(self.doc))
        self.e.write_text("MAIN=00-00-5E-00-53-01\n# preserve me\nEXTRA='preserved'")
        self.y.chmod(0o600)
        self.e.chmod(0o600)
        for key, value in [("DEFAULT_IAC_FILE", self.y), ("DEFAULT_NET_ENV", self.e),
                           ("DEFAULT_CRED_ENV", self.root / "absent")]:
            self.enterContext(patch.object(cli, key, value))
        self.live, _ = cli.substitute_vars(self.doc, cli.load_env_file(self.e))
        self.node = {"name": "New", "role": "satellite_router", "location": "other",
                     "model": "EX1500", "mac": "02-00-5E-00-53-05", "ip": "192.0.2.123",
                     "expected_backhaul": "wire"}
        self.live["easymesh"]["nodes"].append(self.node)
        self.raw = [self.live["easymesh"]["nodes"][0],
                    dict(self.node, connect_type="wire", status="connected", link_speed_wire=1024000)]
        self.lease = {"macaddr": "00-00-5E-00-53-05", "ipaddr": "192.0.2.123", "leasetime": "1:0:0"}
        self.leases = [self.lease]
        self.client = MagicMock()
        self.client.__enter__.return_value = self.client
        self.client.read.return_value = {"success": True, "data": self.raw}
        self.client.load.return_value = {"success": True, "data": self.leases}
        self.enterContext(patch.object(cli, "make_client", return_value=self.client))
        self.enterContext(patch.object(cli, "_extract_live_state", side_effect=lambda _: deepcopy(self.live)))
        self.pi = self.enterContext(patch.object(flow, "pi", return_value="lladdr 00:00:5e:00:53:05 REACHABLE"))

        def rename(path, data):
            self.node["name"] = self.raw[1]["name"] = data["name"]

        def reserve(path, data, index):
            self.live["dhcp"]["reservations"].append(dict(data, enable=True))

        self.client.write.side_effect = rename
        self.client.insert.side_effect = reserve

    def cmd(self, *args):
        return flow.run(cli, cli.build_parser().parse_args(args))

    def apply(self):
        return self.cmd("onboard", "--location", "Garage", "--yes")

    def test_plan_is_read_only_and_skips_an_occupied_address(self):
        self.leases.append(dict(self.lease, macaddr="00-00-5E-00-53-06", ipaddr="192.0.2.5"))
        self.assertEqual(len(self.cmd("discover")["new_nodes"]), 1)
        self.assertEqual(self.cmd("onboard", "--location", "Garage")["ip"], "192.0.2.6")
        self.client.insert.assert_not_called()
        self.client.write.assert_not_called()
        self.pi.assert_not_called()
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_registered_once_and_verified_after_renewal(self):
        before = self.y.read_bytes()
        old_env = self.e.read_bytes()
        out = self.apply()
        self.assertEqual(out["status"], "reserved")
        self.assertEqual((Path(out["backup"]) / self.y.name).read_bytes(), before)
        self.assertEqual(self.client.insert.call_args.args[1]["mac"], self.lease["macaddr"])
        self.assertNotIn(self.lease["macaddr"], self.y.read_text())
        self.assertNotIn(self.node["mac"], self.y.read_text())
        self.assertTrue(self.e.read_bytes().startswith(old_env + b"\n"))
        for f in (self.y, self.e):
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.apply()["status"], "already_managed")
        self.client.write.assert_called_once()
        self.client.insert.assert_called_once()
        with self.assertRaisesRegex(SystemExit, "renewal"):
            self.cmd("verify", "--location", "Garage")
        self.lease.update(ipaddr=out["ip"], leasetime="Permanent")
        verified = self.cmd("verify", "--location", "Garage")
        self.assertEqual(verified["status"], "verified")
        self.assertEqual(verified["wired_mbps"], 1000)
        self.assertNotEqual(verified["reported_ip"], verified["ip"])

    def test_drift_and_duplicate_lease_fail_closed(self):
        self.live["dhcp"]["pool_start"] = "192.0.2.50"
        with self.assertRaisesRegex(SystemExit, "drift"):
            self.apply()
        self.live["dhcp"]["pool_start"] = "192.0.2.100"
        self.leases.append(dict(self.lease, ipaddr="192.0.2.150"))
        with self.assertRaisesRegex(SystemExit, "one matching"):
            self.apply()
        self.client.write.assert_not_called()

    def test_multiple_candidates_and_unwired_refused(self):
        self.live["easymesh"]["nodes"].append(dict(self.node, mac="02-00-5E-00-53-07"))
        with self.assertRaisesRegex(SystemExit, "exactly one"):
            self.apply()
        self.live["easymesh"]["nodes"].pop()
        self.raw[1]["connect_type"] = "wifi"
        with self.assertRaisesRegex(SystemExit, "wired"):
            self.apply()
        self.client.write.assert_not_called()

    def test_label_delimiters_and_ambiguous_locations(self):
        for location, name in [("bad;location", "bad;location"), ("Garage", "One;Two - Garage")]:
            with self.assertRaisesRegex(SystemExit, "short location"):
                self.cmd("onboard", "--location", location, "--name", name, "--yes")
        self.client.write.assert_not_called()
        self.cmd("onboard", "--location", "Garage", "--name", "Annex - Garage", "--yes")
        self.lease.update(ipaddr="192.0.2.5", leasetime="Permanent")
        self.assertEqual(self.cmd("verify", "--location", "Garage")["name"], "Annex - Garage")
        with self.assertRaisesRegex(SystemExit, "different name"):
            self.cmd("onboard", "--location", "Garage", "--name", "Office - Garage", "--yes")

    def test_plan_id_pins_hardware_and_address_before_writes(self):
        args = ("onboard", "--location", "Garage")
        approved = self.cmd(*args, "--json")["plan_id"]
        self.assertRegex(approved, "^[0-9a-f]{64}$")
        self.node["mac"] = self.raw[1]["mac"] = "02-00-5E-00-53-06"
        self.lease["macaddr"] = "00-00-5E-00-53-06"
        with self.assertRaisesRegex(SystemExit, "plan changed"):
            self.cmd(*args, "--plan-id", approved, "--yes")
        self.node["mac"] = self.raw[1]["mac"] = "02-00-5E-00-53-05"
        self.lease["macaddr"] = "00-00-5E-00-53-05"
        self.leases.append(dict(self.lease, macaddr="00-00-5E-00-53-06", ipaddr="192.0.2.5"))
        with self.assertRaisesRegex(SystemExit, "plan changed"):
            self.cmd(*args, "--plan-id", approved, "--yes")
        self.client.write.assert_not_called()
        self.client.insert.assert_not_called()
        self.pi.assert_not_called()
        self.leases.pop()
        self.cmd(*args, "--plan-id", approved, "--yes")
        self.assertEqual(self.cmd(*args)["plan_id"], approved)
        self.lease.update(ipaddr="192.0.2.5", leasetime="Permanent")
        with self.assertRaisesRegex(SystemExit, "plan changed"):
            self.cmd(*args, "--plan-id", approved, "--yes")
        self.client.write.assert_called_once()
        self.client.insert.assert_called_once()

    def test_failed_lan_check_does_not_write(self):
        self.pi.side_effect = ["", "lladdr 00:00:5e:00:53:05", SystemExit("occupied")]
        with self.assertRaisesRegex(SystemExit, "occupied"):
            self.apply()
        self.assertEqual(self.pi.call_args.args[2:4], ("arping", "-D"))
        self.client.write.assert_not_called()

    def test_missing_readback_preserves_private_inventory(self):
        before = [p.read_bytes() for p in (self.y, self.e)]
        self.client.insert.side_effect = None
        with self.assertRaisesRegex(SystemExit, "partial"):
            self.apply()
        self.assertEqual(before, [p.read_bytes() for p in (self.y, self.e)])
