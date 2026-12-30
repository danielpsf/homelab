#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run this script as root (sudo $0)." >&2
  exit 1
fi

TARGET_USER="${SUDO_USER:-daniel}"
if ! id "${TARGET_USER}" >/dev/null 2>&1; then
  echo "Warning: user '${TARGET_USER}' does not exist; skipping docker group membership." >&2
  TARGET_USER=""
fi

echo "==> Checking Raspberry Pi bootloader order"
if command -v vcgencmd >/dev/null 2>&1; then
  CURRENT_BOOT_ORDER="$(vcgencmd bootloader_config | awk -F= '/^BOOT_ORDER=/{print $2}' || true)"
  echo "Current BOOT_ORDER=${CURRENT_BOOT_ORDER:-unknown}"
  if [[ "${CURRENT_BOOT_ORDER}" != "0xf14" ]]; then
    if command -v rpi-eeprom-config >/dev/null 2>&1; then
      TMP_CFG="$(mktemp)"
      rpi-eeprom-config > "${TMP_CFG}"
      if grep -q '^BOOT_ORDER=' "${TMP_CFG}"; then
        sed -i 's/^BOOT_ORDER=.*/BOOT_ORDER=0xf14/' "${TMP_CFG}"
      else
        echo 'BOOT_ORDER=0xf14' >> "${TMP_CFG}"
      fi
      echo "Updating EEPROM BOOT_ORDER to 0xf14 (USB first, then SD)..."
      rpi-eeprom-config --apply "${TMP_CFG}"
      rm -f "${TMP_CFG}"
    else
      echo "Warning: rpi-eeprom-config not found; set BOOT_ORDER=0xf14 manually." >&2
    fi
  fi
else
  echo "vcgencmd not available; skipping bootloader check."
fi

echo "==> Checking kernel log for UAS resets on Seagate bridge 0bc2:2322"
if dmesg 2>/dev/null | grep -Eqi '(0bc2:2322.*(uas|reset)|uas_eh_abort_handler|uas.*reset)'; then
  echo "WARNING: UAS resets detected in dmesg. Consider usb-storage.quirks=0bc2:2322:u in /boot/firmware/cmdline.txt." >&2
else
  echo "No UAS resets detected in dmesg."
fi

echo "==> Installing base packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends \
  apache2-utils \
  ca-certificates \
  certbot \
  curl \
  ethtool \
  jq \
  python3-certbot-dns-cloudflare \
  ufw

echo "==> Checking systemd-resolved DNSStubListener on port 53"
if systemctl is-active --quiet systemd-resolved; then
  RESOLVED_DROPIN="/etc/systemd/resolved.conf.d/99-adguard-no-stub.conf"
  if [[ ! -f "${RESOLVED_DROPIN}" ]]; then
    mkdir -p "$(dirname "${RESOLVED_DROPIN}")"
    cat > "${RESOLVED_DROPIN}" <<'EOF'
[Resolve]
DNSStubListener=no
EOF
    systemctl restart systemd-resolved
    echo "Disabled systemd-resolved DNSStubListener."
  else
    echo "DNSStubListener drop-in already present."
  fi
else
  echo "systemd-resolved not active; port 53 stub check skipped."
fi

echo "==> Installing Docker Engine + Compose plugin"
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker

if [[ -n "${TARGET_USER}" ]]; then
  if ! id -nG "${TARGET_USER}" | tr ' ' '\n' | grep -qx docker; then
    usermod -aG docker "${TARGET_USER}"
    echo "Added ${TARGET_USER} to docker group (re-login required for shell access)."
  fi
fi

echo "==> Installing Tailscale"
if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
systemctl enable --now tailscaled

echo "==> Configuring IP forwarding for Tailscale subnet routing"
SYSCTL_FILE="/etc/sysctl.d/99-tailscale.conf"
cat > "${SYSCTL_FILE}" <<'EOF'
net.ipv4.ip_forward = 1
net.ipv6.conf.all.forwarding = 1
EOF
sysctl --system >/dev/null

echo "==> Enabling UDP GRO forwarding on default route interface"
DEFAULT_IFACE="$(ip -o route show to default | awk '{print $5; exit}' || true)"
if [[ -n "${DEFAULT_IFACE}" ]]; then
  ethtool -K "${DEFAULT_IFACE}" rx-udp-gro-forwarding on rx-gro-list off || true
  UNIT_FILE="/etc/systemd/system/tailscale-udp-gro.service"
  cat > "${UNIT_FILE}" <<EOF
[Unit]
Description=Tune UDP GRO forwarding for Tailscale subnet routing
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/sbin/ethtool -K ${DEFAULT_IFACE} rx-udp-gro-forwarding on rx-gro-list off
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable tailscale-udp-gro.service
else
  echo "Warning: could not determine default route interface; skipping ethtool tuning." >&2
fi

echo "==> Configuring UFW firewall"
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp comment 'SSH'
ufw allow from 192.168.0.0/24 to any port 53 proto tcp comment 'DNS LAN TCP'
ufw allow from 192.168.0.0/24 to any port 53 proto udp comment 'DNS LAN UDP'
ufw allow from 192.168.0.0/24 to any port 80 proto tcp comment 'Local HTTP redirect LAN'
ufw allow from 192.168.0.0/24 to any port 443 proto tcp comment 'Local HTTPS & DoH LAN TCP'
ufw allow from 192.168.0.0/24 to any port 443 proto udp comment 'AdGuard DoH LAN UDP'
ufw allow from 192.168.0.0/24 to any port 853 proto tcp comment 'AdGuard DoT LAN TCP'
ufw allow from 192.168.0.0/24 to any port 853 proto udp comment 'AdGuard DoQ LAN UDP'
ufw allow from 100.64.0.0/10 to any port 53 proto tcp comment 'DNS Tailscale TCP'
ufw allow from 100.64.0.0/10 to any port 53 proto udp comment 'DNS Tailscale UDP'
ufw allow from 100.64.0.0/10 to any port 80 proto tcp comment 'Local HTTP redirect Tailscale'
ufw allow from 100.64.0.0/10 to any port 443 proto tcp comment 'Local HTTPS & DoH Tailscale TCP'
ufw allow from 100.64.0.0/10 to any port 443 proto udp comment 'AdGuard DoH Tailscale UDP'
ufw allow from 100.64.0.0/10 to any port 853 proto tcp comment 'AdGuard DoT Tailscale TCP'
ufw allow from 100.64.0.0/10 to any port 853 proto udp comment 'AdGuard DoQ Tailscale UDP'
ufw allow in on tailscale0 comment 'Tailscale interface'
ufw --force enable

echo "Bootstrap complete."
