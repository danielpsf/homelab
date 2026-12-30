#!/usr/bin/env python3
"""Render srv2/files/adguard/conf/AdGuardHome.yaml from template and srv2/.env."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
TEMPLATE_FILE = ROOT / "files" / "adguard" / "AdGuardHome.yaml.tmpl"
OUTPUT_FILE = ROOT / "files" / "adguard" / "conf" / "AdGuardHome.yaml"


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        raise FileNotFoundError(f"Missing env file: {path}")
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def hash_password(username: str, password: str) -> str:
    try:
        import bcrypt  # type: ignore[import-not-found]

        return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=10)).decode("ascii")
    except ImportError:
        pass

    if shutil.which("htpasswd"):
        result = subprocess.run(
            ["htpasswd", "-niB", username],
            input=f"{password}\n",
            text=True,
            capture_output=True,
            check=True,
        )
        return result.stdout.strip().split(":", 1)[1]

    if shutil.which("docker"):
        result = subprocess.run(
            ["docker", "run", "--rm", "-i", "httpd:2.4-alpine", "htpasswd", "-niB", username],
            input=f"{password}\n",
            text=True,
            capture_output=True,
            check=True,
        )
        return result.stdout.strip().split(":", 1)[1]

    raise RuntimeError(
        "No bcrypt generator found. Install python3-bcrypt, apache2-utils (htpasswd), or Docker."
    )


def yaml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def main() -> int:
    force = "--force" in sys.argv[1:]
    if OUTPUT_FILE.exists() and not force:
        print(f"{OUTPUT_FILE} already exists; skipping (use --force to overwrite).")
        return 0

    env = load_env(ENV_FILE)
    username = env.get("ADGUARD_ADMIN_USER", "admin").strip()
    password = env.get("ADGUARD_ADMIN_PASSWORD", "")
    if not username:
        print("ADGUARD_ADMIN_USER must not be empty.", file=sys.stderr)
        return 1
    if not password:
        print("ADGUARD_ADMIN_PASSWORD must be set in srv2/.env.", file=sys.stderr)
        return 1

    domain = env.get("DOMAIN", "danielpsf.net").strip() or "danielpsf.net"
    try:
        lan_ip = IPv4Address(env.get("LAN_IPV4", "").strip())
        lan_network = IPv4Network((lan_ip, 24), strict=False)
        if lan_ip in (lan_network.network_address, lan_network.broadcast_address) or lan_ip.is_loopback:
            raise ValueError
        tailscale_ip = IPv4Address(env.get("TAILSCALE_IPV4", "").strip() or "127.0.0.1")
        if tailscale_ip.is_loopback:
            tailscale_ip = lan_ip
    except ValueError:
        print("Check LAN_IPV4 (required /24 host) and TAILSCALE_IPV4 in srv2/.env.", file=sys.stderr)
        return 1
    password_hash = hash_password(username, password)
    rendered = (
        TEMPLATE_FILE.read_text(encoding="utf-8")
        .replace("__ADGUARD_ADMIN_USER__", yaml_escape(username))
        .replace("__ADGUARD_PASSWORD_HASH__", yaml_escape(password_hash))
        .replace("__ADGUARD_DOMAIN__", yaml_escape(domain))
        .replace("__ADGUARD_LAN_NETWORK__", str(lan_network))
        .replace("__ADGUARD_LAN_IPV4__", str(lan_ip))
        .replace("__ADGUARD_TAILSCALE_IPV4__", str(tailscale_ip))
    )

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".AdGuardHome.", suffix=".tmp", dir=OUTPUT_FILE.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
        os.replace(tmp_path, OUTPUT_FILE)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    print(f"Wrote {OUTPUT_FILE} (mode 0600).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
