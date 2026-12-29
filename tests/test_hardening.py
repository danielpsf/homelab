from pathlib import Path
import re
import unittest


class Hardening(unittest.TestCase):
    def test_local_agent(self):
        c = Path("srv1/docker-compose.yml").read_text()
        self.assertIn('"127.0.0.1:1514:1514"', c)
        self.assertNotIn(':1515"', c)
        self.assertIn(
            "<disabled>yes</disabled>",
            Path("srv1/files/wazuh/ossec.conf").read_text().split("<auth>")[1].split("</auth>")[0],
        )

    def test_private_users(self):
        self.assertFalse(Path("srv1/files/wazuh/indexer/internal_users.yml").exists())
        self.assertIn("./secrets/internal_users.yml:", Path("srv1/docker-compose.yml").read_text())

    def test_srv2_loki_and_tplink_exporter(self):
        c = Path("srv2/docker-compose.yml").read_text()
        self.assertIn('"127.0.0.1:3100:3100/tcp"', c)
        exporter_block = c.split("\n  tplink-exporter:\n", 1)[1]
        self.assertNotIn("ports:", exporter_block)
        self.assertIn("no-new-privileges:true", exporter_block)
        self.assertIn("- ALL", exporter_block)

    def test_easymesh_iac_no_secrets_or_macs(self):
        iac_path = Path("srv2/network/easymesh.example.yaml")
        self.assertTrue(iac_path.is_file())
        txt = iac_path.read_text()
        self.assertIsNone(re.search(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b", txt))
        self.assertNotIn("psk_key: '", txt)
        for line in txt.splitlines():
            stripped = line.strip()
            for key in ("psk_key:", "pppoe_password:", "pppoe_username:", "satellite_password:", "ssid:"):
                if stripped.startswith(key):
                    val = stripped.split(":", 1)[1].strip().strip("'\"")
                    if val:
                        self.assertRegex(val, r"^\$\{[A-Z0-9_]+\}$")
