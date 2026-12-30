import argparse
import importlib.machinery
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("workflow", "scripts/tplink-mesh")
w = types.ModuleType("workflow")
w.__file__ = loader.path
loader.exec_module(w)


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.args = argparse.Namespace(location="Garage", name=None)
        self.mesh = {"config": "initial"}
        self.pi = {".env": "TPLINK_SATELLITE_HOSTS=fixture\n"}
        self.enterContext(patch.object(w, "STATE", Path(tmp.name) / "checkpoint"))
        self.enterContext(patch.object(w, "PREVIEW", Path(tmp.name) / "preview"))
        w.PREVIEW.write_text('{"target": ["Garage", null], "plan_id": "approved"}')
        self.enterContext(patch.dict(os.environ, {"BW_SESSION": "dummy", "TPLINK_ROUTER_PASSWORD": "fixture"}))
        self.enterContext(patch.object(w.vault, "bw"))
        self.enterContext(patch.object(w.vault, "local", return_value=self.mesh))
        self.enterContext(patch.object(w, "read_pi", return_value=self.pi))
        self.enterContext(patch.object(w, "note", side_effect=lambda s: ({}, self.mesh if s == "mesh" else self.pi)))
        self.run_step = self.enterContext(patch.object(w, "run"))
        self.child = self.enterContext(patch.object(w.subprocess, "run"))

    def test_pending_renewal_resumes_without_second_controller_write(self):
        self.run_step.side_effect = [None, None, None, SystemExit("pending"), None, None]
        with self.assertRaises(SystemExit):
            w.onboard(self.args)
        self.assertTrue(w.STATE.exists())
        self.assertEqual(w.STATE.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(SystemExit):
            w.onboard(argparse.Namespace(location="Office", name=None))
        w.onboard(self.args)
        self.assertFalse(w.STATE.exists())
        self.assertEqual([c.args[1] for c in self.run_step.call_args_list],
                         ["onboard", "--file", "onboard", "verify", "verify", "--file"])
        self.assertIn("approved", self.run_step.call_args_list[0].args)
        self.assertIn("approved", self.run_step.call_args_list[2].args)
        self.assertNotIn("BW_SESSION", w.clean())
        self.assertNotIn("TPLINK_ROUTER_PASSWORD", w.clean())

    def test_wrong_or_missing_preview(self):
        with self.assertRaises(SystemExit):
            w.onboard(argparse.Namespace(location="Office", name=None))
        w.PREVIEW.unlink()
        with self.assertRaises(SystemExit):
            w.onboard(self.args)
        self.run_step.assert_not_called()

    def test_preflight_drift(self):
        with patch.object(w, "read_pi", return_value={".env": "changed"}):
            with self.assertRaises(SystemExit):
                w.onboard(self.args)
        self.assertEqual(self.run_step.call_count, 2)
        self.assertTrue(all("--yes" not in c.args for c in self.run_step.call_args_list))
        self.assertFalse(w.STATE.exists())

    def test_concurrent_vault_change_preserved(self):
        with self.assertRaises(SystemExit):
            w.publish("srv2", {".env": "different"}, "mismatch")
        self.assertNotIn("edit", [c.args[0] for c in w.vault.bw.call_args_list])
