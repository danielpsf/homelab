"""Register an already paired wired satellite. Never change membership or credentials."""
from copy import deepcopy
import hashlib
import json
from ipaddress import IPv4Address, IPv4Network
import os
from pathlib import Path
from types import SimpleNamespace
import re
import subprocess
import tempfile

from tplink_core import easymesh_mac_matches, load_env_file, normalize_mac


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def one(rows, message):
    require(len(rows) == 1, message)
    return rows[0]


def table(response):
    require(response.get("success") and isinstance(response.get("data"), list),
            "Incomplete controller response. Check the mesh and DHCP tables.")
    return response["data"]


def identify(mac, rows, key="mac"):
    return [r for r in rows if easymesh_mac_matches(mac, r.get(key, ""))]


def check_lease(mac, leases):
    lease = one(identify(mac, leases, "macaddr"), "Expected one matching DHCP lease.")
    remaining = str(lease.get("leasetime", ""))
    require(remaining.lower() == "permanent" or
            (re.fullmatch(r"\d+:[0-5]?\d:[0-5]?\d", remaining) and any(map(int, remaining.split(":")))),
            "Wait for an active DHCP lease.")
    ip = str(IPv4Address(lease["ipaddr"]))
    require(sum(r.get("ipaddr") == ip for r in leases) == 1, "Conflicting DHCP leases.")
    return ip, normalize_mac(lease["macaddr"])


def pi(*args):
    try:
        result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "srv2", *args],
                                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        raise SystemExit("Pi LAN check unavailable.") from None
    require(result.returncode == 0, "Pi LAN check failed or address occupied. Check srv2 eth0.")
    return result.stdout


def confirm_neighbor(ip, mac):
    pi("ping", "-I", "eth0", "-c", "2", "-W", "1", ip)
    match = re.search(r"\blladdr ([0-9a-fA-F:]{17})\b", pi("ip", "neigh", "show", ip, "dev", "eth0"))
    require(match and normalize_mac(match[1]) == mac, "Pi neighbor differs from DHCP hardware address.")


def next_ip(network, desired, nodes, leases):
    dhcp = desired["dhcp"]
    pool = (IPv4Address(dhcp["pool_start"]), IPv4Address(dhcp["pool_end"]))
    require(dhcp["enabled"] and pool[0] in network and pool[1] in network and pool[0] <= pool[1],
            "Check LAN and DHCP pool settings.")
    used = {r.get("ip") for r in nodes + desired["easymesh"]["nodes"] + dhcp["reservations"]}
    used.update(r.get("ipaddr") for r in leases)
    used.update([desired["lan"]["ip"], dhcp.get("gateway"), dhcp.get("primary_dns"), dhcp.get("secondary_dns")])
    for i in range(5, 10):
        if network[i] < pool[0] and str(network[i]) not in used:
            return str(network[i])
    raise SystemExit("No free infrastructure address in .5–.9.")


def inventory(cli, desired, client):
    live = cli._extract_live_state(client)
    nodes = live["easymesh"]["nodes"]
    known = desired["easymesh"]["nodes"]
    require(live["easymesh"]["enabled"], "EasyMesh is disabled.")
    for node in nodes + known:
        require(node["mac"] and len(identify(node["mac"], nodes)) == 1 and
                len(identify(node["mac"], known)) <= 1, "Missing or ambiguous mesh identity.")
    extras = [n for n in nodes if not identify(n["mac"], known)]
    expected = deepcopy(desired)
    expected["easymesh"]["nodes"].extend(extras)
    drift = cli._plan_sections(expected, live)
    require(not drift, "Resolve existing drift first: " + ", ".join(drift))
    return live, extras


def stage(cli, original, node, reservation):
    """Preserve existing placeholders, custom fields and unreferenced environment entries."""
    doc = deepcopy(original)
    env = load_env_file(cli.DEFAULT_NET_ENV)
    additions = []
    suffix = cli._slugify(node["name"])
    for record, key, section, field in (
        (node, "TPLINK_MAC_MESH_" + suffix, "easymesh", "nodes"),
        (reservation, "TPLINK_MAC_DHCP_" + cli._slugify(reservation["ip"]), "dhcp", "reservations"),
    ):
        require(key not in env and key not in os.environ, "Conflicting inventory placeholder. Review private files.")
        env[key] = normalize_mac(record["mac"])
        additions.append(f"{key}={env[key]}\n")
        doc[section][field].append(dict(record, mac="${" + key + "}"))
    require(not cli.validate_iac_doc(doc, env), "Proposed private inventory did not pass validation.")
    return doc, env, "".join(additions).encode()


