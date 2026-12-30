from contextlib import redirect_stderr, redirect_stdout
import importlib.util
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class AdGuardRender(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        spec = importlib.util.spec_from_file_location("render", "srv2/scripts/render-adguard-config.py")
        self.render = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.render)
        self.render.ENV_FILE = Path(directory.name) / ".env"
        self.render.OUTPUT_FILE = Path(directory.name) / "AdGuardHome.yaml"

    def render_config(self, lan, tail):
        self.render.ENV_FILE.write_text(
            f"DOMAIN=example.org\nADGUARD_ADMIN_PASSWORD=fixture\nLAN_IPV4={lan}\nTAILSCALE_IPV4={tail}\n"
        )
        with patch.object(self.render, "hash_password", return_value="fixture"), \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            return self.render.main()

    def test_wired_and_tailnet_answers(self):
        self.assertEqual(self.render_config("192.0.2.10", "100.64.0.10"), 0)
        config = self.render.OUTPUT_FILE.read_text()
        self.assertNotIn("__ADGUARD_", config)
        for name in ("dns-br", "adguard-br", "grafana-br"):
            self.assertIn(f"{name}.example.org^$client=192.0.2.0/24|127.0.0.0/8,dnstype=A,dnsrewrite=NOERROR;A;192.0.2.10", config)
            self.assertIn(f"{name}.example.org^$client=100.64.0.0/10|172.16.0.0/12,dnstype=A,dnsrewrite=NOERROR;A;100.64.0.10", config)
        self.assertEqual(self.render.OUTPUT_FILE.stat().st_mode & 0o777, 0o600)

    def test_unconfigured_tailnet_uses_wired_ip(self):
        for tail in ("", "127.0.0.1"):
            with self.subTest(tail=tail):
                self.assertEqual(self.render_config("192.0.2.11", tail), 0)
                self.assertEqual(self.render.OUTPUT_FILE.read_text().count("NOERROR;A;192.0.2.11"), 6)
                self.render.OUTPUT_FILE.unlink()

    def test_invalid_settings_leave_no_output(self):
        for lan in ("", "invalid", "::1", "192.0.2.0", "192.0.2.255", "127.0.0.1"):
            with self.subTest(lan=lan):
                self.assertEqual(self.render_config(lan, ""), 1)
                self.assertFalse(self.render.OUTPUT_FILE.exists())
