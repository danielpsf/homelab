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

    def test_redaction(self):
        lines = mesh.compute_diff({"ssid": "private", "nodes": [{"mac": "private"}],
            "new": {"password": "private"}}, {"ssid": "old", "nodes": []})
        self.assertNotIn("private", str(lines))
        self.assertEqual(len(lines), 3)
