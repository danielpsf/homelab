#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import unicodedata
import tempfile
import time
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from tplink_core import (
    ArcherAX72Client,
    EX1500SatelliteClient,
    TPLinkAPIError,
    easymesh_mac_matches,
    load_env_file,
    normalize_mac,
)

CONFIG = pathlib.Path(os.environ.get("TPLINK_CONFIG_DIR", "~/.config/tplink-easymesh")).expanduser()
DEFAULT_CRED_ENV = CONFIG / "credentials.env"
DEFAULT_NET_ENV = CONFIG / "network.env"
DEFAULT_IAC_FILE = CONFIG / "easymesh.yaml"
DEFAULT_SATELLITES = tuple(filter(None, os.environ.get("TPLINK_SATELLITE_HOSTS", "").split(",")))
BW_ITEM_NAME = os.environ.get("TPLINK_BW_ITEM_ID", "")


def satellite_hosts():
    if DEFAULT_SATELLITES:
        return DEFAULT_SATELLITES
    if DEFAULT_IAC_FILE.is_file():
        doc = _require_yaml().safe_load(DEFAULT_IAC_FILE.read_text())
        return [n["ip"] for n in doc["easymesh"]["nodes"] if n.get("role") == "satellite_router" and n.get("ip")]
    return []


VAR_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)\}")
MAC_LITERAL_PATTERN = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
SECRET_KEY_SUBSTRINGS = ("psk", "password", "secret", "passphrase", "token", "username", "ssid", "mac")


def load_vars(extra_env_paths: list[pathlib.Path] | None = None) -> dict[str, str]:
    merged: dict[str, str] = {}
    for path in (DEFAULT_CRED_ENV, DEFAULT_NET_ENV, *(extra_env_paths or [])):
        merged.update(load_env_file(path))
    for k, v in os.environ.items():
        if k.startswith("TPLINK_"):
            merged[k] = v
    return merged


