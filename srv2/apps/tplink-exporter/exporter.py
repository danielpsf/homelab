#!/usr/bin/env python3
from __future__ import annotations

import http.server
import json
import os
import pathlib
import re
import socket
import sys
import threading
import time
import urllib.request
from collections import defaultdict
from typing import Any

APP_DIR = pathlib.Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from tplink_core import (
    ArcherAX72Client,
    AuthLockoutError,
    TPLinkAPIError,
    EX1500SatelliteClient,
    SyslogDeduper,
    easymesh_mac_matches,
    format_loki_timestamp_ns,
    normalize_mac,
    syslog_entry_hash,
)

ROUTER_HOST = os.environ.get("TPLINK_ROUTER_HOST", "192.168.0.1")
ROUTER_PASSWORD = os.environ.get("TPLINK_ROUTER_PASSWORD", "")
SATELLITE_HOSTS = [h.strip() for h in os.environ.get("TPLINK_SATELLITE_HOSTS", "").split(",") if h.strip()]
LOKI_PUSH_URL = os.environ.get("LOKI_PUSH_URL", "http://loki:3100/loki/api/v1/push")
STATE_DIR = pathlib.Path(os.environ.get("STATE_DIR", "/state"))
LISTEN_PORT = int(os.environ.get("EXPORTER_PORT", "9721"))
UDP_SYSLOG_PORT = int(os.environ.get("UDP_SYSLOG_PORT", "5140"))
SCRAPE_INTERVAL = float(os.environ.get("SCRAPE_INTERVAL_SECONDS", "30"))
SYSLOG_INTERVAL = float(os.environ.get("SYSLOG_INTERVAL_SECONDS", "60"))
TZ_OFFSET_SECONDS = int(os.environ.get("TZ_OFFSET_SECONDS", str(-3 * 3600)))


def _esc(val: Any) -> str:
    return str(val).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt_labels(labels: dict[str, Any]) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in sorted(labels.items())) + "}"


