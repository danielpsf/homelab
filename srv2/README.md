# srv2 — Brazil Raspberry Pi

Docker Compose stack (`name: homelab-srv2`) running on a USB-booted Debian 13 (Trixie, `arm64`) Raspberry Pi in Brazil. Provides family-safe DNS filtering, local metrics retention, internet quality monitoring, and a Tailscale subnet router / jump host.

## Services

| Service | Purpose | Exposure | Host Port |
|---------|---------|----------|-----------|
| **cloudflared** | Cloudflare Tunnel (`homelab-srv2`) | Outbound only | - |
| **adguardhome** | Family-safe DNS filtering + DoH/DoT upstreams | `https://adguard-br.danielpsf.net` (Access OTP) | `53/tcp`, `53/udp`, `127.0.0.1:3000` |
| **adguard-exporter** | AdGuard Home Prometheus exporter | Internal (`monitoring`) | - |
| **victoriametrics** | Single-node TSDB + Prometheus scraper (12-month retention, 256 MB cap) | Tailscale IP only | `${TAILSCALE_IPV4:-127.0.0.1}:8428` |
| **grafana** | Dashboards (internet quality, AdGuard DNS, Pi health) | `https://grafana-br.danielpsf.net` (Access OTP) | `127.0.0.1:3001` |
| **node-exporter** | Host CPU, memory, disk, USB I/O, network, temperature | Internal (`monitoring`) | - |
| **blackbox-exporter** | ICMP (`pinghosts.yaml`) and HTTP probes | Internal (`monitoring`) | - |
| **speedtest-exporter** | Periodic bandwidth, ping, and jitter tests (every 30m) | Internal (`monitoring`) | - |

> **Note on `adguard-exporter`:** `ebrianne/adguard-exporter:latest` publishes `linux/arm64` images but has not been updated upstream since 2022-02-12. On first startup, confirm it scrapes `adguardhome:3000` with `adguard_port=3000` (if the binary predates that flag, pass `adguard_hostname=adguardhome:3000` instead).

## Hardware & USB Boot Notes

- Boot order is enforced as `BOOT_ORDER=0xf14` (USB first, SD fallback) by `scripts/bootstrap-host.sh`.
- Some Seagate USB-to-SATA bridges (`0bc2:2322`) trigger UAS resets under Linux. `bootstrap-host.sh` checks `dmesg` for resets; if seen, add `usb-storage.quirks=0bc2:2322:u` to `/boot/firmware/cmdline.txt` and reboot.
- Verify USB disk I/O and CPU temperatures in the `Raspberry Pi Host Health (srv2)` Grafana dashboard.

## Host Bootstrap

On the fresh Pi:

```bash
sudo ./scripts/bootstrap-host.sh
```

The script is idempotent and configures:
- Bootloader order check (`BOOT_ORDER=0xf14`) and `dmesg` UAS check
- `systemd-resolved` `DNSStubListener=no` (frees port 53)
- Docker Engine + Compose plugin, `apache2-utils`, `ethtool`, `jq`, `ufw`
- `docker` group membership for `${SUDO_USER:-daniel}`
- Tailscale, IPv4/IPv6 forwarding (`/etc/sysctl.d/99-tailscale.conf`), and persistent `ethtool` UDP GRO forwarding tuning
- UFW firewall: deny incoming, allow `22/tcp`, allow `53/{tcp,udp}` from `192.168.0.0/24` and `100.64.0.0/10`, allow in on `tailscale0`

## Tailscale Jump Host & Cross-Site Metrics

Bring up Tailscale as a subnet router and SSH jump host for the Brazil LAN:

```bash
sudo tailscale up --ssh --advertise-routes=192.168.0.0/24
```

Approve the subnet route in the Tailscale admin console, then record the Pi's `100.x.y.z` IPv4:
1. Set `TAILSCALE_IPV4=<pi-tailscale-ip>` in `srv2/.env` and recreate `victoriametrics`.
2. Replace `SRV2_TAILSCALE_IP` in `../srv1/files/grafana/provisioning/datasources/datasource.yml` so `srv1` Grafana queries `srv2` directly over the tailnet.

## AdGuard Home Setup

`files/adguard/AdGuardHome.yaml.tmpl` enforces:
- DNS-over-HTTPS / DNS-over-TLS family-safe upstreams (Cloudflare for Families + Quad9) in `parallel` mode
- DNSSEC, optimistic caching (8 MB), parental control, safe browsing, and SafeSearch across major engines
- Blocklists: AdGuard DNS filter, OISD Big, OISD NSFW, URLHaus Malware, and Phishing Army
- 7-day (`168h`) query log and statistics retention
- Web UI bound to `0.0.0.0:3000` (reachable by `cloudflared`, `adguard-exporter`, and host `127.0.0.1:3000`)

Render the live config (gitignored, mode `0600`) after filling `srv2/.env`:

```bash
cp .env.sample .env
# Edit .env with CLOUDFLARE_TUNNEL_TOKEN, ADGUARD_ADMIN_PASSWORD, GRAFANA_ADMIN_PASSWORD
./scripts/render-adguard-config.py
```

The script reads `ADGUARD_ADMIN_PASSWORD` without printing it, generates a bcrypt hash (via `python3-bcrypt`, `htpasswd`, or `httpd:2.4-alpine`), and writes `files/adguard/conf/AdGuardHome.yaml`. Re-run with `--force` to regenerate.

## Provision Cloudflare Tunnel (from repo root)

```bash
# In terraform/, apply srv2 resources (defined in terraform/srv2.tf):
tofu plan -target=random_id.srv2_tunnel_secret \
  -target=cloudflare_zero_trust_tunnel_cloudflared.srv2 \
  -target=cloudflare_zero_trust_tunnel_cloudflared_config.srv2 \
  -target=cloudflare_dns_record.srv2_tunnel \
  -target=cloudflare_zero_trust_access_application.srv2_apps

# Extract tunnel token into srv2/.env (never commit or paste in logs):
tofu output -raw srv2_tunnel_token
```

## Start the Stack

```bash
cd srv2
docker compose up -d
docker compose ps
```

## Dashboards

Pre-provisioned from `files/grafana/provisioning/dashboards/`:
- **Brazil Internet Quality** — speedtest download/upload/ping/jitter, ICMP RTT & loss (TP-Link router, NIC.br IX.br SP, Cloudflare GRU, Google GRU), HTTP probes (`globo.com`, `uol.com.br`, `danielpsf.net`, `tolon.danielpsf.net`)
- **AdGuard Home DNS Overview** — running/protection status, queries, blocked count & ratio, parental/safebrowsing/safesearch blocks, top domains/clients, query types
- **Raspberry Pi Host Health (srv2)** — CPU, memory, root `/`, load average, USB disk I/O, network RX/TX, CPU temperature, uptime

VictoriaMetrics stores 12 months of metrics with `-memory.allowedBytes=256MB` and scrapes all targets via `-promscrape.config=/etc/prometheus/prometheus.yml`.
