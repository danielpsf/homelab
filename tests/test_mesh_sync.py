import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml
from scripts import mesh_sync as sync


class MeshSync(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(temp.name)
        sync.TARGETS.parent.mkdir(parents=True)
        self.env = "OTHER=untouched\nTPLINK_SATELLITE_HOSTS=10.1.1.2\n"
        self.targets = """- targets:
    - 10.1.1.2;Original;local;mesh;icmp
    - 192.0.2.100;External;anycast;wan;icmp
"""
        sync.TARGETS.write_text(self.targets)
        sync.ENV.write_text(self.env)
        sync.ENV.chmod(0o600)
        self.doc = {
            "controller": {"host": "10.1.1.1"},
            "lan": {"ip": "10.1.1.1", "netmask": "255.255.255.0"},
            "easymesh": {"nodes": [
                {"ip": "10.1.1.1", "name": "Gateway", "role": "main_router"},
                {"ip": "10.1.1.3", "name": "New", "role": "satellite_router"},
                {"ip": "10.1.1.2", "name": "Existing", "role": "satellite_router"},
            ]},
            "dhcp": {"reservations": [{"ip": f"10.1.1.{i}", "enable": True} for i in (2, 3)]},
        }
        self.desired = sync.inventory(self.doc)
        self.discovery = patch.object(sync, "check_discovery", return_value=0o600)
        self.discovery.start()
        self.addCleanup(self.discovery.stop)

    def test_plan_idempotent_preserves_existing(self):
        targets, env, value = sync.plan(self.targets, self.env, self.desired)
        self.assertEqual(value, "10.1.1.2,10.1.1.3")
        self.assertIn("OTHER=untouched", env)
        self.assertEqual(yaml.safe_load(targets)[0]["targets"],
                         [self.desired["10.1.1.1"], self.desired["10.1.1.3"]])
        self.assertEqual(sync.plan(self.targets, env, self.desired, targets), (targets, env, value))

    def test_mixed_private_targets_deduplicate_and_preserve(self):
        existing = yaml.safe_dump([{"targets": [self.desired["10.1.1.2"], "10.1.1.1;Mesh 1;local;lan;icmp"]}])
        private, _, _ = sync.plan(self.targets, self.env, self.desired, existing)
        self.assertNotIn("10.1.1.2", private)
        self.assertIn("Mesh 1", private)
        self.assertIn("10.1.1.3", private)

    def test_discovery_must_be_active(self):
        self.discovery.stop()
        config = "scrape_configs: [{job_name: ping, file_sd_configs: [{files: [pinghosts.yaml]}]}]"
        with patch.object(sync, "run", side_effect=["127.0.0.1:8428", config]):
            with self.assertRaises(ValueError):
                sync.sync(self.desired, True)
        self.assertFalse(sync.PRIVATE.exists())
        self.assertEqual(sync.ENV.read_text(), self.env)
        with patch.object(sync, "run", side_effect=["127.0.0.1:8428",
                config.replace("pinghosts.yaml", "pinghosts.yaml, mesh-*.yaml"), "", "123"]):
            with patch.object(Path, "read_text", return_value="Uid: 0 0 0 0\nGid: 0 0 0 0"):
                self.assertIn(sync.check_discovery(), (0o600, 0o640))

    @patch.object(sync, "verify", side_effect=RuntimeError)
    @patch.object(sync, "recreate")
    @patch.object(sync, "run", return_value="10.1.1.2")
    def test_existing_private_file_rollback(self, run, recreate, verify):
        original = yaml.safe_dump([{"targets": [self.desired["10.1.1.1"]]}])
        sync.PRIVATE.write_text(original)
        sync.PRIVATE.chmod(0o600)
        with self.assertRaises(RuntimeError):
            sync.sync(self.desired, True)
        self.assertEqual(sync.PRIVATE.read_text(), original)
        self.assertEqual(sync.PRIVATE.stat().st_mode & 0o777, 0o600)

    def test_reject_invalid_inventory(self):
        for field, value in (("ip", "10.1.1.2"), ("ip", "192.0.2.101"),
                             ("name", "one;two"), ("ip", "10.1.1.8")):
            with self.subTest(field=field, value=value):
                with patch.dict(self.doc["easymesh"]["nodes"][1], {field: value}):
                    with self.assertRaises(ValueError):
                        sync.inventory(self.doc)

    def test_refuse_stale_or_duplicate_targets(self):
        for targets, env in ((self.targets, self.env * 2), (self.targets * 2, self.env),
                             (self.targets, self.env.replace("10.1.1.2", "10.1.1.9"))):
            with self.assertRaises(ValueError):
                sync.plan(targets, env, self.desired)

    @patch.object(sync, "run", return_value="10.1.1.2")
    def test_dry_run(self, run):
        sync.sync(self.desired, False)
        self.assertEqual(sync.TARGETS.read_text(), self.targets)
        self.assertEqual(sync.ENV.read_text(), self.env)
        run.assert_called_once_with("docker", "exec", "tplink-exporter", "printenv", sync.KEY)

    @patch.object(sync, "verify")
    @patch.object(sync, "recreate")
    @patch.object(sync, "run", return_value="10.1.1.2")
    def test_only_recreate_on_drift(self, run, recreate, verify):
        sync.sync(self.desired, True)
        run.return_value = "10.1.1.2,10.1.1.3"
        sync.sync(self.desired, True)
        recreate.assert_called_once_with()
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(sync.TARGETS.read_text(), self.targets)
        self.assertEqual(sync.PRIVATE.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("10.1.1.2", sync.PRIVATE.read_text())
        self.assertEqual(sync.ENV.stat().st_mode & 0o777, 0o600)

    @patch.object(sync, "verify", side_effect=RuntimeError)
    @patch.object(sync, "recreate")
    @patch.object(sync, "run", return_value="10.1.1.2")
    def test_rollback(self, run, recreate, verify):
        with self.assertRaises(RuntimeError):
            sync.sync(self.desired, True)
        self.assertEqual(sync.TARGETS.read_text(), self.targets)
        self.assertEqual(sync.ENV.read_text(), self.env)
        self.assertEqual(recreate.call_count, 2)
        self.assertFalse(sync.PRIVATE.exists())

    def test_probe_success_requires_every_mesh_node(self):
        import json
        rows = [{"metric": {"instance": ip}, "value": [1, "1"]} for ip in self.desired]
        for expected in (True, False):
            payload = json.dumps({"data": {"result": rows}})
            with patch.object(sync, "run", side_effect=["127.0.0.1:8428", payload]):
                self.assertEqual(sync.probes_ready(self.desired), expected)
            rows[-1]["value"][1] = "0"

    def test_root_group_access_only_for_private_targets(self):
        with patch.object(sync, "run") as run:
            sync.atomic(sync.PRIVATE, "[]", 0o640)
            self.assertEqual(sync.PRIVATE.stat().st_mode & 0o777, 0o640)
            self.assertEqual(run.call_args.args[:4], ("sudo", "-n", "chgrp", "0"))
            sync.atomic(sync.ENV, "private", 0o600)
            run.assert_called_once()

    def test_metrics_must_match(self):
        metrics = 'tplink_exporter_scrape_success{target="controller"} 1.0\n'
        metrics += "".join(f'tplink_mesh_node_up{{ip="{ip}",role="mesh"}} 1.0\n' for ip in self.desired)
        self.assertTrue(sync.healthy(metrics, self.desired))
        self.assertFalse(sync.healthy(metrics.replace(' 1.0', ' 0.0', 1), self.desired))
        self.assertFalse(sync.healthy(metrics.replace('10.1.1.2', '10.1.1.8'), self.desired))