def _num(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _is_on(val: Any) -> float:
    return 1.0 if str(val).lower() in ("on", "true", "1", "yes", "connected", "up") else 0.0


class MetricBuilder:
    def __init__(self) -> None:
        self._families: dict[str, tuple[str, list[str]]] = {}

    def add(self, name: str, value: float, labels: dict[str, Any] | None = None, mtype: str = "gauge") -> None:
        lbl = _fmt_labels(labels or {})
        family = self._families.setdefault(name, (mtype, []))
        family[1].append(f"{name}{lbl} {value}")

    def render(self) -> bytes:
        lines: list[str] = []
        for name, (mtype, samples) in self._families.items():
            lines.append(f"# TYPE {name} {mtype}")
            lines.extend(samples)
        return ("\n".join(lines) + "\n").encode("utf-8")


class ExporterState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.metrics_bytes = b"# TYPE tplink_controller_up gauge\ntplink_controller_up{ip=\"" + ROUTER_HOST.encode() + b"\"} 0\n"
        self.syslog_pushed_counts: dict[tuple[str, str], int] = defaultdict(int)
        self.syslog_last_push_ts: dict[str, float] = {}
        self.last_success = 0.0
        self.auth_locked_out = False
        self.satellite_ips: set[str] = set(SATELLITE_HOSTS)
        self.satellite_names: dict[str, str] = {}


STATE = ExporterState()
CLIENT = ArcherAX72Client(host=ROUTER_HOST, password=ROUTER_PASSWORD, timeout=8.0)
DEDUPER = SyslogDeduper(STATE_DIR / "syslog_cursor.json")


def _push_loki(streams: list[dict[str, Any]]) -> bool:
    if not streams or not LOKI_PUSH_URL:
        return True
    payload = json.dumps({"streams": streams}).encode("utf-8")
    req = urllib.request.Request(
        LOKI_PUSH_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        return resp.status in (200, 204)


def _required_read(path: str, op: str = "read") -> Any:
    resp = CLIENT.request(path, {"operation": op})
    data = resp.get("data")
    if not resp.get("success"):
        raise TPLinkAPIError(f"Failed read at {path}")
    if op == "load" and data == {}:
        return []
    table = op == "load" or path.endswith(("form=router", "get_mesh_device_list_all"))
    if not isinstance(data, list if table else dict) or (not data and op != "load"):
        raise TPLinkAPIError(f"Incomplete read at {path}")
    return data


def _monitoring_ip(node, nodes, leases, reservations) -> str:
    """Override stale topology only when DHCP, configuration and node identity agree."""
    reported = str(node.get("ip", ""))
    if node.get("role") != "satellite_router" or not SATELLITE_HOSTS or reported in SATELLITE_HOSTS:
        return reported
    mac = str(node.get("mac", ""))
    matches = [l for l in leases if easymesh_mac_matches(mac, str(l.get("macaddr", "")))]
    enabled = [r for r in reservations if _is_on(r.get("enable"))]
    reserved = [r for r in enabled if easymesh_mac_matches(mac, str(r.get("mac", "")))]
    if len(matches) != 1 or len(reserved) != 1:
        return reported
    lease, reservation = matches[0], reserved[0]
    remaining = str(lease.get("leasetime", "")).strip()
    if remaining.lower() != "permanent":
        if not re.fullmatch(r"\d+:[0-5]?\d:[0-5]?\d", remaining) or not any(map(int, remaining.split(":"))):
            return reported
    ip = lease.get("ipaddr")
    if not ip or ip == ROUTER_HOST or ip not in SATELLITE_HOSTS or ip != reservation.get("ip"):
        return reported
    # The mesh sets a virtual MAC bit. The two DHCP tables must agree exactly.
    if normalize_mac(lease["macaddr"]) != normalize_mac(reservation["mac"]):
        return reported
    if any(n is not node and (n.get("ip") == ip or easymesh_mac_matches(mac, str(n.get("mac", ""))))
           for n in nodes):
        return reported
    if sum(l.get("ipaddr") == ip for l in leases) != 1 or sum(r.get("ip") == ip for r in enabled) != 1:
        return reported
    return ip


def collect_once(read_logs: bool = False) -> None:
    t0 = time.monotonic()
    mb = MetricBuilder()
    controller_ok = 0.0
    busy = False
    sat_ips = set(SATELLITE_HOSTS)
    sat_names: dict[str, str] = {}
    try:
        st = _required_read("/admin/status?form=all")
        ports = _required_read("/admin/status?form=router") or []
        spd = _required_read("/admin/status?form=wan_speed") or {}
        internet = _required_read("/admin/status?form=internet") or {}
        mesh_nodes = _required_read("/admin/easymesh_network?form=get_mesh_device_list_all") or []
        leases = _required_read("/admin/dhcps?form=client", op="load") or []
        reservations = _required_read("/admin/dhcps?form=reservation", op="load") or []
        smart_conn = _required_read("/admin/wireless?form=smart_connect") or {}
        ofdma = _required_read("/admin/wireless?form=ofdma") or {}
        twt = _required_read("/admin/wireless?form=twt") or {}

        cpu = _num(st.get("cpu_usage"))
        mem = _num(st.get("mem_usage"))
        mb.add("tplink_controller_cpu_ratio", cpu, {"ip": ROUTER_HOST})
        mb.add("tplink_controller_cpu_percent", cpu * 100.0, {"ip": ROUTER_HOST})
        mb.add("tplink_controller_cpu1_percent", _num(st.get("cpu1_usage")) * 100.0, {"ip": ROUTER_HOST})
        mb.add("tplink_controller_cpu2_percent", _num(st.get("cpu2_usage")) * 100.0, {"ip": ROUTER_HOST})
        mb.add("tplink_controller_memory_ratio", mem, {"ip": ROUTER_HOST})
        mb.add("tplink_controller_memory_percent", mem * 100.0, {"ip": ROUTER_HOST})
        mb.add("tplink_controller_uptime_seconds", _num(st.get("wan_ipv4_uptime")), {"ip": ROUTER_HOST})

        wan_up = _is_on(internet.get("internet_status", ""))
        mb.add("tplink_wan_up", wan_up, {
            "ip": ROUTER_HOST,
            "proto": st.get("wan_ipv4_conntype", ""),
            "wan_ip": st.get("wan_ipv4_ipaddr", ""),
        })
        mb.add("tplink_wan_uptime_seconds", _num(st.get("wan_ipv4_uptime")), {"ip": ROUTER_HOST})
        if isinstance(spd, dict):
            mb.add("tplink_wan_speed_rx_bps", _num(spd.get("down_speed")) * 8.0, {"ip": ROUTER_HOST})
            mb.add("tplink_wan_speed_tx_bps", _num(spd.get("up_speed")) * 8.0, {"ip": ROUTER_HOST})

        if isinstance(ports, list):
            for p in ports:
                pname = str(p.get("name", ""))
                is_wan = "true" if p.get("is_wan") else "false"
                duplex = str(p.get("duplex", ""))
                link_up = 1.0 if p.get("status") == "connected" else 0.0
                mb.add("tplink_port_link_up", link_up, {"ip": ROUTER_HOST, "port": pname, "is_wan": is_wan, "duplex": duplex})
                mb.add("tplink_port_speed_mbps", _num(p.get("speed"), 0.0) if link_up else 0.0, {"ip": ROUTER_HOST, "port": pname, "is_wan": is_wan})

        # Omit SSID/PSK labels so public scrapes and screenshots never leak WiGLE identifiers.
        for band, prefix in (("2.4G", "wireless_2g_"), ("5G", "wireless_5g_")):
            mb.add("tplink_wifi_radio_up", _is_on(st.get(f"{prefix}enable")), {
                "ip": ROUTER_HOST,
                "band": band,
                "channel": str(st.get(f"{prefix}current_channel", st.get(f"{prefix}channel", ""))),
                "channel_width": str(st.get(f"{prefix}htmode", "")),
                "hwmode": str(st.get(f"{prefix}hwmode", "")),
            })

        for feature, val in (
            ("smart_connect", smart_conn.get("smart_enable")),
            ("ofdma", ofdma.get("enable")),
            ("twt", twt.get("enable")),
            ("guest_2g", st.get("guest_2g_enable")),
            ("guest_5g", st.get("guest_5g_enable")),
            ("iot_2g", st.get("iot_2g_enable")),
            ("iot_5g", st.get("iot_5g_enable")),
        ):
            mb.add("tplink_wifi_feature_enabled", _is_on(val), {"ip": ROUTER_HOST, "feature": feature})

        if isinstance(mesh_nodes, list):
            for n in mesh_nodes:
                nip = _monitoring_ip(n, mesh_nodes, leases, reservations)
                reported = str(n.get("ip", ""))
                if nip != reported:
                    mb.add("tplink_mesh_node_topology_ip_mismatch", 1.0, {"ip": nip, "reported_ip": reported})
                nmac = str(n.get("mac", ""))
                nname = str(n.get("name", nip))
                nmodel = str(n.get("model", ""))
                nrole = str(n.get("role", ""))
                nloc = str(n.get("location", ""))
                nbackhaul = str(n.get("connect_type") or ("controller" if nrole == "main_router" else ""))
                mb.add("tplink_device_info", 1.0, {"ip": nip, "mac": nmac, "name": nname, "model": nmodel, "role": nrole, "location": nloc})
                mb.add("tplink_mesh_node_up", _is_on(n.get("status")), {"ip": nip, "mac": nmac, "name": nname, "model": nmodel, "role": nrole, "location": nloc, "backhaul": nbackhaul})
                mb.add("tplink_mesh_node_clients", _num(n.get("client_num")), {"ip": nip, "mac": nmac, "name": nname, "model": nmodel, "role": nrole})
                if n.get("link_speed_wire") is not None:
                    mb.add("tplink_mesh_node_backhaul_speed_mbps", _num(n.get("link_speed_wire")) / 1024.0, {"ip": nip, "mac": nmac, "name": nname, "role": nrole})
                if n.get("signal_strength") is not None:
                    mb.add("tplink_mesh_node_signal_level", _num(n.get("signal_strength")), {"ip": nip, "mac": nmac, "name": nname, "role": nrole})
                if nip and nip != ROUTER_HOST:
                    sat_ips.add(nip)
                    sat_names[nip] = nname

        lease_map = {normalize_mac(l["macaddr"]): l for l in (leases if isinstance(leases, list) else []) if l.get("macaddr")}
        counts: dict[tuple[str, str], int] = defaultdict(int)
        for key, conn_type in (("access_devices_wireless_host", "wireless"), ("access_devices_wired", "wired")):
            for c in st.get(key) or []:
                raw_mac = str(c.get("macaddr", ""))
                mac = normalize_mac(raw_mac) if raw_mac else ""
                band = str(c.get("wire_type", "wired"))
                hostname = str(c.get("hostname") or lease_map.get(mac, {}).get("name") or mac)
                cip = str(c.get("ipaddr") or lease_map.get(mac, {}).get("ipaddr") or "")
                counts[(conn_type, band)] += 1
                mb.add("tplink_client_online", 1.0, {
                    "mac": mac,
                    "hostname": hostname,
                    "ip": cip,
                    "connection_type": conn_type,
                    "band": band,
                })
        for (conn_type, band), count in counts.items():
            mb.add("tplink_clients_total", float(count), {"connection_type": conn_type, "band": band})
        mb.add("tplink_dhcp_leases_total", float(len(leases) if isinstance(leases, list) else 0), {"ip": ROUTER_HOST})
        mb.add("tplink_dhcp_reservations_total", float(len(reservations) if isinstance(reservations, list) else 0), {"ip": ROUTER_HOST})
        controller_ok = 1.0
    except AuthLockoutError:
        with STATE.lock:
            STATE.auth_locked_out = True
    except Exception as exc:
        busy = isinstance(exc, TPLinkAPIError) and exc.error_code == "user conflict"
        reason = "admin session busy" if busy else type(exc).__name__
        print(f"controller scrape skipped: {reason}", file=sys.stderr, flush=True)
    if not controller_ok:
        mb = MetricBuilder()

    try:
        if read_logs and CLIENT.stok and not STATE.auth_locked_out:
            push_controller_syslogs()
    finally:
        CLIENT.logout()

    try:
        upnp = CLIENT.upnp_wan_counters()
        if "rx_bytes" in upnp:
            mb.add("tplink_wan_receive_bytes_total", float(upnp["rx_bytes"]), {"ip": ROUTER_HOST}, mtype="counter")
        if "tx_bytes" in upnp:
            mb.add("tplink_wan_transmit_bytes_total", float(upnp["tx_bytes"]), {"ip": ROUTER_HOST}, mtype="counter")
        if "rx_packets" in upnp:
            mb.add("tplink_wan_receive_packets_total", float(upnp["rx_packets"]), {"ip": ROUTER_HOST}, mtype="counter")
        if "tx_packets" in upnp:
            mb.add("tplink_wan_transmit_packets_total", float(upnp["tx_packets"]), {"ip": ROUTER_HOST}, mtype="counter")
        if "uptime_seconds" in upnp and controller_ok == 0.0:
            mb.add("tplink_wan_uptime_seconds", float(upnp["uptime_seconds"]), {"ip": ROUTER_HOST})
    except Exception as exc:
        print(f"upnp scrape error: {exc}", file=sys.stderr, flush=True)

    for sip in sorted(sat_ips):
        sname = sat_names.get(sip) or STATE.satellite_names.get(sip) or sip
        posture = EX1500SatelliteClient.probe_posture(sip, timeout=2.0)
        mb.add("tplink_satellite_http_up", 1.0 if posture["http_up"] else 0.0, {"ip": sip, "name": sname, "model": posture["model"]})
        mb.add("tplink_satellite_ssh_open", 1.0 if posture["ssh_open"] else 0.0, {"ip": sip, "name": sname})
        mb.add("tplink_satellite_telnet_open", 1.0 if posture["telnet_open"] else 0.0, {"ip": sip, "name": sname})
        if posture["password_initialized"] is not None:
            mb.add("tplink_satellite_password_initialized", 1.0 if posture["password_initialized"] else 0.0, {"ip": sip, "name": sname})

    duration = time.monotonic() - t0
    with STATE.lock:
        locked = 1.0 if STATE.auth_locked_out else 0.0
        mb.add("tplink_exporter_session_busy", float(busy), {"target": "controller"})
        if not busy:
            mb.add("tplink_controller_up", controller_ok, {"ip": ROUTER_HOST})
        mb.add("tplink_exporter_scrape_success", controller_ok, {"target": "controller"})
        mb.add("tplink_exporter_scrape_duration_seconds", duration, {"target": "controller"})
        mb.add("tplink_exporter_auth_locked_out", locked)
        for (host, level), count in STATE.syslog_pushed_counts.items():
            mb.add("tplink_syslog_pushed_total", float(count), {"host": host, "level": level}, mtype="counter")
        for host, ts in STATE.syslog_last_push_ts.items():
            mb.add("tplink_syslog_last_push_timestamp_seconds", ts, {"host": host})
        STATE.metrics_bytes = mb.render()
        STATE.satellite_ips = sat_ips
        if sat_names:
            STATE.satellite_names.update(sat_names)
        if controller_ok == 1.0:
            STATE.last_success = time.time()


def push_controller_syslogs() -> None:
    with STATE.lock:
        if STATE.auth_locked_out:
            return
    try:
        entries = CLIENT.syslog_entries()
    except AuthLockoutError:
        with STATE.lock:
            STATE.auth_locked_out = True
        return
    except Exception as exc:
        print(f"syslog read error: {exc}", file=sys.stderr, flush=True)
        return

    fresh = list({syslog_entry_hash(e): e for e in DEDUPER.filter_new(entries)}.values())
    if not fresh:
        return
    grouped: dict[tuple[str, str], list[list[str]]] = defaultdict(list)
    counts: dict[str, int] = defaultdict(int)
    now_ns = time.time_ns()
    # Loki's active stream accepts only one hour of disorder, even with a 7d
    # incoming sample age limit. Leave headroom for clock drift and never advance its
    # watermark into the future. Keep the original router time on adjusted lines.
    ordered = list(reversed(fresh))
    parsed = [
        format_loki_timestamp_ns(
            str(entry.get("time", "")), tz_offset_seconds=TZ_OFFSET_SECONDS,
            max_age_seconds=1800, now_ns=now_ns,
        )
        for entry in ordered
    ]
    earliest_ns = min(
        (ts for ts, clamped in parsed if not clamped and ts <= now_ns),
        default=now_ns,
    )
    cursor_ns = earliest_ns - len(ordered) - 1
    for entry, (ts_ns, clamped) in zip(ordered, parsed):
        mod = str(entry.get("type", "UNKNOWN"))
        lvl = str(entry.get("level", "INFO"))
        raw_time = str(entry.get("time", ""))
        content = str(entry.get("content", ""))
        if clamped or ts_ns > now_ns:
            clamped = True
            ts_ns = cursor_ns + 1
        cursor_ns = ts_ns
        line = f"[router_time={raw_time}] {content}" if clamped else content
        grouped[(mod, lvl)].append([str(ts_ns), line])
        counts[lvl] += 1

    streams = []
    for (mod, lvl), values in grouped.items():
        values.sort(key=lambda pair: int(pair[0]))
        prev_ts = -1
        for i, pair in enumerate(values):
            # Reserve a nanosecond for each remaining row, even at a second boundary.
            latest_ns = now_ns - (len(values) - i - 1)
            prev_ts = min(max(int(pair[0]), prev_ts + 1), latest_ns)
            pair[0] = str(prev_ts)
        streams.append({
            "stream": {
                "job": "tplink-easymesh",
                "host": "archer-ax72-pro",
                "ip": ROUTER_HOST,
                "role": "controller",
                "module": mod,
                "level": lvl,
            },
            "values": values,
        })
    try:
        if _push_loki(streams):
            DEDUPER.mark_sent(fresh)
            now_s = time.time()
            with STATE.lock:
                for lvl, cnt in counts.items():
                    STATE.syslog_pushed_counts[("archer-ax72-pro", lvl)] += cnt
                STATE.syslog_last_push_ts["archer-ax72-pro"] = now_s
            print(f"pushed {len(fresh)} router syslog entries to Loki", flush=True)
    except Exception as exc:
        print(f"loki push error: {exc}", file=sys.stderr, flush=True)


def _collector_loop() -> None:
    next_syslog = 0.0
    while True:
        now = time.monotonic()
        try:
            collect_once(now >= next_syslog)
            if now >= next_syslog:
                next_syslog = now + SYSLOG_INTERVAL
        except Exception as exc:
            print(f"collector error: {type(exc).__name__}", file=sys.stderr, flush=True)
            CLIENT.logout()
        time.sleep(SCRAPE_INTERVAL)


def _udp_syslog_loop() -> None:
    if UDP_SYSLOG_PORT <= 0:
        return
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("0.0.0.0", UDP_SYSLOG_PORT))
    except OSError as exc:
        print(f"udp syslog bind skipped on :{UDP_SYSLOG_PORT}: {exc}", file=sys.stderr, flush=True)
        return
    while True:
        try:
            data, addr = sock.recvfrom(8192)
            msg = data.decode("utf-8", "replace").strip()
            if not msg:
                continue
            src_ip = addr[0]
            m = re.match(r"^<(\d+)>(.*)$", msg)
            lvl = "INFO"
            if m:
                sev = int(m.group(1)) & 7
                lvl = ("EMERG", "ALERT", "CRIT", "ERR", "WARNING", "NOTICE", "INFO", "DEBUG")[sev]
                msg = m.group(2).strip()
            _push_loki([{
                "stream": {
                    "job": "tplink-easymesh",
                    "host": src_ip,
                    "ip": src_ip,
                    "role": "satellite",
                    "module": "syslog-udp",
                    "level": lvl,
                },
                "values": [[str(time.time_ns()), msg]],
            }])
        except Exception as exc:
            print(f"udp syslog forward error: {exc}", file=sys.stderr, flush=True)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok\n")
            return
        if self.path == "/metrics":
            with STATE.lock:
                body = STATE.metrics_bytes
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    threading.Thread(target=_collector_loop, daemon=True).start()
    threading.Thread(target=_udp_syslog_loop, daemon=True).start()
    server = http.server.ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    print(f"tplink-exporter listening on :{LISTEN_PORT} (udp syslog :{UDP_SYSLOG_PORT})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
