from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from scripts import vault


class Vault(unittest.TestCase):
    def test_private_restore_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            files = {".env": "KEY=fixture\n"}
            vault.restore("srv2", p, files)
            self.assertEqual(vault.local("srv2", p), files)
            self.assertEqual((p/".env").stat().st_mode & 0o777, 0o600)
            with self.assertRaises(SystemExit):
                vault.restore("srv2", p, {".env": "replacement"})
            self.assertEqual(vault.local("srv2", p), files)

    def test_no_unexpected_paths(self):
        with self.assertRaises(SystemExit):
            vault.validate("srv2", {"../.env": "example"})

    def test_no_overwriting_vault(self):
        response = b'[{"type":2,"name":"Homelab / srv2 / v1","notes":"{\\".env\\":\\"original\\"}"}]'
        with patch.object(vault, "bw", return_value=response) as cmd:
            self.assertEqual(vault.get_note("srv2", {".env":"changed"}), {".env":"original"})
            cmd.assert_called_once()

    def test_no_ambiguous_notes(self):
        with patch.object(vault, "bw", return_value=b'[{"name":"Homelab / mesh / v1"},{"name":"Homelab / mesh / v1"}]'):
            with self.assertRaises(SystemExit):
                vault.get_note("mesh")
