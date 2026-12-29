import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SKILL_SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SKILL_SCRIPTS))

import tplink_core as core
import tplink_mesh as mesh

# Synthetic 512-bit value for encoding lengths only.
TEST_MODULUS = "EF" * 64


class TestTPLinkCore(unittest.TestCase):
    def test_aes128_cbc_matches_openssl(self) -> None:
        key = b"1234567890123456"
        iv = b"6543210987654321"
        msg = b"password=abcdef&operation=login&x=1"
        ct = core.aes128_cbc_encrypt_b64(msg, key, iv)
        expected = subprocess.check_output(
            ["openssl", "enc", "-aes-128-cbc", "-base64", "-A", "-K", key.hex(), "-iv", iv.hex()],
            input=msg,
        ).decode("ascii").strip()
        self.assertEqual(ct, expected)
        self.assertEqual(core.aes128_cbc_decrypt_b64(ct, key, iv), msg)

    def test_rsa_pkcs1_v15_and_oaep_chunking(self) -> None:
        mod_hex = TEST_MODULUS
        exp_hex = "010001"
        ct_v15 = core.rsa_pkcs1_v15_hex(b"secret", mod_hex, exp_hex)
        self.assertEqual(len(ct_v15), len(mod_hex))
        ct_oaep = core.node_rsa_oaep_sha1_hex("k=1234567890123456&i=1234567890123456&h=" + "a" * 13, mod_hex, exp_hex)
        # 53 bytes / 22 max OAEP-SHA1 bytes on 512-bit key => 3 balanced blocks * 128 hex chars.
        self.assertEqual(len(ct_oaep), 3 * 128)
        ct_raw = core.rsa_nopadding_hex("h=abc&s=123", mod_hex, exp_hex)
        self.assertEqual(len(ct_raw), len(mod_hex))

    def test_parse_gdpr_parm_and_dm_frames(self) -> None:
        parm = core.parse_gdpr_parm('var adminSetting=0;\nvar userSetting=0;\nvar nn="ABCD";\nvar seq="99";\n$.ret=0;')
        self.assertEqual(parm["adminSetting"], "0")
        self.assertEqual(parm["nn"], "ABCD")
        self.assertEqual(parm["seq"], "99")
        frames = core.parse_dm_frames("[1,0,0,0,0,0]0\nname=example-node\n[error]0\n")
        self.assertEqual(frames[0]["name"], "example-node")
        with self.assertRaises(core.TPLinkAPIError):
            core.parse_dm_frames("[error]71017\n")

    def test_easymesh_mac_matches_virtual_bit(self) -> None:
        self.assertTrue(core.easymesh_mac_matches("00-00-5E-00-53-01", "02-00-5E-00-53-01"))
        self.assertTrue(core.easymesh_mac_matches("00:00:5e:00:53:ab", "02-00-5E-00-53-AB"))
        self.assertFalse(core.easymesh_mac_matches("00-00-5E-00-53-01", "00-00-5E-00-53-AB"))

    def test_auth_lockout_circuit_breaker_never_retries(self) -> None:
        client = core.ArcherAX72Client("192.0.2.1", "wrong")
        calls: list[str] = []

        def fake_raw_post(path: str, body: str) -> dict:
            calls.append(path)
            if "form=keys" in path:
                return {"success": True, "data": {"password": [TEST_MODULUS, "010001"]}}
            if "form=auth" in path:
                return {"success": True, "data": {"key": [TEST_MODULUS, "010001"], "seq": 100}}
            return {"success": False, "errorcode": "login failed", "data": {"failureCount": 1, "attemptsAllowed": 6}}

        with patch.object(client, "_raw_post", side_effect=fake_raw_post):
            with self.assertRaises(core.AuthLockoutError):
                client.login()
            count_after_first = len(calls)
            with self.assertRaises(core.AuthLockoutError):
                client.login()
            self.assertEqual(len(calls), count_after_first)

    def test_syslog_deduper_and_timestamp_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deduper = core.SyslogDeduper(pathlib.Path(tmp) / "cursor.json", max_entries=2)
            e1 = {"time": "2026-12-29 03:04:38", "type": "NAT", "level": "INFO", "content": "a"}
            e2 = {"time": "2026-12-29 03:04:39", "type": "NAT", "level": "INFO", "content": "b"}
            self.assertEqual(len(deduper.filter_new([e1, e2])), 2)
            deduper.mark_sent([e1])
            deduper_reloaded = core.SyslogDeduper(pathlib.Path(tmp) / "cursor.json", max_entries=2)
            self.assertEqual(deduper_reloaded.filter_new([e1, e2]), [e2])

        now_ns = 1_798_545_600 * 1_000_000_000
        ts_old, clamped_old = core.format_loki_timestamp_ns("1970-01-01 08:00:34", now_ns=now_ns)
        self.assertTrue(clamped_old)
        self.assertEqual(ts_old, now_ns)
        ts_fresh, clamped_fresh = core.format_loki_timestamp_ns("2026-12-29 08:00:00", now_ns=now_ns)
        self.assertFalse(clamped_fresh)
        self.assertLessEqual(abs(ts_fresh - now_ns), 24 * 3600 * 1_000_000_000)

    def test_iac_substitution_leak_detection_and_diff(self) -> None:
        clean_doc = {
            "controller": {"host": "192.0.2.1"},
            "system": {"led_enabled": True},
            "easymesh": {"enabled": True, "nodes": [{"name": "Node A", "mac": "${TPLINK_MAC_A}"}]},
            "lan": {"ip": "192.0.2.1"},
            "dhcp": {"reservations": [{"hostname": "example-host", "ip": "192.0.2.10", "mac": "${TPLINK_MAC_HOST}"}]},
            "wifi": {"main_2g": {"ssid": "${TPLINK_SSID}", "psk_key": "${TPLINK_PSK}"}},
        }
        self.assertEqual(mesh.validate_iac_doc(clean_doc), [])
        self.assertEqual(
            mesh.validate_iac_doc(clean_doc, {"TPLINK_MAC_A": "00-00-5E-00-53-02", "TPLINK_MAC_HOST": "00-00-5E-00-53-03", "TPLINK_SSID": "Net", "TPLINK_PSK": "pw"}),
            [],
        )
        dirty_doc = {
            "controller": {"host": "192.0.2.1"},
            "system": {},
            "easymesh": {},
            "lan": {},
            "dhcp": {"reservations": [{"ip": "192.0.2.2", "mac": "00-00-5E-00-53-01"}]},
            "wifi": {"main_2g": {"ssid": "MyHomeWifi", "psk_key": "plaintext123"}},
        }
        errs = mesh.validate_iac_doc(dirty_doc)
        self.assertTrue(any("MAC" in e for e in errs))
        self.assertTrue(any("SSID" in e for e in errs))
        self.assertTrue(any("secret" in e for e in errs))

        diff_lines = mesh.compute_diff({"led_enabled": False, "psk_key": "new"}, {"led_enabled": True, "psk_key": "old"})
        self.assertIn("~ led_enabled: True -> False", diff_lines)
        self.assertIn("~ psk_key: *** -> ***", diff_lines)
        self.assertEqual(mesh.compute_diff({"a": 1}, {"a": 1}), [])


if __name__ == "__main__":
    unittest.main()
