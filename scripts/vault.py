"""Bitwarden secure-note snapshots. Never print notes, secrets or CLI errors."""
import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
MESH = ("credentials.env", "network.env", "easymesh.yaml")
SCOPES = {"mesh": MESH, "srv2": (".env",), "srv1": (".env",),
          "terraform": ("terraform.tfvars",), "portainer": ("portainer_admin_password",),
          "wazuh": ("internal_users.yml",)}


def bw(*args, payload=None):
    result = subprocess.run(["bw", *args, "--nointeraction"], capture_output=True,
                            input=payload if payload is not None else b"", timeout=90)
    if result.returncode:
        raise SystemExit(f"Bitwarden {args[0]} failed. Check session and connectivity.")
    return result.stdout


def validate(scope, files):
    if not isinstance(files, dict) or set(files) != set(SCOPES[scope]):
        raise SystemExit("Unexpected file set")
    for value in files.values():
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise SystemExit("Invalid or empty input")
    if scope == "mesh":
        import yaml
        doc = yaml.safe_load(files["easymesh.yaml"])
        if not all(k in doc for k in ("controller", "wifi", "dhcp", "easymesh")):
            raise SystemExit("Incomplete network configuration")
        if "TPLINK_ROUTER_PASSWORD=" not in files["credentials.env"]:
            raise SystemExit("Missing router credential")
    return files


def local(scope, directory):
    files = {}
    for name in SCOPES[scope]:
        p = directory / name
        if p.is_symlink() or not p.is_file() or p.stat().st_mode & 0o077:
            raise SystemExit(f"Expected private regular file (0600): {name}")
        files[name] = p.read_bytes().decode()
    return validate(scope, files)


def restore(scope, directory, files):
    validate(scope, files)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise SystemExit("Use a private directory (0700)")
    for name in files:
        dest = directory / name
        if dest.is_symlink() or dest.exists():
            raise SystemExit("Restore requires a fresh destination")
    for name, value in files.items():
        with os.fdopen(os.open(directory / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(value.encode())


def get_note(scope, create=None):
    title = "Homelab / " + scope + " / v1"
    matches = [i for i in json.loads(bw("list", "items", "--search", title))
               if i["name"] == title and not i.get("deletedDate")]
    if not matches and create is not None:
        note = json.dumps(validate(scope, create), ensure_ascii=False)
        if len(note.encode()) > 9500:
            raise SystemExit("Snapshot too large for one note")
        item = {"type": 2, "name": title, "secureNote": {"type": 0}, "notes": note}
        created = json.loads(bw("create", "item", payload=base64.b64encode(json.dumps(item).encode())))
        bw("sync")
        matches = [json.loads(bw("get", "item", created["id"]))]
    if len(matches) != 1 or matches[0]["type"] != 2 or matches[0].get("organizationId"):
        raise SystemExit("Expected one personal secure note")
    return validate(scope, json.loads(matches[0]["notes"]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("seed", "check", "restore", "targets", "run"))
    parser.add_argument("scope", choices=SCOPES)
    parser.add_argument("--dir", type=Path)
    parser.add_argument("--stdin", action="store_true")
    args, extra = parser.parse_known_args()
    if extra and args.action != "run":
        parser.error("Unexpected arguments")
    if not os.environ.get("BW_SESSION"):
        raise SystemExit("Unlock the Bitwarden CLI first")
    bw("sync")
    scope = args.scope
    if args.action == "targets":
        if scope != "mesh":
            parser.error("Targets require mesh")
        import ipaddress
        import yaml
        nodes = yaml.safe_load(get_note(scope)["easymesh.yaml"])["easymesh"]["nodes"]
        targets = []
        for i, node in enumerate(nodes, 1):
            ip = ipaddress.IPv4Address(node["ip"])
            if not ip.is_private:
                raise SystemExit("Expected private mesh address")
            group = "lan" if node["role"] == "main_router" else "mesh"
            targets.append(f"{ip};Mesh {i};local;{group};icmp")
        dest = ROOT / "srv2/files/prometheus/mesh-private.yaml"
        with tempfile.NamedTemporaryFile(mode="w", dir=dest.parent, delete=False) as f:
            yaml.safe_dump([{"targets": targets}], f)
        os.replace(f.name, dest)
        print("Private targets rendered:", len(targets))
        return
    if args.action == "run":
        if scope != "mesh" or not extra or extra[0] not in ("status","topology","clients","satellites","logs","iac"):
            parser.error("Choose a mesh query or iac plan/validate")
        if extra[0] == "iac" and extra[1:] not in (["plan"], ["validate", "--check-env"]):
            parser.error("Only iac plan or iac validate --check-env is supported")
        with tempfile.TemporaryDirectory() as tmp:
            restore(scope, Path(tmp), get_note(scope))
            env = {k:v for k,v in os.environ.items() if not k.startswith(("BW_", "TPLINK_"))}
            env["TPLINK_CONFIG_DIR"] = tmp
            import sys
            raise SystemExit(subprocess.call([sys.executable, "-B", str(ROOT/"skills/tplink-easymesh/scripts/tplink_mesh.py"), *extra], env=env))
    if args.action == "restore":
        if not args.dir or any((p/".git").exists() for p in [args.dir.resolve(), *args.dir.resolve().parents]):
            parser.error("Restore to a private directory outside Git")
        restore(scope, args.dir, get_note(scope))
    else:
        if args.stdin and len(SCOPES[scope]) == 1:
            import sys
            files = validate(scope, {SCOPES[scope][0]: sys.stdin.buffer.read().decode()})
        elif args.dir:
            files = local(scope, args.dir)
        else:
            parser.error("Specify --dir or use --stdin for a single file")
        if get_note(scope, files if args.action == "seed" else None) != files:
            raise SystemExit("Vault and input differ. Existing note preserved.")
    print(scope, args.action, "verified")


if __name__ == "__main__":
    main()