def save(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(content)
    os.replace(out.name, path)


def checked_plan_id(args, node, hardware, current, target, name):
    identity = [normalize_mac(node["mac"]), hardware, current, target, name,
                args.location.strip(), node["model"], node["location"]]
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    require(args.plan_id is None or digest == args.plan_id,
            "Satellite plan changed. Review a new dry run before applying.")
    return digest


def run(cli, args):
    y, e = cli.DEFAULT_IAC_FILE, cli.DEFAULT_NET_ENV
    for path in (y, e):
        require(path.is_file() and not path.is_symlink() and not path.stat().st_mode & 0o077 and
                not any((p / ".git").exists() for p in path.resolve().parents),
                "Use private 0600 inventory files outside Git.")
    originals = {p: p.read_bytes() for p in (y, e)}
    doc, desired = cli._load_and_resolve_iac(SimpleNamespace(file=y, env_file=e))
    resolved, _ = cli.substitute_vars(doc, load_env_file(e))
    require(resolved == desired, "Private file values differ from runtime overrides.")
    network = IPv4Network((desired["lan"]["ip"], desired["lan"]["netmask"]), strict=False)
    require(network.prefixlen == 24 and network.is_private, "Expected a private /24 LAN.")
    with cli.make_client() as client:
        live, extras = inventory(cli, desired, client)
        if args.cmd == "discover":
            return {"status": "discovered", "new_nodes": [
                {k: n[k] for k in ("model", "ip", "role", "expected_backhaul")} for n in extras]}
        location = args.location.strip()
        name = (getattr(args, "name", None) or location).strip()
        require(location and name.isprintable() and ";" not in name and ";" not in location and
                len(name.encode()) <= 32 and "${" not in name and
                (name == location or name.endswith(" - " + location)), "Use a short location or 'Prefix - Location'.")
        matches = [n for n in desired["easymesh"]["nodes"] if n["name"].casefold() == location.casefold()
                   or n["name"].casefold().endswith(" - " + location.casefold())]
        if matches:
            require(not extras, "Location already assigned. Choose a unique location.")
            node = one(matches, "Ambiguous location.")
            require(not getattr(args, "name", None) or node["name"] == name,
                    "A different name already owns this location.")
        else:
            require(args.cmd == "onboard", "Location absent from private inventory.")
            node = one(extras, "Expected exactly one new paired satellite. Check discover.")
        require(node["role"] == "satellite_router", "Expected a satellite.")
        raw = table(client.read("/admin/easymesh_network?form=get_mesh_device_list_all"))
        require(len(raw) == len(live["easymesh"]["nodes"]) and
                all(len(identify(n["mac"], raw)) == 1 for n in live["easymesh"]["nodes"]),
                "Mesh membership changed. Rediscover.")
        detail = one(identify(node["mac"], raw), "Satellite disappeared.")
        speed = int(detail.get("link_speed_wire") or 0) // 1024
        require(str(detail.get("status")).lower() in ("connected", "online", "up", "on", "true", "1") and
                detail.get("connect_type") == "wire" and speed > 0, "Satellite must be online and wired.")
        leases = table(client.load("/admin/dhcps?form=client"))
        current, mac = check_lease(node["mac"], leases)
        require(IPv4Address(current) in network.hosts(), "Lease is outside the LAN.")
        result = {"name": node["name"] if matches else name, "model": node["model"],
                  "lease_ip": current, "reported_ip": detail.get("ip"), "wired_mbps": speed}
        reservations = identify(mac, live["dhcp"]["reservations"])
        if matches:
            row = one(reservations, "Expected one reservation.")
            require(row["enable"] and row["ip"] == node["ip"] and normalize_mac(row["mac"]) == mac,
                    "Reservation mismatch.")
            if args.cmd == "verify":
                require(current == row["ip"], "Reservation saved. Wait for DHCP renewal and retry verify.")
                confirm_neighbor(current, mac)
            else:
                result["plan_id"] = checked_plan_id(args, node, mac, current, row["ip"], node["name"])
            return dict(result, status="verified" if args.cmd == "verify" else "already_managed", ip=row["ip"])
        require(not reservations, "New device already has a reservation. Reconcile manually.")
        require(detail.get("ip") == current and sum(n.get("ip") == current for n in raw) == 1,
                "New satellite topology and lease disagree.")
        require(IPv4Address(desired["dhcp"]["pool_start"]) <= IPv4Address(current) <=
                IPv4Address(desired["dhcp"]["pool_end"]), "New satellite needs a dynamic pool address.")
        target = next_ip(network, desired, raw, leases)
        result["plan_id"] = checked_plan_id(args, node, mac, current, target, name)
        node = dict(node, name=name, ip=target)
        entry = dict(hostname=node["model"], ip=target, mac=mac, comment=node["model"], enable=True)
        proposed, env, additions = stage(cli, doc, node, entry)
        if not args.yes:
            return dict(result, status="dry_run", ip=target)
        confirm_neighbor(current, mac)
        pi("sudo", "-n", "arping", "-D", "-c", "3", "-w", "5", "-I", "eth0", target)
        fresh = table(client.load("/admin/dhcps?form=client"))
        require(check_lease(node["mac"], fresh) == (current, mac) and
                next_ip(network, desired, raw, fresh) == target, "Lease table changed. Rediscover.")
        require(all(p.read_bytes() == v for p, v in originals.items()), "Inventory changed. Rediscover.")
        backup = Path(tempfile.mkdtemp(prefix="before-onboard-", dir=y.parent))
        for p, content in originals.items():
            save(backup / p.name, content)
        try:
            if detail["name"] != name:
                client.write("/admin/easymesh_network?form=mesh_sclient_detail",
                             dict(mac=node["mac"], name=name, location=node["location"]))
            client.insert("/admin/dhcps?form=reservation", dict(entry, enable="on"), index=0)
            after = cli._extract_live_state(client)
            row = one(identify(mac, after["dhcp"]["reservations"]), "Reservation missing after write.")
            require(row["enable"] and row["ip"] == target and row["mac"] == mac, "Reservation readback failed.")
            proposed["dhcp"]["reservations"][-1].update(hostname=row["hostname"], comment=row["comment"])
            expected, _ = cli.substitute_vars(proposed, env)
            require(not cli._plan_sections(expected, after) and not cli.validate_iac_doc(proposed, env),
                    "Controller readback differs from plan.")
            require(all(p.read_bytes() == v for p, v in originals.items()), "Inventory changed during onboarding.")
            payload = cli._require_yaml().safe_dump(proposed, sort_keys=False, allow_unicode=True).encode()
            separator = b"" if originals[e].endswith(b"\n") else b"\n"
            save(e, originals[e] + separator + additions)
            save(y, payload)
        except (Exception, SystemExit) as error:
            raise SystemExit(f"Onboarding may be partial. Compare controller with backup {backup} before retrying.") from error
        return dict(result, status="reserved", ip=target, backup=str(backup))
