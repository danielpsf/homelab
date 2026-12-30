"""Sync already adopted satellites to srv2. Dry run unless --yes is given."""
import argparse
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

import yaml

TARGETS = Path("files/prometheus/pinghosts.yaml")
PRIVATE = TARGETS.with_name("mesh-private.yaml")
ENV = Path(".env")
KEY = "TPLINK_SATELLITE_HOSTS"
EXPORTER = "tplink-exporter"


def inventory(doc):
    """Only private IPv4 targets and display names may cross the SSH boundary."""
    gateway = ipaddress.IPv4Address(doc["lan"]["ip"])
    net = ipaddress.IPv4Network((gateway, doc["lan"]["netmask"]), strict=False)
    if not any(net.subnet_of(ipaddress.IPv4Network(cidr)) for cidr in
               ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("Expected an RFC1918 LAN")
    roles = {"main_router": "lan", "satellite_router": "mesh"}
    reserved = {r["ip"] for r in doc["dhcp"]["reservations"] if r.get("enable")}
    result = {}
    for node in doc["easymesh"]["nodes"]:
        ip = ipaddress.IPv4Address(node["ip"])
        if ip not in net or ip in (net.network_address, net.broadcast_address) or ip in result:
            raise ValueError("Invalid or duplicate mesh address")
        group = roles[node["role"]]
        if (group == "lan") != (ip == gateway) or (group == "mesh" and str(ip) not in reserved):
            raise ValueError("Inconsistent gateway or unreserved satellite")
        label = node["name"].strip()
        if node.get("model"):
            label += " (" + node["model"] + ")"
        if not node["name"].strip() or ";" in label or not label.isprintable():
            raise ValueError("Invalid target label")
        result[ip] = f"{ip};{label};local;{group};icmp"
    if gateway not in result or len(result) < 2 or doc["controller"]["host"] != str(gateway):
        raise ValueError("Missing controller or satellites")
    return {str(ip): result[ip] for ip in sorted(result)}


def plan(targets, env, desired, private=None):
    groups = yaml.safe_load(targets)
    if not isinstance(groups, list) or not groups:
        raise ValueError("Missing probe groups")
    satellites = [ip for ip, row in desired.items() if row.endswith(";mesh;icmp")]
    seen = set()
    for group in groups:
        for row in group["targets"]:
            ip = row.split(";")[0]
            if row.endswith(";local;mesh;icmp") or row.endswith(";local;lan;icmp") and ip in desired:
                if ip not in desired or ip in seen or row.split(";")[2:] != desired[ip].split(";")[2:]:
                    raise ValueError("Unexpected probe inventory")
                seen.add(ip)
            elif ip in desired:
                raise ValueError("Conflicting probe")
    # Legacy probes stay untouched. Only private discoveries are managed here.
    additions = yaml.safe_load(private) if private is not None else []
    if not isinstance(additions, list):
        raise ValueError("Invalid private discovery file")
    kept = []
    updated = False
    for group in additions:
        rows = []
        for row in group["targets"]:
            ip = row.split(";")[0]
            if ip not in desired or row.split(";")[2:] != desired[ip].split(";")[2:]:
                raise ValueError("Unexpected private target")
            if ip in seen:
                updated = True
                continue
            rows.append(row)
            seen.add(ip)
        if rows:
            kept.append(dict(group, targets=rows))
    missing = [row for ip, row in desired.items() if ip not in seen]
    if missing:
        kept.append({"targets": missing})
    if missing or updated:
        private = yaml.safe_dump(kept, allow_unicode=True, sort_keys=False)
    settings = list(re.finditer(rf"(?m)^[ \t]*(?:export[ \t]+)?{KEY}[ \t]*=(.*)$", env))
    if len(settings) != 1 or not settings[0].group().startswith(KEY + "="):
        raise ValueError("Expected one satellite setting")
    match = settings[0]
    previous = match.group(1).strip().strip("\"'")
    if previous and not set(previous.split(",")) <= set(satellites):
        raise ValueError("Refusing to remove satellite targets")
    value = ",".join(satellites)
    return private, env[:match.start(1)] + value + env[match.end(1):], value


def run(*args, timeout=45):
    return subprocess.run(args, text=True, capture_output=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, check=True).stdout


def check_discovery():
    # Read the active configuration, since editing prometheus.yml alone
    # does not guarantee that VictoriaMetrics has reloaded it.
    bind = run("docker", "port", "victoriametrics", "8428/tcp").strip()
    host, port = bind.rsplit(":", 1)
    host = ipaddress.IPv4Address(host)
    if port != "8428" or host.is_unspecified:
        raise ValueError("Unexpected VictoriaMetrics endpoint")
    config = yaml.safe_load(run("curl", "-fsS", "--noproxy", "*", "--max-time", "8",
                                f"http://{host}:8428/config"))
    job, = [j for j in config["scrape_configs"] if j["job_name"] == "ping"]
    files = [name for source in job["file_sd_configs"] for name in source["files"]]
    if files.count(TARGETS.name) != 1 or files.count("mesh-*.yaml") != 1 or PRIVATE.name in files:
        raise ValueError("Check active probe discovery sources")
    run("git", "check-ignore", "-q", "--", str(PRIVATE))
    # Even UID 0 cannot bypass file permissions after Compose drops all capabilities.
    pid = int(run("docker", "inspect", "--format", "{{.State.Pid}}", "victoriametrics"))
    status = Path(f"/proc/{pid}/status").read_text()
    uid = int(next(line for line in status.splitlines() if line.startswith("Uid:")).split()[2])
    if uid == os.geteuid():
        return 0o600
    if uid == 0 and "Gid:" in status and int(next(line for line in status.splitlines() if line.startswith("Gid:")).split()[2]) == 0:
        return 0o640
    raise ValueError("Unexpected VictoriaMetrics identity")


def atomic(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            if path == PRIVATE and mode == 0o640:
                run("sudo", "-n", "chgrp", "0", str(temp))
            os.fchmod(out.fileno(), mode)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def recreate():
    run("docker", "compose", "up", "-d", "--no-deps", "--pull", "never",
        "--force-recreate", EXPORTER, timeout=100)


def healthy(metrics, ips):
    up = set()
    for line in metrics.splitlines():
        if line.startswith("tplink_mesh_node_up{") and float(line.split()[-1]) == 1:
            match = re.search(r'(?:\{|,)ip="([0-9.]+)"[,}]', line)
            if match:
                up.add(match[1])
    return up == set(ips) and bool(re.search(
        r"(?m)^tplink_exporter_scrape_success(?:\{[^\n]*\})? 1(?:\.0+)?$", metrics))


def probes_ready(ips):
    bind = run("docker", "port", "victoriametrics", "8428/tcp").strip()
    response = json.loads(run("curl", "-fsSG", "--noproxy", "*", "--max-time", "8",
                              f"http://{bind}/api/v1/query", "--data-urlencode",
                              'query=probe_success{job="ping"}'))
    up = {row["metric"]["instance"] for row in response["data"]["result"]
          if float(row["value"][1]) == 1}
    return set(ips) <= up


def verify(ips, value):
    for ip in ips:
        run("ping", "-c", "2", "-W", "2", ip, timeout=8)
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        try:
            if run("docker", "exec", EXPORTER, "printenv", KEY).strip() == value:
                metrics = run("docker", "exec", EXPORTER, "python3", "-c",
                              "from urllib.request import urlopen; "
                              "print(urlopen('http://localhost:9721/metrics', timeout=5).read().decode())",
                              timeout=12)
                if healthy(metrics, ips) and probes_ready(ips):
                    return
        except subprocess.SubprocessError:
            pass
        time.sleep(5)
    raise RuntimeError("Exporter verification timed out")


def sync(desired, apply):
    if any(p.is_symlink() or not p.is_file() for p in (TARGETS, ENV)) or ENV.stat().st_mode & 0o077:
        raise ValueError("Invalid monitoring files")
    if PRIVATE.is_symlink() or (PRIVATE.exists() and not PRIVATE.is_file()):
        raise ValueError("Unsafe private discovery path")
    if set(TARGETS.parent.glob("mesh-*.yaml")) - {PRIVATE}:
        raise ValueError("Multiple discovery sources")
    private_mode = check_discovery()
    original = {PRIVATE: PRIVATE.read_text() if PRIVATE.exists() else None, ENV: ENV.read_text()}
    modes = {p: p.stat().st_mode & 0o777 for p in original if p.exists()}
    targets, env, value = plan(TARGETS.read_text(), original[ENV], desired, original[PRIVATE])
    changed = {p: s for p, s in ((PRIVATE, targets), (ENV, env)) if s != original[p]}
    if targets is not None and (modes.get(PRIVATE) != private_mode or (private_mode == 0o640 and PRIVATE.stat().st_gid != 0)):
        changed[PRIVATE] = targets
    try:
        running = run("docker", "exec", EXPORTER, "printenv", KEY).strip()
    except subprocess.CalledProcessError:
        running = None
    restart = running != value
    print(f"Nodes: {len(desired)}, changed files: {len(changed)}, recreate exporter: {restart}")
    if not apply:
        return
    written = []
    attempted = False
    try:
        for path, data in changed.items():
            if path.is_symlink() or (path.read_text() if path.exists() else None) != original[path]:
                raise RuntimeError("Concurrent edit")
            atomic(path, data, private_mode if path == PRIVATE else 0o600)
            written.append(path)
        if restart:
            run("docker", "compose", "config", "--quiet")
            attempted = True
            recreate()
        verify(desired, value)
    except Exception:
        for path in reversed(written):
            if path.read_text() != changed[path]:
                raise RuntimeError("Concurrent edit during rollback")
            if original[path] is None:
                path.unlink()
            else:
                atomic(path, original[path], modes[path])
        if attempted:
            recreate()
        print("Verification failed. Restored previous files.")
        raise
    print("ICMP and exporter verified.")


def remote(desired, apply):
    try:
        with open("docker-compose.yml") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            sync(desired, apply)
    except Exception:
        raise SystemExit("Pi sync failed. Check monitoring files and exporter state.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--file", type=Path, default=Path.home()/".config/tplink-easymesh/easymesh.yaml")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"skills/tplink-easymesh/scripts"))
    import tplink_mesh
    try:
        if args.file.is_symlink() or args.file.stat().st_mode & 0o077:
            raise ValueError("Expected private IaC")
        doc = yaml.safe_load(args.file.read_text())
        if tplink_mesh.validate_iac_doc(doc):
            raise ValueError("Invalid IaC")
        desired = inventory(doc)
    except Exception:
        parser.error("Invalid private inventory. Check permissions, IaC, LAN and reservations.")
    # Run the same tested code remotely. Never transmit the full YAML or read Pi secrets over SSH.
    payload = Path(__file__).read_text() + f"\nremote({desired!r}, {args.yes!r})\n"
    cmd = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "srv2",
           "cd ~/homelab/srv2 && python3 - --remote"]
    result = subprocess.run(cmd, input=payload, text=True)
    raise SystemExit(result.returncode)


if __name__ == "__main__" and sys.argv[1:] != ["--remote"]:
    main()
