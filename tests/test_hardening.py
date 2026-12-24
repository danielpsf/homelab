from pathlib import Path
import unittest
class Hardening(unittest.TestCase):
 def test_local_agent(self):
  c=Path("srv1/docker-compose.yml").read_text()
  self.assertIn('"127.0.0.1:1514:1514"',c)
  self.assertNotIn(':1515"',c)
  self.assertIn('<disabled>yes</disabled>',Path("srv1/files/wazuh/ossec.conf").read_text().split('<auth>')[1].split('</auth>')[0])
 def test_private_users(self):
  self.assertFalse(Path("srv1/files/wazuh/indexer/internal_users.yml").exists())
  self.assertIn('./secrets/internal_users.yml:',Path("srv1/docker-compose.yml").read_text())
