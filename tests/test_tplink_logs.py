import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "srv2/apps/tplink-exporter"))
import exporter


NOW = int(datetime(2026, 12, 29, 12, 15, 7, tzinfo=timezone.utc).timestamp()) * 10**9


def entry(timestamp, content):
    return {"type": "NAT", "level": "INFO", "time": timestamp, "content": content}


class RouterLogs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cursor = Path(tmp.name) / "cursor.json"
        self.start_patch(patch.object(exporter, "STATE", exporter.ExporterState()))
        self.start_patch(patch.object(exporter, "DEDUPER", exporter.SyslogDeduper(self.cursor)))
        self.start_patch(patch.object(exporter, "TZ_OFFSET_SECONDS", -3 * 3600))
        self.start_patch(patch.object(exporter.time, "time_ns", return_value=NOW))
        self.logs = self.start_patch(patch.object(exporter.CLIENT, "syslog_entries"))
        self.push = self.start_patch(patch.object(exporter, "_push_loki", return_value=True))

    def start_patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def test_old_boot_and_future_entries_fit_active_loki_stream(self):
        self.logs.return_value = [
            entry("2026-12-29 09:45:07", "clock ahead"),
            entry("2026-12-29 09:14:30", "recent"),
            entry("2026-12-29 09:14:30", "same second"),
            entry("2026-12-29 03:04:30", "delayed"),
            entry("2026-11-19 00:03:21", "boot"),
        ]
        exporter.push_controller_syslogs()
        values = self.push.call_args.args[0][0]["values"]
        timestamps = [int(ts) for ts, _ in values]
        self.assertEqual(len(timestamps), 5)
        self.assertEqual(timestamps, sorted(set(timestamps)))
        self.assertGreater(min(timestamps), NOW - 3600 * 10**9)
        self.assertLessEqual(max(timestamps), NOW)
        self.assertIn([str(NOW - 37 * 10**9), "same second"], values)
        for i in (0, 3, 4):
            item = self.logs.return_value[i]
            self.assertIn(f"[router_time={item['time']}] {item['content']}", [v[1] for v in values])

    def test_same_second_ties_never_advance_past_poll_time(self):
        self.logs.return_value = [entry("2026-12-29 09:15:07", m) for m in ("new", "old")]
        exporter.push_controller_syslogs()
        self.assertEqual(self.push.call_args.args[0][0]["values"],
                         [[str(NOW - 1), "old"], [str(NOW), "new"]])

    def test_no_duplicate_rows_within_poll_or_after_restart(self):
        row = entry("1970-01-01 00:00:00", "boot")
        self.logs.return_value = [row, row.copy()]
        exporter.push_controller_syslogs()
        self.assertEqual(len(self.push.call_args.args[0][0]["values"]), 1)
        exporter.DEDUPER = exporter.SyslogDeduper(self.cursor)
        exporter.push_controller_syslogs()
        self.push.assert_called_once()
        self.assertEqual(exporter.STATE.syslog_pushed_counts[("archer-ax72-pro", "INFO")], 1)

    def test_failed_batch_retried_only_until_acknowledged(self):
        self.logs.return_value = [entry("unparseable", "retry")]
        self.push.side_effect = [OSError("unavailable"), False, True]
        for _ in range(2):
            exporter.push_controller_syslogs()
            self.assertFalse(self.cursor.exists())
            self.assertFalse(exporter.STATE.syslog_pushed_counts)
        exporter.push_controller_syslogs()
        self.assertTrue(self.cursor.exists())
        exporter.push_controller_syslogs()
        self.assertEqual(self.push.call_count, 3)


class ScrapeStatus(unittest.TestCase):
    def test_incomplete_or_busy_scrape(self):
        for responses, busy in [
            ([{"success": True, "data": {}}], False),
            ([{"success": True, "data": {"cpu_usage": 0.1}}, {"success": False}], False),
            ([exporter.TPLinkAPIError("busy", error_code="user conflict")], True),
        ]:
            with patch.object(exporter, "CLIENT") as client, patch.object(exporter, "SATELLITE_HOSTS", []), patch.object(exporter, "STATE", exporter.ExporterState()):
                client.request.side_effect = responses
                client.upnp_wan_counters.return_value = {}
                exporter.collect_once()
                metrics = exporter.STATE.metrics_bytes.decode()
                self.assertIn('tplink_exporter_scrape_success{target="controller"} 0.0', metrics)
                self.assertNotIn('tplink_controller_cpu_percent', metrics)
                self.assertEqual('tplink_controller_up{' in metrics, not busy)
                client.logout.assert_called_once()