def resolve_router_credentials() -> tuple[str, str]:
    vals = load_vars()
    host = vals.get("TPLINK_ROUTER_HOST", "192.168.0.1")
    password = vals.get("TPLINK_ROUTER_PASSWORD", "")
    if not password and BW_ITEM_NAME and os.environ.get("BW_SESSION"):
        res = subprocess.run(
            ["bw", "get", "password", BW_ITEM_NAME],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            password = res.stdout.strip()
    if not password:
        raise RuntimeError(
            f"Router password not found. Set TPLINK_ROUTER_PASSWORD, create {DEFAULT_CRED_ENV}, or unlock Bitwarden."
        )
    return host, password


class MeshCLIClient(ArcherAX72Client):
    def login(self):
        try:
            super().login()
        except TPLinkAPIError as exc:
            if exc.error_code != "user conflict" or self.auth_failed_permanently:
                raise
            # Wait out one exporter poll. Never displace another admin.
            time.sleep(18)
            super().login()

    def request(self, path, params, allow_relogin=True):
        result = super().request(path, params, allow_relogin)
        if not result.get("success") and params.get("operation") not in ("read", "load", "read_spf"):
            raise TPLinkAPIError(f"Router rejected change at {path}")
        return result


def make_client() -> ArcherAX72Client:
    host, password = resolve_router_credentials()
    return MeshCLIClient(host=host, password=password)


def _slugify(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^A-Za-z0-9]+", "_", folded).strip("_").upper()
    return slug or "NODE"


def _write_env_0600(path: pathlib.Path, entries: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    lines = [f"{k}={v}" for k, v in sorted(entries.items())]
    if any("\n" in line or "\r" in line for line in lines):
        raise ValueError("Cannot represent multiline values in network.env")
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
        tmp.write("\n".join(lines) + "\n")
    os.replace(tmp.name, path)


def _safe_read(client: ArcherAX72Client, path: str, op: str = "read") -> Any:
    try:
        resp = client.request(path, {"operation": op})
        if resp.get("success"):
            return resp.get("data")
    except Exception:
        pass
    return None


def _require_yaml() -> Any:
    import yaml
    return yaml


def substitute_vars(obj: Any, variables: dict[str, str]) -> tuple[Any, list[str]]:
    missing: list[str] = []

    def _sub(node: Any) -> Any:
        if isinstance(node, str):
            def _repl(match: re.Match[str]) -> str:
                key = match.group(1)
                if key in variables:
                    return variables[key]
                missing.append(key)
                return match.group(0)
            return VAR_PATTERN.sub(_repl, node)
        if isinstance(node, list):
            return [_sub(x) for x in node]
        if isinstance(node, dict):
            return {k: _sub(v) for k, v in node.items()}
        return node

    return _sub(obj), sorted(set(missing))


def _is_sensitive_path(path: str) -> bool:
    low = path.lower()
    return any(tok in low for tok in SECRET_KEY_SUBSTRINGS)


def validate_iac_doc(doc: dict[str, Any], variables: dict[str, str] | None = None) -> list[str]:
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["Root document must be a mapping."]
    for section in ("controller", "system", "easymesh", "lan", "dhcp", "wifi"):
        if section not in doc:
            errors.append(f"Missing required section: {section}")

    def _scan_leaks(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                child_path = f"{path}.{k}" if path else str(k)
                _scan_leaks(v, child_path)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _scan_leaks(item, f"{path}[{idx}]")
        elif isinstance(node, str):
            if MAC_LITERAL_PATTERN.search(node):
                errors.append(f"Raw MAC address literal found at {path}; use ${{TPLINK_MAC_*}}.")
            low_key = path.rsplit(".", 1)[-1].lower()
            is_secret_key = low_key in ("psk", "psk_key", "password", "pppoe_password", "satellite_password", "passphrase", "secret", "token", "pppoe_username")
            if node and is_secret_key and not VAR_PATTERN.fullmatch(node):
                errors.append(f"Hardcoded secret literal found at {path}; use ${{VAR}}.")
            if low_key == "ssid" and node and not VAR_PATTERN.fullmatch(node):
                errors.append(f"Raw SSID literal found at {path}; use ${{VAR}} to avoid WiGLE exposure.")

    _scan_leaks(doc, "")

    seen_ips: set[str] = set()
    seen_macs: set[str] = set()
    for res in ((doc.get("dhcp") or {}).get("reservations") or []):
        ip = str(res.get("ip", "")).strip()
        mac = str(res.get("mac", "")).strip()
        if ip:
            if ip in seen_ips:
                errors.append(f"Duplicate DHCP reservation IP: {ip}")
            seen_ips.add(ip)
        if mac:
            if mac in seen_macs:
                errors.append(f"Duplicate DHCP reservation MAC: {mac}")
            seen_macs.add(mac)

    if variables is not None:
        _, missing = substitute_vars(doc, variables)
        for key in missing:
            if key == "TPLINK_SATELLITE_PASSWORD":
                continue
            errors.append(f"Unresolved variable placeholder: ${{{key}}}")

    return errors


def compute_diff(desired: Any, current: Any, prefix: str = "") -> list[str]:
    lines: list[str] = []
    if isinstance(desired, dict) and isinstance(current, dict):
        for k in sorted(desired.keys()):
            path = f"{prefix}.{k}" if prefix else str(k)
            if k not in current:
                val = "***" if _is_sensitive_path(path) or isinstance(desired[k], (list, dict)) else desired[k]
                lines.append(f"+ {path}: {val!r}")
            else:
                lines.extend(compute_diff(desired[k], current[k], path))
        return lines
    if desired != current:
        if _is_sensitive_path(prefix) or isinstance(desired, (list, dict)) or isinstance(current, (list, dict)):
            lines.append(f"~ {prefix}: *** -> ***")
        else:
            lines.append(f"~ {prefix}: {current!r} -> {desired!r}")
    return lines


def _extract_live_state(client: ArcherAX72Client) -> dict[str, Any]:
    def required(path, op="read"):
        data = _safe_read(client, path, op)
        expected = list if op == "load" or "get_mesh_device_list_all" in path else dict
        if op == "load" and data == {}:  # AX72 serializes empty tables as objects.
            return []
        if not isinstance(data, expected) or (not data and op != "load"):
            raise TPLinkAPIError(f"Incomplete snapshot at {path}. No further changes made.")
        return data

    status_all = required("/admin/status?form=all")
    w2g = required("/admin/wireless?form=wireless_2g", op="read_spf")
    w5g = required("/admin/wireless?form=wireless_5g", op="read_spf")
    iot = required("/admin/wireless?form=iot_2g&form=iot_5g", op="read_spf")
    guest = required("/admin/wireless?form=guest_2g&form=guest_5g&form=guest_2g5g")
    guest_global = required("/admin/wireless?form=guest")
    smart_conn = required("/admin/wireless?form=smart_connect")
    ofdma = required("/admin/wireless?form=ofdma")
    twt = required("/admin/wireless?form=twt")
    em_enable = required("/admin/easymesh?form=easymesh_enable")
    mesh_nodes = required("/admin/easymesh_network?form=get_mesh_device_list_all")
    lan_ipv4 = required("/admin/network?form=lan_ipv4")
    dhcp_setting = required("/admin/dhcps?form=setting")
    dhcp_res = required("/admin/dhcps?form=reservation", op="load")
    wan_pppoe = required("/admin/network?form=wan_ipv4_pppoe")
    port_speed = required("/admin/network?form=port_speed_current")
    wan_port = required("/admin/network?form=wan_port_status")
    time_cfg = required("/admin/time?form=settings")
    led_gen = required("/admin/ledgeneral?form=setting")
    led_pm = required("/admin/ledpm?form=setting")
    upnp_cfg = required("/admin/upnp?form=enable")
    auto_upg = required("/admin/firmware?form=auto_upgrade")
    nat_alg = required("/admin/nat?form=alg")
    nat_dmz = required("/admin/nat?form=dmz")
    nat_vs = required("/admin/nat?form=vs", op="load")
    nat_pt = required("/admin/nat?form=pt", op="load")
    acl_enable = required("/admin/access_control?form=enable")
    acl_mode = required("/admin/access_control?form=mode")
    acl_black = required("/admin/access_control?form=black_list", op="load")
    acl_white = required("/admin/access_control?form=white_list", op="load")
    dev_prio = required("/admin/smart_network?form=device_priority", op="load")

    def _b(val: Any) -> bool:
        return str(val).lower() in ("on", "true", "1", "yes", "enable", "enabled")

    def _norm_band(src: dict[str, Any], prefix: str, fallback: dict[str, Any]) -> dict[str, Any]:
        return {
            "enable": _b(src.get(f"{prefix}enable", fallback.get(f"{prefix}enable", "off"))),
            "ssid": str(src.get(f"{prefix}ssid", fallback.get(f"{prefix}ssid", ""))),
            "hidden": _b(src.get(f"{prefix}hidden", fallback.get(f"{prefix}hidden", "off"))),
            "encryption": str(src.get(f"{prefix}encryption", fallback.get(f"{prefix}encryption", "psk"))),
            "psk_version": str(src.get(f"{prefix}psk_version", fallback.get(f"{prefix}psk_version", "rsn"))),
            "psk_cipher": str(src.get(f"{prefix}psk_cipher", fallback.get(f"{prefix}psk_cipher", "aes"))),
            "psk_key": str(src.get(f"{prefix}psk_key", fallback.get(f"{prefix}psk_key", ""))),
            "channel": str(src.get(f"{prefix}channel", fallback.get(f"{prefix}channel", "auto"))),
            "htmode": str(src.get(f"{prefix}htmode", fallback.get(f"{prefix}htmode", "auto"))),
            "txpower": str(src.get(f"{prefix}txpower", fallback.get(f"{prefix}txpower", "high"))),
            "hwmode": str(src.get(f"{prefix}hwmode", fallback.get(f"{prefix}hwmode", ""))),
            "mu_mimo": _b(src.get(f"{prefix}mu_mimo", fallback.get(f"{prefix}mu_mimo", "off"))),
            "airtime_fairness": _b(src.get(f"{prefix}airtime_fairness", fallback.get(f"{prefix}airtime_fairness", "off"))),
        }

    def _norm_sec_wifi(src: dict[str, Any], prefix: str, fallback: dict[str, Any]) -> dict[str, Any]:
        return {
            "enable": _b(src.get(f"{prefix}enable", fallback.get(f"{prefix}enable", "off"))),
            "ssid": str(src.get(f"{prefix}ssid", fallback.get(f"{prefix}ssid", ""))),
            "hidden": _b(src.get(f"{prefix}hidden", fallback.get(f"{prefix}hidden", "off"))),
            "encryption": str(src.get(f"{prefix}encryption", fallback.get(f"{prefix}encryption", "none"))),
            "psk_key": str(src.get(f"{prefix}psk_key", fallback.get(f"{prefix}psk_key", ""))),
        }

    def _norm_acl(rows: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in (rows if isinstance(rows, list) else []):
            if not isinstance(item, dict):
                continue
            out.append({
                "name": str(item.get("name", "")),
                "mac": normalize_mac(str(item.get("mac", ""))) if item.get("mac") else "",
                "deviceType": str(item.get("deviceType", "")),
            })
        return out

    return {
        "controller": {
            "host": client.host,
            "model": "Archer AX72 Pro",
            "firmware_target": "AX72v2_1.11.0",
        },
        "system": {
            "timezone": str(time_cfg.get("timezone", "")),
            "time_source": str(time_cfg.get("type", "auto")),
            "ntp_server_1": str(time_cfg.get("ntp_svr1", "")),
            "ntp_server_2": str(time_cfg.get("ntp_svr2", "")),
            "led_enabled": _b(led_gen.get("enable", "on")),
            "led_night_mode": {
                "enable": _b(led_pm.get("enable", "off")),
                "time_start": str(led_pm.get("time_start", "")),
                "time_end": str(led_pm.get("time_end", "")),
            },
            "upnp_enabled": _b(upnp_cfg.get("enable", "on")),
            "auto_upgrade": {
                "enable": _b(auto_upg.get("enable", "off")),
                "time_start": str(auto_upg.get("time_start", "")),
                "time_end": str(auto_upg.get("time_end", "")),
            },
            "wan_port_negotiation": str(port_speed.get("speed", "auto")),
            "wan_port": str(wan_port.get("wan_port_status", "wanlan2g5")),
        },
        "easymesh": {
            "enabled": _b(em_enable.get("enable", "on")),
            "onboard_missing": False,
            "nodes": [
                {
                    "name": str(n.get("name", "")),
                    "role": str(n.get("role", "")),
                    "model": str(n.get("model", "")),
                    "location": str(n.get("location", "other")),
                    "ip": str(n.get("ip", "")),
                    "mac": normalize_mac(str(n.get("mac", ""))) if n.get("mac") else "",
                    "expected_backhaul": str(n.get("connect_type", "wire" if n.get("role") != "main_router" else "controller")),
                }
                for n in (mesh_nodes if isinstance(mesh_nodes, list) else [])
            ],
        },
        "lan": {
            "ip": str(lan_ipv4.get("ipaddr", status_all.get("lan_ipv4_ipaddr", "192.168.0.1"))),
            "netmask": str(lan_ipv4.get("mask_type", status_all.get("lan_ipv4_netmask", "255.255.255.0"))),
        },
        "dhcp": {
            "enabled": _b(dhcp_setting.get("enable", status_all.get("lan_ipv4_dhcp_enable", "on"))),
            "pool_start": str(dhcp_setting.get("ipaddr_start", "")),
            "pool_end": str(dhcp_setting.get("ipaddr_end", "")),
            "lease_time_minutes": str(dhcp_setting.get("leasetime", "")),
            "gateway": str(dhcp_setting.get("gateway", "")),
            "primary_dns": str(dhcp_setting.get("pri_dns", "")),
            "secondary_dns": str(dhcp_setting.get("snd_dns", "")),
            "domain": str(dhcp_setting.get("domain", "")),
            "reservations": [
                {
                    "hostname": str(r.get("hostname", "")),
                    "ip": str(r.get("ip", "")),
                    "mac": normalize_mac(str(r.get("mac", ""))) if r.get("mac") else "",
                    "comment": str(r.get("comment", "")),
                    "enable": _b(r.get("enable", "on")),
                    "_key": str(r.get("key", "")),
                }
                for r in (dhcp_res if isinstance(dhcp_res, list) else [])
            ],
        },
        "wan": {
            "protocol": str(status_all.get("wan_ipv4_conntype", "pppoe")),
            "pppoe_username": str(wan_pppoe.get("username", "")),
            "pppoe_password": str(wan_pppoe.get("password", "")),
            "primary_dns": str(wan_pppoe.get("pri_dns", status_all.get("wan_ipv4_pridns", ""))),
            "secondary_dns": str(wan_pppoe.get("snd_dns", status_all.get("wan_ipv4_snddns", ""))),
            "dns_mode": str(wan_pppoe.get("dns_mode", "static" if status_all.get("wan_ipv4_pridns") else "dynamic")),
            "mtu": str(wan_pppoe.get("mtu", "")),
        },
        "wifi": {
            "smart_connect": _b(smart_conn.get("smart_enable", "off")),
            "ofdma": _b(ofdma.get("enable", "off")),
            "twt": _b(twt.get("enable", "off")),
            "main_2g": _norm_band(w2g, "wireless_2g_", status_all),
            "main_5g": _norm_band(w5g, "wireless_5g_", status_all),
            "iot_2g": _norm_sec_wifi(iot, "iot_2g_", status_all),
            "iot_5g": _norm_sec_wifi(iot, "iot_5g_", status_all),
            "guest_2g": _norm_sec_wifi(guest, "guest_2g_", status_all),
            "guest_5g": _norm_sec_wifi(guest, "guest_5g_", status_all),
            "guest_isolate": _b(guest_global.get("access", status_all.get("guest_isolate", "off"))),
        },
        "nat": {
            "alg": {k: _b(v) for k, v in nat_alg.items() if isinstance(v, str) and v.lower() in ("on", "off")},
            "dmz": {
                "enable": _b(nat_dmz.get("enable", "off")),
                "ipaddr": str(nat_dmz.get("ipaddr", "")),
            },
            "virtual_servers": nat_vs if isinstance(nat_vs, list) else [],
            "port_triggering": nat_pt if isinstance(nat_pt, list) else [],
        },
        "access_control": {
            "enable": _b(acl_enable.get("enable", "off")),
            "mode": str(acl_mode.get("access_mode", "black")),
            "black_list": _norm_acl(acl_black),
            "white_list": _norm_acl(acl_white),
        },
        "qos": {
            "priorities": [
                {
                    "name": str(d.get("name", "")),
                    "mac": normalize_mac(str(d.get("mac", ""))) if d.get("mac") else "",
                    "priority": _b(d.get("enable_priority", "off")),
                }
                for d in (dev_prio if isinstance(dev_prio, list) else [])
                if _b(d.get("enable_priority", "off"))
            ],
        },
        "satellites_desired_security": {
            "apply_only_with_flag": True,
            "password_initialized": True,
            "satellite_password": "",
            "telnet_enabled": False,
            "remote_syslog_host": os.environ.get("TPLINK_SYSLOG_HOST", ""),
            "remote_syslog_port": 5140,
        },
    }


def _parameterize_for_export(live: dict[str, Any], existing_env: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    env = dict(existing_env)
    doc = deepcopy(live)

    stored = {}
    def _store(key: str, value: str) -> str:
        if key in stored and stored[key] != value:
            raise ValueError(f"Duplicate placeholder {key}. Rename the devices before exporting.")
        stored[key] = value
        if value:
            env[key] = value
        elif key not in env:
            env[key] = ""
        return f"${{{key}}}"

    for band, config in doc["wifi"].items():
        if isinstance(config, dict) and config.get("enable"):
            if not config.get("ssid") or (config.get("encryption") != "none" and not config.get("psk_key")):
                raise ValueError(f"Incomplete active wireless profile: {band}")
    if doc["wan"]["protocol"] == "pppoe" and not all(doc["wan"].get(k) for k in ("pppoe_username", "pppoe_password")):
        raise ValueError("Incomplete PPPoE credentials")
    for node in doc["easymesh"]["nodes"]:
        raw_mac = node.get("mac", "")
        if raw_mac:
            # The mesh status may lag DHCP. Export the intended address for recovery.
            if node.get("role") == "satellite_router":
                matches = [r for r in doc["dhcp"]["reservations"] if r.get("enable") and
                           r.get("mac") and easymesh_mac_matches(raw_mac, r["mac"])]
                if len(matches) == 1 and matches[0].get("ip"):
                    node["ip"] = matches[0]["ip"]
            slug = _slugify(node.get("name") or node.get("ip") or "NODE")
            node["mac"] = _store(f"TPLINK_MAC_MESH_{slug}", raw_mac)

    reservations = doc["dhcp"]["reservations"]
    slugs = [_slugify(r.get("hostname") or r.get("ip") or "CLIENT") for r in reservations]
    counts = Counter(slugs)
    for res, slug in zip(reservations, slugs):
        res.pop("_key", None)
        raw_mac = res.get("mac", "")
        if raw_mac:
            # Some controllers assign the model name to every satellite.
            if counts[slug] > 1 and res.get("ip"):
                slug += "_" + _slugify(res["ip"])
            res["mac"] = _store(f"TPLINK_MAC_DHCP_{slug}", raw_mac)

    for prio in doc["qos"]["priorities"]:
        raw_mac = prio.get("mac", "")
        if raw_mac:
            slug = _slugify(prio.get("name") or "DEVICE")
            prio["mac"] = _store(f"TPLINK_MAC_QOS_{slug}", raw_mac)

    w2 = doc["wifi"]["main_2g"]
    w5 = doc["wifi"]["main_5g"]
    main_ssid = w2["ssid"] or w5["ssid"]
    main_psk = w2["psk_key"] or w5["psk_key"]
    w2["ssid"] = _store("TPLINK_WIFI_MAIN_SSID", w2["ssid"] or main_ssid)
    w2["psk_key"] = _store("TPLINK_WIFI_MAIN_PSK", w2["psk_key"] or main_psk)
    if w5["ssid"] == main_ssid:
        w5["ssid"] = "${TPLINK_WIFI_MAIN_SSID}"
    else:
        w5["ssid"] = _store("TPLINK_WIFI_5G_SSID", w5["ssid"])
    if w5["psk_key"] == main_psk:
        w5["psk_key"] = "${TPLINK_WIFI_MAIN_PSK}"
    else:
        w5["psk_key"] = _store("TPLINK_WIFI_5G_PSK", w5["psk_key"])

    doc["wifi"]["iot_2g"]["ssid"] = _store("TPLINK_WIFI_IOT_2G_SSID", doc["wifi"]["iot_2g"]["ssid"])
    doc["wifi"]["iot_2g"]["psk_key"] = _store("TPLINK_WIFI_IOT_2G_PSK", doc["wifi"]["iot_2g"]["psk_key"])
    doc["wifi"]["iot_5g"]["ssid"] = _store("TPLINK_WIFI_IOT_5G_SSID", doc["wifi"]["iot_5g"]["ssid"])
    doc["wifi"]["iot_5g"]["psk_key"] = _store("TPLINK_WIFI_IOT_5G_PSK", doc["wifi"]["iot_5g"]["psk_key"])
    doc["wifi"]["guest_2g"]["ssid"] = _store("TPLINK_WIFI_GUEST_2G_SSID", doc["wifi"]["guest_2g"]["ssid"])
    doc["wifi"]["guest_2g"]["psk_key"] = _store("TPLINK_WIFI_GUEST_2G_PSK", doc["wifi"]["guest_2g"]["psk_key"])
    doc["wifi"]["guest_5g"]["ssid"] = _store("TPLINK_WIFI_GUEST_5G_SSID", doc["wifi"]["guest_5g"]["ssid"])
    doc["wifi"]["guest_5g"]["psk_key"] = _store("TPLINK_WIFI_GUEST_5G_PSK", doc["wifi"]["guest_5g"]["psk_key"])

    doc["wan"]["pppoe_username"] = _store("TPLINK_PPPOE_USERNAME", doc["wan"]["pppoe_username"])
    doc["wan"]["pppoe_password"] = _store("TPLINK_PPPOE_PASSWORD", doc["wan"]["pppoe_password"])

    doc["satellites_desired_security"]["satellite_password"] = _store(
        "TPLINK_SATELLITE_PASSWORD",
        env.get("TPLINK_SATELLITE_PASSWORD", ""),
    )

    for section_key in ("virtual_servers", "port_triggering"):
        for item in doc["nat"][section_key]:
            item.pop("key", None)

    for section_key in ("black_list", "white_list"):
        for item in doc["access_control"][section_key]:
            if item.get("mac"):
                norm = normalize_mac(item["mac"])
                slug = _slugify(item.get("name") or norm)
                key = f"TPLINK_MAC_ACL_{slug}"
                if key in env and env[key] and env[key] != norm:
                    key = f"{key}_{norm.replace('-', '')[-4:]}"
                item["mac"] = _store(key, norm)

    return doc, env


def _comparable_section(section: str, data: dict[str, Any]) -> Any:
    if section == "dhcp":
        res = sorted(
            [
                {
                    "hostname": r.get("hostname", ""),
                    "ip": r.get("ip", ""),
                    "mac": normalize_mac(r["mac"]) if r.get("mac") and not VAR_PATTERN.fullmatch(str(r["mac"])) else r.get("mac", ""),
                    "comment": r.get("comment", ""),
                    "enable": bool(r.get("enable", True)),
                }
                for r in data.get("reservations", [])
            ],
            key=lambda x: (x["ip"], x["mac"]),
        )
        return {k: v for k, v in data.items() if k != "reservations"} | {"reservations": res}
    if section == "easymesh":
        nodes = sorted(
            [
                {
                    "name": n.get("name", ""),
                    "location": n.get("location", "other"),
                    "role": n.get("role", ""),
                    "mac": n.get("mac", ""),
                }
                for n in data.get("nodes", [])
            ],
            key=lambda x: (x["role"], x["name"]),
        )
        return {"enabled": bool(data.get("enabled", True)), "nodes": nodes}
    return data


def _plan_sections(desired_resolved: dict[str, Any], live: dict[str, Any], section_filter: str | None = None) -> dict[str, list[str]]:
    sections = ("system", "easymesh", "lan", "dhcp", "wifi", "nat", "access_control", "qos", "wan")
    if section_filter:
        sections = (section_filter,)
    out: dict[str, list[str]] = {}
    for sec in sections:
        if sec not in desired_resolved or sec not in live:
            continue
        diffs = compute_diff(_comparable_section(sec, desired_resolved[sec]), _comparable_section(sec, live[sec]), sec)
        if diffs:
            out[sec] = diffs
    return out


def _onoff(flag: bool) -> str:
    return "on" if flag else "off"


def _update_reservation(client, key, new, old):
    # AX72 v2 returns keyless rows. Its web client creates a transient row ID
    # and sends the original values alongside the edited values.
    if not key:
        key = secrets.token_urlsafe(16)[:21]
        new, old = dict(new, key=key), dict(old, key=key)
    return client.update("/admin/dhcps?form=reservation", key, new, old)


def _apply_section(client: ArcherAX72Client, section: str, desired: dict[str, Any], live: dict[str, Any]) -> list[str]:
    applied: list[str] = []
    if section == "system":
        d, c = desired["system"], live["system"]
        if d.get("led_enabled") != c.get("led_enabled"):
            client.write("/admin/ledgeneral?form=setting", {"enable": _onoff(bool(d["led_enabled"]))})
            applied.append(f"led_enabled={_onoff(bool(d['led_enabled']))}")
        if d.get("upnp_enabled") != c.get("upnp_enabled"):
            client.write("/admin/upnp?form=enable", {"enable": _onoff(bool(d["upnp_enabled"]))})
            applied.append(f"upnp_enabled={_onoff(bool(d['upnp_enabled']))}")
        if any(d.get(k) != c.get(k) for k in ("time_source", "timezone", "ntp_server_1", "ntp_server_2")):
            client.write("/admin/time?form=settings", {
                "type": d.get("time_source", "auto"),
                "timezone": d.get("timezone", ""),
                "ntp_svr1": d.get("ntp_server_1", ""),
                "ntp_svr2": d.get("ntp_server_2", ""),
            })
            applied.append("time_settings")
        if d.get("auto_upgrade") != c.get("auto_upgrade"):
            au = d["auto_upgrade"]
            client.write("/admin/firmware?form=auto_upgrade", {
                "enable": _onoff(bool(au.get("enable"))),
                "time_start": au.get("time_start", ""),
                "time_end": au.get("time_end", ""),
            })
            applied.append("auto_upgrade")
    elif section == "easymesh":
        d, c = desired["easymesh"], live["easymesh"]
        if d.get("enabled") != c.get("enabled"):
            client.write("/admin/easymesh?form=easymesh_enable", {"enable": _onoff(bool(d["enabled"]))})
            applied.append(f"easymesh_enabled={_onoff(bool(d['enabled']))}")
        for target_node in d.get("nodes", []):
            match = next(
                (n for n in c.get("nodes", []) if easymesh_mac_matches(n.get("mac", ""), target_node.get("mac", ""))),
                None,
            )
            if not match:
                if d.get("onboard_missing") and target_node.get("mac"):
                    client.request("/admin/easymesh?form=search_slave", {"operation": "start"})
                    client.request("/admin/easymesh_network?form=available_mesh_device_manage", {
                        "operation": "add_onboarding",
                        "mac": normalize_mac(target_node["mac"]),
                    })
                    applied.append(f"onboard_node:{target_node.get('name')}")
                continue
            if match.get("name") != target_node.get("name") or match.get("location") != target_node.get("location"):
                client.write("/admin/easymesh_network?form=mesh_sclient_detail", {
                    "mac": match["mac"],
                    "name": target_node["name"],
                    "location": target_node.get("location", "other"),
                })
                applied.append(f"rename_node:{target_node['name']}")
    elif section == "dhcp":
        d, c = desired["dhcp"], live["dhcp"]
        setting_keys = ("enabled", "pool_start", "pool_end", "lease_time_minutes", "gateway", "primary_dns", "secondary_dns", "domain")
        if any(d.get(k) != c.get(k) for k in setting_keys):
            client.write("/admin/dhcps?form=setting", {
                "enable": _onoff(bool(d.get("enabled", True))),
                "ipaddr_start": d.get("pool_start", ""),
                "ipaddr_end": d.get("pool_end", ""),
                "leasetime": d.get("lease_time_minutes", ""),
                "gateway": d.get("gateway", ""),
                "pri_dns": d.get("primary_dns", ""),
                "snd_dns": d.get("secondary_dns", ""),
                "domain": d.get("domain", ""),
            })
            applied.append("dhcp_setting")
        live_by_mac = {normalize_mac(r["mac"]): (idx, r) for idx, r in enumerate(c.get("reservations", [])) if r.get("mac")}
        for r in d.get("reservations", []):
            mac = normalize_mac(r["mac"])
            payload = {
                "mac": mac,
                "ip": r["ip"],
                "hostname": r.get("hostname", ""),
                "comment": r.get("comment", ""),
                "enable": _onoff(bool(r.get("enable", True))),
            }
            if mac not in live_by_mac:
                client.insert("/admin/dhcps?form=reservation", payload, index=0)
                applied.append(f"dhcp_insert:***->{r['ip']}")
            else:
                idx, old = live_by_mac[mac]
                old_payload = {
                    "mac": mac,
                    "ip": old["ip"],
                    "hostname": old.get("hostname", ""),
                    "comment": old.get("comment", ""),
                    "enable": _onoff(bool(old.get("enable", True))),
                }
                if payload != old_payload:
                    _update_reservation(client, old.get("_key"), payload, old_payload)
                    applied.append(f"dhcp_update:***->{r['ip']}")
    elif section == "wifi":
        d, c = desired["wifi"], live["wifi"]
        if d.get("smart_connect") != c.get("smart_connect"):
            client.write("/admin/wireless?form=smart_connect", {"smart_enable": _onoff(bool(d["smart_connect"]))})
            applied.append("smart_connect")
        if d.get("ofdma") != c.get("ofdma"):
            client.write("/admin/wireless?form=ofdma", {"enable": _onoff(bool(d["ofdma"]))})
            applied.append("ofdma")
        if d.get("twt") != c.get("twt"):
            client.write("/admin/wireless?form=twt", {"enable": _onoff(bool(d["twt"]))})
            applied.append("twt")
        if d.get("main_2g") != c.get("main_2g") or d.get("main_5g") != c.get("main_5g"):
            payload = {"operation": "write_spf"}
            for band, key in (("2g", "main_2g"), ("5g", "main_5g")):
                b = d[key]
                payload.update({
                    f"wireless_{band}_enable": _onoff(bool(b["enable"])),
                    f"wireless_{band}_ssid": b["ssid"],
                    f"wireless_{band}_hidden": _onoff(bool(b["hidden"])),
                    f"wireless_{band}_encryption": b["encryption"],
                    f"wireless_{band}_psk_version": b["psk_version"],
                    f"wireless_{band}_psk_cipher": b["psk_cipher"],
                    f"wireless_{band}_psk_key": b["psk_key"],
                    f"wireless_{band}_channel": b["channel"],
                    f"wireless_{band}_htmode": b["htmode"],
                    f"wireless_{band}_txpower": b["txpower"],
                })
            client.request("/admin/wireless?form=wireless_2g&form=wireless_5g", payload)
            applied.append("wifi_main")
        if d.get("iot_2g") != c.get("iot_2g") or d.get("iot_5g") != c.get("iot_5g"):
            payload = {"operation": "write_spf"}
            for band, key in (("2g", "iot_2g"), ("5g", "iot_5g")):
                b = d[key]
                payload[f"iot_{band}_enable"] = _onoff(bool(b["enable"]))
                if b["enable"]:
                    payload.update({
                        f"iot_{band}_ssid": b["ssid"],
                        f"iot_{band}_hidden": _onoff(bool(b["hidden"])),
                        f"iot_{band}_encryption": b["encryption"],
                        f"iot_{band}_psk_key": b["psk_key"],
                    })
            client.request("/admin/wireless?form=iot_2g&form=iot_5g", payload)
            applied.append("wifi_iot")
        if d.get("guest_isolate") != c.get("guest_isolate"):
            client.write("/admin/wireless?form=guest", {"access": _onoff(bool(d["guest_isolate"]))})
            applied.append("guest_isolate")
    elif section == "nat":
        d, c = desired["nat"], live["nat"]
        if d.get("alg") != c.get("alg"):
            client.write("/admin/nat?form=alg", {k: _onoff(bool(v)) for k, v in d["alg"].items()})
            applied.append("nat_alg")
        if d.get("dmz") != c.get("dmz"):
            dmz = d["dmz"]
            client.write("/admin/nat?form=dmz", {"enable": _onoff(bool(dmz["enable"])), **({"ipaddr": dmz["ipaddr"]} if dmz["enable"] else {})})
            applied.append("nat_dmz")
    elif section == "wan":
        d, c = desired["wan"], live["wan"]
        if d != c and d.get("protocol") == "pppoe":
            client.write("/admin/network?form=wan_ipv4_pppoe", {
                "username": d.get("pppoe_username", ""),
                "password": d.get("pppoe_password", ""),
                "dns_mode": d.get("dns_mode", "static"),
                "pri_dns": d.get("primary_dns", ""),
                "snd_dns": d.get("secondary_dns", ""),
                **({"mtu": d["mtu"]} if d.get("mtu") else {}),
            })
            applied.append("wan_pppoe")
    return applied


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _cmd_status(args: argparse.Namespace) -> None:
    with make_client() as client:
        st = client.read("/admin/status?form=all").get("data") or {}
        ports = client.read("/admin/status?form=router").get("data") or []
        spd = client.read("/admin/status?form=wan_speed").get("data") or {}
        internet = client.read("/admin/status?form=internet").get("data") or {}
        upnp = {}
        try:
            upnp = client.upnp_wan_counters()
        except Exception:
            pass
    payload = {
        "cpu_usage": st.get("cpu_usage"),
        "cpu1_usage": st.get("cpu1_usage"),
        "cpu2_usage": st.get("cpu2_usage"),
        "mem_usage": st.get("mem_usage"),
        "wan_proto": st.get("wan_ipv4_conntype"),
        "wan_ip": st.get("wan_ipv4_ipaddr"),
        "wan_gateway": st.get("wan_ipv4_gateway"),
        "wan_dns": [st.get("wan_ipv4_pridns"), st.get("wan_ipv4_snddns")],
        "wan_uptime_s": st.get("wan_ipv4_uptime"),
        "internet_status": internet.get("internet_status"),
        "wan_speed": spd,
        "upnp": upnp,
        "ports": ports,
    }
    if args.json:
        _print_json(payload)
        return
    print(f"Controller: Archer AX72 Pro ({payload['wan_proto']} {payload['wan_ip']}, gw {payload['wan_gateway']})")
    print(f"Internet:   {payload['internet_status']} | Uptime: {payload['wan_uptime_s']}s | DNS: {', '.join(str(x) for x in payload['wan_dns'] if x)}")
    print(f"CPU/Mem:    cpu={float(payload['cpu_usage'] or 0)*100:.1f}% (c1={float(payload['cpu1_usage'] or 0)*100:.1f}%, c2={float(payload['cpu2_usage'] or 0)*100:.1f}%) | mem={float(payload['mem_usage'] or 0)*100:.1f}%")
    if upnp:
        print(f"UPnP WAN:   rx={upnp.get('rx_bytes', 0)} B | tx={upnp.get('tx_bytes', 0)} B | status={upnp.get('connection_status', '')}")
    for p in ports:
        print(f"  Port {p.get('name'):10s} {'WAN' if p.get('is_wan') else 'LAN'}  {p.get('status'):11s}  {str(p.get('speed') or 0):>4s} Mbps  {p.get('duplex', '')}")


def _cmd_topology(args: argparse.Namespace) -> None:
    with make_client() as client:
        nodes = client.read("/admin/easymesh_network?form=get_mesh_device_list_all").get("data") or []
    if args.json:
        _print_json(nodes)
        return
    for n in nodes:
        bh = n.get("connect_type") or ("controller" if n.get("role") == "main_router" else "")
        spd = f"{int(n['link_speed_wire']) // 1024} Mbps" if n.get("link_speed_wire") else ""
        print(f"{n.get('name'):22s} | {n.get('ip'):15s} | {n.get('model'):15s} | {n.get('role'):16s} | {n.get('status'):9s} | {bh} {spd:9s} | clients={n.get('client_num')} | mac={n.get('mac')}")


def _cmd_clients(args: argparse.Namespace) -> None:
    with make_client() as client:
        st = client.read("/admin/status?form=all").get("data") or {}
        leases = client.load("/admin/dhcps?form=client").get("data") or []
    lease_map = {normalize_mac(l["macaddr"]): l for l in leases if l.get("macaddr")}
    clients = []
    for key in ("access_devices_wireless_host", "access_devices_wired"):
        for c in st.get(key) or []:
            mac = normalize_mac(c["macaddr"]) if c.get("macaddr") else ""
            lease = lease_map.get(mac, {})
            clients.append({
                "hostname": c.get("hostname") or lease.get("name") or "",
                "ip": c.get("ipaddr") or lease.get("ipaddr") or "",
                "mac": mac,
                "band": c.get("wire_type", "wired"),
                "leasetime": lease.get("leasetime", ""),
            })
    if args.json:
        _print_json(clients)
        return
    for c in clients:
        print(f"{c['hostname']:24s} | {c['ip']:15s} | {c['mac']} | {c['band']:6s} | lease={c['leasetime']}")


def _cmd_wifi(args: argparse.Namespace) -> None:
    with make_client() as client:
        st = client.read("/admin/status?form=all").get("data") or {}
        smart = (client.read("/admin/wireless?form=smart_connect").get("data") or {}).get("smart_enable")
        ofdma = (client.read("/admin/wireless?form=ofdma").get("data") or {}).get("enable")
        twt = (client.read("/admin/wireless?form=twt").get("data") or {}).get("enable")
    payload = {
        "smart_connect": smart,
        "ofdma": ofdma,
        "twt": twt,
        "bands": {
            p: {
                "enable": st.get(f"{p}_enable"),
                "ssid": st.get(f"{p}_ssid"),
                "channel": st.get(f"{p}_current_channel", st.get(f"{p}_channel")),
                "htmode": st.get(f"{p}_htmode"),
                "hwmode": st.get(f"{p}_hwmode"),
                "encryption": st.get(f"{p}_encryption"),
            }
            for p in ("wireless_2g", "wireless_5g", "iot_2g", "iot_5g", "guest_2g", "guest_5g")
        },
    }
    if args.json:
        _print_json(payload)
        return
    print(f"Features: smart_connect={smart} | ofdma={ofdma} | twt={twt}")
    for name, b in payload["bands"].items():
        print(f"  {name:12s} enable={b['enable']:3s} ssid={b['ssid']} ch={b['channel']} width={b['htmode']} enc={b['encryption']}")


def _cmd_dhcp(args: argparse.Namespace) -> None:
    with make_client() as client:
        leases = client.load("/admin/dhcps?form=client").get("data") or []
        reservations = client.load("/admin/dhcps?form=reservation").get("data") or []
    if args.json:
        _print_json({"leases": leases, "reservations": reservations})
        return
    print(f"Reservations ({len(reservations)}):")
    for r in reservations:
        print(f"  {r.get('hostname',''):20s} | {r.get('ip',''):15s} | {r.get('mac','')} | enable={r.get('enable')}")
    print(f"Leases ({len(leases)}):")
    for l in leases:
        print(f"  {l.get('name',''):24s} | {l.get('ipaddr',''):15s} | {l.get('macaddr','')} | {l.get('leasetime')}")


def _cmd_nat(args: argparse.Namespace) -> None:
    with make_client() as client:
        alg = _safe_read(client, "/admin/nat?form=alg") or {}
        dmz = _safe_read(client, "/admin/nat?form=dmz") or {}
        vs = _safe_read(client, "/admin/nat?form=vs", op="load") or []
        pt = _safe_read(client, "/admin/nat?form=pt", op="load") or []
    payload = {"alg": alg, "dmz": dmz, "virtual_servers": vs, "port_triggering": pt}
    if args.json:
        _print_json(payload)
        return
    _print_json(payload)


def _cmd_logs(args: argparse.Namespace) -> None:
    with make_client() as client:
        entries = client.syslog_entries()
    if args.level:
        lvl = args.level.upper()
        entries = [e for e in entries if str(e.get("level", "")).upper() == lvl]
    if args.module:
        mod = args.module.upper()
        entries = [e for e in entries if str(e.get("type", "")).upper() == mod]
    if args.limit:
        entries = entries[:args.limit]
    if args.json:
        _print_json(entries)
        return
    for e in entries:
        print(f"{e.get('time')} [{e.get('level')}] {e.get('type')}: {e.get('content')}")


def _cmd_satellites(args: argparse.Namespace) -> None:
    ips = args.ips or list(satellite_hosts())
    rows = [EX1500SatelliteClient.probe_posture(ip) for ip in ips]
    if args.json:
        _print_json(rows)
        return
    for r in rows:
        print(f"{r['ip']:15s} | http={r['http_up']} | pw_init={r['password_initialized']} | ssh={r['ssh_open']} | telnet={r['telnet_open']} | busy={r['is_busy']}")


def _cmd_raw(args: argparse.Namespace) -> None:
    payload = json.loads(args.payload) if args.payload else {"operation": args.op}
    if payload.get("operation") not in ("read", "load", "read_spf") and not args.yes:
        raise SystemExit("Raw mutation requires --yes")
    with make_client() as client:
        resp = client.request(args.endpoint, payload)
    _print_json(resp)


def _cmd_mutate_guard(args: argparse.Namespace, description: str) -> bool:
    if not args.yes:
        print(f"DRY RUN (pass --yes to apply): {description}")
        return False
    return True


def _cmd_dhcp_reserve(args: argparse.Namespace) -> None:
    mac = normalize_mac(args.mac)
    if not _cmd_mutate_guard(args, f"Reserve {mac} -> {args.ip} ({args.hostname})"):
        return
    with make_client() as client:
        existing = client.load("/admin/dhcps?form=reservation").get("data") or []
        payload = {"mac": mac, "ip": args.ip, "hostname": args.hostname, "comment": args.comment or args.hostname, "enable": "on"}
        for idx, row in enumerate(existing):
            if row.get("mac") and normalize_mac(row["mac"]) == mac:
                _print_json(_update_reservation(client, row.get("key"), payload, {
                    "mac": normalize_mac(row["mac"]),
                    "ip": row["ip"],
                    "hostname": row.get("hostname", ""),
                    "comment": row.get("comment", ""),
                    "enable": row.get("enable", "on"),
                }))
                return
        _print_json(client.insert("/admin/dhcps?form=reservation", payload, index=0))


def _cmd_dhcp_unreserve(args: argparse.Namespace) -> None:
    mac = normalize_mac(args.mac)
    if not _cmd_mutate_guard(args, f"Remove DHCP reservation for {mac}"):
        return
    with make_client() as client:
        existing = client.load("/admin/dhcps?form=reservation").get("data") or []
        for idx, row in enumerate(existing):
            if row.get("mac") and normalize_mac(row["mac"]) == mac:
                _print_json(client.remove("/admin/dhcps?form=reservation", row["key"], index=idx))
                return
    print(f"No reservation found for {mac}")


def _cmd_led(args: argparse.Namespace) -> None:
    state = "on" if args.state == "on" else "off"
    if not _cmd_mutate_guard(args, f"Set controller LED to {state}"):
        return
    with make_client() as client:
        _print_json(client.write("/admin/ledgeneral?form=setting", {"enable": state}))


def _cmd_client_priority(args: argparse.Namespace) -> None:
    mac = normalize_mac(args.mac)
    state = "on" if args.state == "on" else "off"
    if not _cmd_mutate_guard(args, f"Set client priority {mac} -> {state}"):
        return
    with make_client() as client:
        rows = client.load("/admin/smart_network?form=device_priority").get("data") or []
        for row in rows:
            if row.get("mac") and normalize_mac(row["mac"]) == mac:
                new_row = dict(row, enable_priority=state)
                _print_json(client.update("/admin/smart_network?form=device_priority", row["key"], new_row, row))
                return
    raise SystemExit(f"Client {mac} not found in device_priority table")


def _cmd_client_limit(args: argparse.Namespace) -> None:
    mac = normalize_mac(args.mac)
    if not _cmd_mutate_guard(args, f"Limit client {mac} down={args.down_kbps}kbps up={args.up_kbps}kbps"):
        return
    with make_client() as client:
        _print_json(client.write("/admin/smart_network?form=client_speed_limit", {
            "mac": mac,
            "enable": _onoff(not args.disable),
            "down_limit": str(args.down_kbps),
            "up_limit": str(args.up_kbps),
        }))


def _cmd_client_block(args: argparse.Namespace) -> None:
    mac = normalize_mac(args.mac)
    if not _cmd_mutate_guard(args, f"Block client {mac} ({args.name})"):
        return
    with make_client() as client:
        _print_json(client.insert("/admin/access_control?form=black_list", {"name": args.name or mac, "mac": mac}, index=0))


def _cmd_client_unblock(args: argparse.Namespace) -> None:
    mac = normalize_mac(args.mac)
    if not _cmd_mutate_guard(args, f"Unblock client {mac}"):
        return
    with make_client() as client:
        rows = client.load("/admin/access_control?form=black_list").get("data") or []
        for idx, row in enumerate(rows):
            if row.get("mac") and normalize_mac(row["mac"]) == mac:
                _print_json(client.remove("/admin/access_control?form=black_list", row["key"], index=idx))
                return
    print(f"No blacklist entry found for {mac}")


def _cmd_wifi_toggle(args: argparse.Namespace, kind: str) -> None:
    band = args.band
    state = args.state
    if not _cmd_mutate_guard(args, f"Set {kind} {band} Wi-Fi -> {state}"):
        return
    with make_client() as client:
        if kind == "iot":
            _print_json(client.request("/admin/wireless?form=iot_2g&form=iot_5g", {"operation": "write_spf", f"iot_{band}_enable": state}))
        else:
            _print_json(client.write(f"/admin/wireless?form=guest_{band}", {f"guest_{band}_enable": state}))


def _cmd_reboot(args: argparse.Namespace) -> None:
    target = args.target
    if not _cmd_mutate_guard(args, f"Reboot {target}"):
        return
    with make_client() as client:
        if target == "controller":
            _print_json(client.write("/admin/system?form=reboot", {}))
        else:
            nodes = client.read("/admin/easymesh_network?form=get_mesh_device_list_all").get("data") or []
            match = next((n for n in nodes if easymesh_mac_matches(n.get("mac", ""), target) or n.get("ip") == target), None)
            if not match:
                raise SystemExit(f"Satellite not found: {target}")
            _print_json(client.request("/admin/easymesh_network?form=available_mesh_device_manage", {"operation": "reboot", "mac": match["mac"]}))


def _cmd_harden_satellite(args: argparse.Namespace) -> None:
    raise SystemExit("Satellite password provisioning disabled pending firmware verification.")


def _cmd_iac_export(args: argparse.Namespace) -> None:
    yaml_mod = _require_yaml()
    iac_path = pathlib.Path(args.file)
    env_path = pathlib.Path(args.env_file).expanduser()
    for target in (iac_path, env_path):
        if any((parent / ".git").exists() for parent in target.resolve().parents):
            raise SystemExit("Export requires a private directory outside Git.")
    existing_env = load_env_file(env_path)
    with make_client() as client:
        live = _extract_live_state(client)
    doc, new_env = _parameterize_for_export(live, existing_env)
    errors = validate_iac_doc(doc, new_env)
    if errors:
        raise SystemExit("Export refused: " + ", ".join(errors))
    _write_env_0600(env_path, new_env)
    iac_path.parent.mkdir(parents=True, exist_ok=True)
    header = "# Declarative TP-Link EasyMesh configuration. Keep all secrets, SSIDs, and MACs in network.env (0600).\n"
    iac_path.write_text(header + yaml_mod.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    iac_path.chmod(0o600)
    print(f"Exported IaC to {iac_path}")
    print(f"Updated secret/identifier env at {env_path} (mode 0600, {len(new_env)} keys)")



def _cmd_iac_validate(args: argparse.Namespace) -> None:
    yaml_mod = _require_yaml()
    iac_path = pathlib.Path(args.file)
    doc = yaml_mod.safe_load(iac_path.read_text(encoding="utf-8"))
    variables = load_vars([pathlib.Path(args.env_file).expanduser()]) if args.check_env else None
    errors = validate_iac_doc(doc, variables)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        raise SystemExit(1)
    print(f"OK: {iac_path} passed schema and leak checks.")


def _load_and_resolve_iac(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
    yaml_mod = _require_yaml()
    doc = yaml_mod.safe_load(pathlib.Path(args.file).read_text(encoding="utf-8"))
    variables = load_vars([pathlib.Path(args.env_file).expanduser()])
    errors = validate_iac_doc(doc, variables)
    if errors:
        raise SystemExit("Invalid IaC: " + ", ".join(errors))
    resolved, missing = substitute_vars(doc, variables)
    blocking = [m for m in missing if m != "TPLINK_SATELLITE_PASSWORD"]
    if blocking:
        raise SystemExit(f"Missing required env vars: {', '.join(blocking)}")
    return doc, resolved


def _cmd_iac_plan(args: argparse.Namespace) -> None:
    _, resolved = _load_and_resolve_iac(args)
    with make_client() as client:
        live = _extract_live_state(client)
    diffs = _plan_sections(resolved, live, getattr(args, "section", None))
    sat_postures = [EX1500SatelliteClient.probe_posture(ip) for ip in satellite_hosts()]
    uninit = [r["ip"] for r in sat_postures if r.get("password_initialized") is False]
    telnet_open = [r["ip"] for r in sat_postures if r.get("telnet_open")]
    if not diffs:
        print("No drift in compared controller settings.")
    else:
        for sec, lines in diffs.items():
            print(f"[{sec}]")
            for line in lines:
                print(f"  {line}")
    if uninit or telnet_open:
        print("[satellites_desired_security] (advisory only, satellite writes disabled)")
        if uninit:
            print(f"  ~ password_initialized: False -> True ({', '.join(uninit)})")
        if telnet_open:
            print(f"  ~ telnet_enabled: True -> False ({', '.join(telnet_open)})")


def _check_restore(desired, live, diffs, order):
    blocked = set(diffs) - set(order)
    for section in set(diffs).intersection(order):
        d, c = desired[section], live[section]
        if not isinstance(d, dict) or set(c) != set(d):
            blocked.add(section)
            continue
        fields = {
            "system": ("led_night_mode", "wan_port_negotiation", "wan_port"),
            "nat": ("virtual_servers", "port_triggering"),
            "wifi": ("guest_2g", "guest_5g"),
        }.get(section, ())
        blocked.update(f"{section}.{k}" for k in fields if d[k] != c[k])
        if section == "easymesh":
            wanted = {normalize_mac(n["mac"]) for n in d["nodes"]}
            present = {normalize_mac(n["mac"]) for n in c["nodes"]}
            if wanted != present:
                blocked.add("easymesh.membership")
        if section == "wifi":
            for band in ("iot_2g", "iot_5g"):
                if not d[band]["enable"] and any(d[band][k] != c[band][k] for k in d[band] if k != "enable"):
                    blocked.add(f"wifi.{band}.disabled_settings")
            for band in ("main_2g", "main_5g"):
                for field in ("hwmode", "mu_mimo", "airtime_fairness"):
                    if d[band].get(field) != c[band].get(field):
                        blocked.add(f"wifi.{band}.{field}")
        if section == "dhcp":
            wanted = {normalize_mac(r["mac"]) for r in d["reservations"]}
            if any(normalize_mac(r["mac"]) not in wanted for r in c["reservations"]):
                blocked.add("dhcp.reservation_removal")
        if section == "wan" and (d["protocol"] != "pppoe" or not d["pppoe_username"] or not d["pppoe_password"]):
            blocked.add("wan.credentials_or_protocol")
    if blocked:
        raise SystemExit("No writes. Review unsupported or excluded drift, or select --section: " + ", ".join(sorted(blocked)))


def _cmd_iac_apply(args: argparse.Namespace) -> None:
    _, resolved = _load_and_resolve_iac(args)
    if not args.yes:
        _cmd_iac_plan(args)
        print("\nDRY RUN: re-run with --yes to apply drifted sections.")
        return
    if args.include_satellites:
        raise SystemExit("Satellite password provisioning disabled pending firmware verification.")
    with make_client() as client:
        live = _extract_live_state(client)
        diffs = _plan_sections(resolved, live, args.section)
        order = ("system", "easymesh", "dhcp", "nat", "wifi")
        if args.include_wan:
            order = (*order, "wan")
        _check_restore(resolved, live, diffs, order)
        changes: dict[str, list[str]] = {}
        for sec in order:
            if sec in diffs:
                applied = _apply_section(client, sec, resolved, live)
                if applied:
                    changes[sec] = applied
        if diffs:
            remaining = _plan_sections(resolved, _extract_live_state(client), args.section)
            if remaining:
                raise SystemExit("Restore incomplete. Remaining drift: " + ", ".join(remaining))
    _print_json({"applied": changes})


def _cmd_satellite_lifecycle(args):
    from onboarding import run
    result = run(sys.modules[__name__], args)
    if args.json:
        _print_json(result)
    else:
        for key, value in result.items():
            print(f"{key}: {value}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tplink_mesh.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for action in ("discover", "onboard", "verify"):
        p = sub.add_parser(action, allow_abbrev=False, help="Manage an already paired wired satellite")
        p.add_argument("--json", action="store_true")
        if action != "discover":
            p.add_argument("--location", required=True)
        if action == "onboard":
            p.add_argument("--plan-id", help="Require the exact satellite and addresses from the dry run")
            p.add_argument("--name", help="Optional display name ending with ' - LOCATION'")
            p.add_argument("--yes", action="store_true", help="Apply the plan after checking the LAN from srv2")
        p.set_defaults(func=_cmd_satellite_lifecycle)

    for name, fn in (
        ("status", _cmd_status),
        ("topology", _cmd_topology),
        ("clients", _cmd_clients),
        ("wifi", _cmd_wifi),
        ("dhcp", _cmd_dhcp),
        ("nat", _cmd_nat),
    ):
        p = sub.add_parser(name)
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=fn)

    p_logs = sub.add_parser("logs")
    p_logs.add_argument("--limit", type=int, default=50)
    p_logs.add_argument("--level")
    p_logs.add_argument("--module")
    p_logs.add_argument("--json", action="store_true")
    p_logs.set_defaults(func=_cmd_logs)

    p_sat = sub.add_parser("satellites")
    p_sat.add_argument("ips", nargs="*")
    p_sat.add_argument("--json", action="store_true")
    p_sat.set_defaults(func=_cmd_satellites)

    p_raw = sub.add_parser("raw")
    p_raw.add_argument("endpoint")
    p_raw.add_argument("--op", default="read")
    p_raw.add_argument("--payload")
    p_raw.add_argument("--yes", action="store_true")
    p_raw.set_defaults(func=_cmd_raw)

    p_res = sub.add_parser("dhcp-reserve")
    p_res.add_argument("mac")
    p_res.add_argument("ip")
    p_res.add_argument("hostname")
    p_res.add_argument("--comment")
    p_res.add_argument("--yes", action="store_true")
    p_res.set_defaults(func=_cmd_dhcp_reserve)

    p_unres = sub.add_parser("dhcp-unreserve")
    p_unres.add_argument("mac")
    p_unres.add_argument("--yes", action="store_true")
    p_unres.set_defaults(func=_cmd_dhcp_unreserve)

    p_led = sub.add_parser("led")
    p_led.add_argument("state", choices=("on", "off"))
    p_led.add_argument("--yes", action="store_true")
    p_led.set_defaults(func=_cmd_led)

    p_prio = sub.add_parser("client-priority")
    p_prio.add_argument("mac")
    p_prio.add_argument("state", choices=("on", "off"))
    p_prio.add_argument("--yes", action="store_true")
    p_prio.set_defaults(func=_cmd_client_priority)

    p_lim = sub.add_parser("client-limit")
    p_lim.add_argument("mac")
    p_lim.add_argument("down_kbps", type=int)
    p_lim.add_argument("up_kbps", type=int)
    p_lim.add_argument("--disable", action="store_true")
    p_lim.add_argument("--yes", action="store_true")
    p_lim.set_defaults(func=_cmd_client_limit)

    p_blk = sub.add_parser("client-block")
    p_blk.add_argument("mac")
    p_blk.add_argument("--name", default="")
    p_blk.add_argument("--yes", action="store_true")
    p_blk.set_defaults(func=_cmd_client_block)

    p_unblk = sub.add_parser("client-unblock")
    p_unblk.add_argument("mac")
    p_unblk.add_argument("--yes", action="store_true")
    p_unblk.set_defaults(func=_cmd_client_unblock)

    for kind in ("guest", "iot"):
        pw = sub.add_parser(f"wifi-{kind}")
        pw.add_argument("band", choices=("2g", "5g"))
        pw.add_argument("state", choices=("on", "off"))
        pw.add_argument("--yes", action="store_true")
        pw.set_defaults(func=lambda a, k=kind: _cmd_wifi_toggle(a, k))

    p_reb = sub.add_parser("reboot")
    p_reb.add_argument("target")
    p_reb.add_argument("--yes", action="store_true")
    p_reb.set_defaults(func=_cmd_reboot)

    p_hs = sub.add_parser("harden-satellite")
    p_hs.add_argument("ip")
    p_hs.add_argument("--keep-telnet", action="store_true")
    p_hs.add_argument("--syslog-host", default=os.environ.get("TPLINK_SYSLOG_HOST", ""))
    p_hs.add_argument("--syslog-port", type=int, default=5140)
    p_hs.add_argument("--yes", action="store_true")
    p_hs.set_defaults(func=_cmd_harden_satellite)

    p_iac = sub.add_parser("iac")
    iac_sub = p_iac.add_subparsers(dest="iac_cmd", required=True)

    p_exp = iac_sub.add_parser("export")
    p_exp.add_argument("--file", default=str(DEFAULT_IAC_FILE))
    p_exp.add_argument("--env-file", default=str(DEFAULT_NET_ENV))
    p_exp.set_defaults(func=_cmd_iac_export)

    p_val = iac_sub.add_parser("validate")
    p_val.add_argument("--file", default=str(DEFAULT_IAC_FILE))
    p_val.add_argument("--env-file", default=str(DEFAULT_NET_ENV))
    p_val.add_argument("--check-env", action="store_true")
    p_val.set_defaults(func=_cmd_iac_validate)

    for alias in ("plan", "diff"):
        p_pl = iac_sub.add_parser(alias)
        p_pl.add_argument("--file", default=str(DEFAULT_IAC_FILE))
        p_pl.add_argument("--env-file", default=str(DEFAULT_NET_ENV))
        p_pl.add_argument("--section", choices=("system", "easymesh", "lan", "dhcp", "wifi", "nat", "access_control", "qos", "wan"))
        p_pl.set_defaults(func=_cmd_iac_plan)

    p_app = iac_sub.add_parser("apply")
    p_app.add_argument("--file", default=str(DEFAULT_IAC_FILE))
    p_app.add_argument("--env-file", default=str(DEFAULT_NET_ENV))
    p_app.add_argument("--section", choices=("system", "easymesh", "lan", "dhcp", "wifi", "nat", "access_control", "qos", "wan"))
    p_app.add_argument("--include-wan", action="store_true")
    p_app.add_argument("--include-satellites", action="store_true")
    p_app.add_argument("--yes", action="store_true")
    p_app.set_defaults(func=_cmd_iac_apply)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except TPLinkAPIError as exc:
        print(f"TP-Link API error: {exc}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
