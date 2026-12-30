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


class SatelliteAddress(unittest.TestCase):
    def setUp(self):
        self.node = {"ip": "192.0.2.247", "mac": "02-00-5E-00-53-04", "name": "Node",
                     "role": "satellite_router", "status": "connected", "link_speed_wire": 1024000}
        self.lease = {"ipaddr": "192.0.2.4", "macaddr": "00-00-5E-00-53-04", "leasetime": "2:0:0"}
        self.reservation = {"ip": "192.0.2.4", "mac": "00:00:5e:00:53:04", "enable": "on"}
        hosts = patch.object(exporter, "SATELLITE_HOSTS", ["192.0.2.4"])
        hosts.start()
        self.addCleanup(hosts.stop)

    def test_confirmed_timed_lease(self):
        self.assertEqual(exporter._monitoring_ip(self.node, [self.node], [self.lease], [self.reservation]),
                         self.lease["ipaddr"])

    def test_confirmed_override_records_mismatch_and_probes_only_new_ip(self):
        self.lease["leasetime"] = "Permanent"
        with patch.object(exporter, "CLIENT") as client, \
                patch.object(exporter, "STATE", exporter.ExporterState()), \
                patch.object(exporter, "_required_read") as read, \
                patch.object(exporter.EX1500SatelliteClient, "probe_posture") as probe:
            read.side_effect = [{}, [], {}, {}, [self.node], [self.lease], [self.reservation], {}, {}, {}]
            client.upnp_wan_counters.return_value = {}
            probe.return_value = {"model": "EX1500", "http_up": True, "ssh_open": False,
                                  "telnet_open": False, "password_initialized": None}
            exporter.collect_once()
            metrics = exporter.STATE.metrics_bytes.decode()
            self.assertIn('tplink_mesh_node_topology_ip_mismatch{ip="192.0.2.4",reported_ip="192.0.2.247"} 1.0', metrics)
            self.assertIn('tplink_mesh_node_backhaul_speed_mbps{ip="192.0.2.4"', metrics)
            self.assertEqual(metrics.count("192.0.2.247"), 1)
            self.assertEqual(exporter.STATE.satellite_ips, {"192.0.2.4"})
            probe.assert_called_once_with("192.0.2.4", timeout=2.0)

    def test_incomplete_or_ambiguous_evidence_keeps_reported_ip(self):
        n, l, r = self.node, self.lease, self.reservation
        other = "00-00-5E-00-53-05"
        for nodes, leases, reservations in [
            ([n], [], [r]), ([n], [l], []),
            ([n], [l], [dict(r, enable="off")]),
            ([n], [dict(l, leasetime="0:00:00")], [r]),
            ([n], [dict(l, leasetime="unknown")], [r]),
            ([n], [dict(l, macaddr=other)], [r]),
            ([n], [l], [dict(r, mac=n["mac"])]),
            ([n], [l, dict(l, ipaddr="192.0.2.5")], [r]),
            ([n], [l, dict(l, macaddr=other)], [r]),
            ([n], [l], [r, dict(r, mac=other)]),
            ([n], [l], [r, dict(r, ip="192.0.2.5")]),
            ([n, dict(n, ip=r["ip"], mac=other)], [l], [r]),
            ([n, dict(n, ip="192.0.2.5")], [l], [r]),
            ([dict(n, role="main_router")], [l], [r]),
            ([n], [dict(l, ipaddr="192.0.2.5")], [dict(r, ip="192.0.2.5")]),
        ]:
            with self.subTest(nodes=nodes, leases=leases, reservations=reservations):
                self.assertEqual(exporter._monitoring_ip(nodes[0], nodes, leases, reservations), n["ip"])
