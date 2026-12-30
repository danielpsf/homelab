import pathlib
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import tplink_mesh as mesh


class Restore(unittest.TestCase):
    def test_logout_matches_web_client(self):
        c = mesh.MeshCLIClient(host="router.invalid", password="dummy")
        c.stok = "token"
        with patch.object(c, "_encrypted_post", return_value={"success": True}) as post:
            c.logout()
        post.assert_called_once_with("/admin/system?form=logout", {})
        self.assertFalse(c.stok)

    def test_wait_only_for_busy_admin(self):
        c = mesh.MeshCLIClient(host="router.invalid", password="dummy")
        busy = mesh.TPLinkAPIError("busy", error_code="user conflict")
        with patch.object(mesh.time, "sleep") as wait, patch.object(mesh.ArcherAX72Client, "login", side_effect=[busy, None]):
            c.login()
            wait.assert_called_once_with(18)
        with patch.object(mesh.ArcherAX72Client, "login", side_effect=mesh.TPLinkAPIError("rejected")) as login:
            with self.assertRaises(mesh.TPLinkAPIError):
                c.login()
            login.assert_called_once()

    def test_incomplete_read_aborts_export(self):
        client = Mock()
        client.request.return_value = {"success": False}
        with self.assertRaises(mesh.TPLinkAPIError):
            mesh._extract_live_state(client)

    def test_rejected_write_aborts(self):
        c = mesh.MeshCLIClient(host="router.invalid", password="dummy")
        with patch.object(mesh.ArcherAX72Client, "request", return_value={"success": False}):
            with self.assertRaises(mesh.TPLinkAPIError):
                c.write("/example", {})

    def test_no_unsupported_or_destructive_drift(self):
        for section in ("lan", "qos", "access_control", "wan"):
            with self.assertRaises(SystemExit):
                mesh._check_restore({}, {}, {section: ["change"]}, ("dhcp",))
        with self.assertRaises(SystemExit):
            mesh._check_restore({"dhcp": {"reservations": []}},
                {"dhcp": {"reservations": [{"mac": "00-00-5E-00-53-04"}]}}, {"dhcp": ["change"]}, ("dhcp",))

    def test_keyless_reservation_update(self):
        client = Mock()
        old = {"ip": "192.0.2.200", "mac": "00-00-5E-00-53-04"}
        new = dict(old, ip="192.0.2.4")
        mesh._update_reservation(client, "", new, old)
        path, key, after, before = client.update.call_args.args
        self.assertEqual(path, "/admin/dhcps?form=reservation")
        self.assertEqual(len(key), 21)
        self.assertEqual(after, dict(new, key=key))
        self.assertEqual(before, dict(old, key=key))
        self.assertNotIn("key", old)
        mesh._update_reservation(client, "server-key", new, old)
        client.update.assert_called_with(path, "server-key", new, old)

    def test_redaction(self):
        lines = mesh.compute_diff({"ssid": "private", "nodes": [{"mac": "private"}],
            "new": {"password": "private"}}, {"ssid": "old", "nodes": []})
        self.assertNotIn("private", str(lines))
        self.assertEqual(len(lines), 3)

    def test_reservation_placeholders_survive_reordering_and_round_trip(self):
        reservations = [
            {"ip": f"192.0.2.{i}", "mac": f"00-00-5E-00-53-{i:02X}",
             "hostname": "dns" if i == 10 else "EX1500"}
            for i in (2, 3, 4, 10)
        ]
        live = {
            "easymesh": {"nodes": []}, "dhcp": {"reservations": reservations},
            "wifi": {f"{network}_{band}": {"ssid": "", "psk_key": ""}
                     for network in ("main", "guest", "iot") for band in ("2g", "5g")},
            "wan": {"protocol": "dhcp", "pppoe_username": "", "pppoe_password": ""},
            "nat": {"virtual_servers": [], "port_triggering": []},
            "access_control": {"black_list": [], "white_list": []},
            "qos": {"priorities": []}, "satellites_desired_security": {"satellite_password": ""},
        }
        doc, env = mesh._parameterize_for_export(live, {})
        self.assertNotRegex(str(doc), mesh.MAC_LITERAL_PATTERN)
        self.assertEqual([r["mac"] for r in doc["dhcp"]["reservations"]], [
            "${TPLINK_MAC_DHCP_EX1500_192_0_2_2}",
            "${TPLINK_MAC_DHCP_EX1500_192_0_2_3}",
            "${TPLINK_MAC_DHCP_EX1500_192_0_2_4}",
            "${TPLINK_MAC_DHCP_DNS}",
        ])
        self.assertEqual(mesh.substitute_vars(doc, env), (live, []))
        reservations.reverse()
        reordered, updated_env = mesh._parameterize_for_export(live, env)
        self.assertEqual(updated_env, env)
        live["easymesh"]["nodes"] = [{"name": "sat", "role": "satellite_router",
            "mac": "02-00-5E-00-53-04", "ip": "192.0.2.199"}]
        self.assertEqual(mesh._parameterize_for_export(live, {})[0]["easymesh"]["nodes"][0]["ip"], "192.0.2.199")
        next(r for r in reservations if r["ip"] == "192.0.2.4")["enable"] = True
        self.assertEqual(mesh._parameterize_for_export(live, {})[0]["easymesh"]["nodes"][0]["ip"], "192.0.2.4")
        live["easymesh"]["nodes"] = []
        next(r for r in reservations if r["ip"] == "192.0.2.4").pop("enable")
        self.assertEqual(mesh.substitute_vars(reordered, env), (live, []))
