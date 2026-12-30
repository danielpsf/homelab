# srv2 — Brazil Raspberry Pi

Docker Compose stack (`name: homelab-srv2`) running on a USB-booted Debian 13 (Trixie, `arm64`) Raspberry Pi in Brazil. Provides family-safe DNS filtering, local metrics retention, internet quality monitoring, and a Tailscale subnet router / jump host.

## Services

| Service | Purpose | Exposure | Host Port |
|---------|---------|----------|-----------|
| **cloudflared** | Cloudflare Tunnel (`homelab-srv2`) | Outbound only | - |
| **local-proxy** | Split-horizon HTTPS reverse proxy (`grafana-br`, `adguard-br`, `dns-br` DoH) | LAN + Tailscale | `80/tcp`, `443/tcp` |
| **adguardhome** | Family-safe DNS filtering + DoH/DoT/DoQ upstreams | `https://adguard-br.danielpsf.net` (LAN proxy + Access OTP) | `53/tcp`, `53/udp`, `443/udp`, `853/tcp`, `853/udp`, `127.0.0.1:3000` |
| **adguard-exporter** | AdGuard Home Prometheus exporter | Internal (`monitoring`) | - |
| **victoriametrics** | Single-node TSDB + Prometheus scraper (12-month retention, 256 MB cap) | Tailscale IP only | `${TAILSCALE_IPV4:-127.0.0.1}:8428` |
| **grafana** | Dashboards (internet quality, AdGuard DNS, Pi health) | `https://grafana-br.danielpsf.net` (Access OTP) | `127.0.0.1:3001` |
| **node-exporter** | Host CPU, memory, disk, USB I/O, network, temperature | Internal (`monitoring`) | - |
| **blackbox-exporter** | ICMP (`pinghosts.yaml`) and HTTP probes | Internal (`monitoring`) | - |
| **speedtest-exporter** | Periodic bandwidth, ping, and jitter tests (every 30m) | Internal (`monitoring`) | - |
| **loki** | Log store (90-day retention, filesystem TSDB v13) | Internal (`monitoring`) + localhost | `127.0.0.1:3100` |
| **tplink-exporter** | TP-Link EasyMesh controller/satellite metrics + syslog->Loki forwarder + UDP `:5140` listener | Internal (`monitoring`) | - |

See the [network handbook](../docs/network.md) for incident diagnosis, recovery order and vendor references.

## Hardware & USB Boot Notes

- Boot order is enforced as `BOOT_ORDER=0xf14` (USB first, SD fallback) by `scripts/bootstrap-host.sh`.
- Some Seagate USB-to-SATA bridges (`0bc2:2322`) trigger UAS resets under Linux. `bootstrap-host.sh` checks `dmesg` for resets; if seen, add `usb-storage.quirks=0bc2:2322:u` to `/boot/firmware/cmdline.txt` and reboot.
- Verify USB disk I/O and CPU temperatures in the `Raspberry Pi Host Health (srv2)` Grafana dashboard.

## Host Bootstrap

Restore the wired interface’s static address, /24 prefix and gateway from the private inventory. Confirm with `ip -4 address show dev eth0` and `ip route`. The bootstrap script leaves NetworkManager profiles untouched. A DHCP reservation alone cannot change a static address. See the [address migration procedure](../docs/network.md#address-plan) when replacing a running DNS host.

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
- Web UI bound to `0.0.0.0:3000` (reachable by `cloudflared`, `local-proxy`, `adguard-exporter`, and host `127.0.0.1:3000`)
- Split-horizon `user_rules` return `LAN_IPV4` for LAN clients and `TAILSCALE_IPV4` for Tailscale clients on `grafana-br`, `adguard-br`, and `dns-br`, while suppressing `AAAA|HTTPS|SVCB` records with empty `NOERROR` so Cloudflare ECH hints do not break local TLS handshakes

Set `LAN_IPV4` to the wired Pi address in `srv2/.env`. The renderer derives the LAN client range from its /24. An empty or loopback `TAILSCALE_IPV4` makes tailnet answers fall back to the LAN address, which requires a working subnet route. The template does not assign addresses to the host.

### Restore local HTTPS before starting Compose

The proxy serves the LAN and tailnet directly. Cloudflare Access applies only to the tunnel. Keep Grafana and AdGuard authentication enabled and do not forward these ports from the WAN.

1. If `DOMAIN` differs from the sample, replace `danielpsf.net` throughout `files/nginx/default.conf`, including the upstream TLS name. Check that all three names match the AdGuard rules.
2. Restore `fullchain.pem` and `privkey.pem` from private storage into **both** `files/nginx/certs/` and `files/adguard/certs/`. The proxy certificate must cover `grafana-br`, `adguard-br` and `dns-br` under that domain. AdGuard needs the DNS hostname. Grant the unprivileged Nginx container read access to its key via owner or group permissions. Keep keys out of Git and inaccessible to other users.
3. Run `docker compose run --rm --no-deps local-proxy nginx -t` before transferring TCP 443 from AdGuard to the proxy. Start the stack and verify the two admin sites and the DNS endpoint at `/dns-query` from LAN and tailnet clients.
4. On renewal, replace both copies, run `docker compose exec local-proxy nginx -t`, then `docker compose exec local-proxy nginx -s reload`. Restart AdGuard during a maintenance window to load its certificate. Verify the new expiry and DNS resolution.

### Render AdGuard

Render the live config (gitignored, mode `0600`) after filling `srv2/.env`:

```bash
test -e .env || cp .env.sample .env
# Edit .env with LAN_IPV4, TAILSCALE_IPV4, CLOUDFLARE_TUNNEL_TOKEN, ADGUARD_ADMIN_PASSWORD, GRAFANA_ADMIN_PASSWORD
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
- **TP-Link EasyMesh & Wi-Fi (Brazil)** — controller CPU/RAM/WAN/ports, 4 EasyMesh nodes, LAN ping latency and failed probe percentage, satellite security posture (password init / SSH / Telnet), connected clients, Wi-Fi radios & features, and live Loki router logs (`{job="tplink-easymesh"}`)

## Declarative EasyMesh IaC

Use the [vault workflow](../scripts/VAULT.md) from the repository root. The public network example is synthetic. Live exports belong outside Git. Generate private ping targets with `python3 scripts/vault.py targets mesh` before deploying the Prometheus files. Copy the generated file separately to the Pi under `files/prometheus/`. Git ignores it.

The AX72 allows one administrator at a time. During a CLI or browser session the Pi can miss a poll. Check `tplink_exporter_session_busy` and `tplink_exporter_scrape_success` alongside ICMP before diagnosing a network outage. Loki ingests controller logs. Delayed or future entries keep the original time in `router_time`. The satellite UDP listener is internal to Docker and cannot receive LAN traffic.

Restore is partial. Run `iac plan` first, then apply one reviewed section at a time. Supported settings include LED, time, auto-upgrade, UPnP, mesh enablement and names, DHCP settings and reservation additions or updates, main and IoT Wi-Fi, guest isolation, NAT ALG and DMZ. PPPoE needs `--include-wan`. The tool checks for remaining drift after writing. Changes are sequential, so an interrupted restore can leave partial changes.

Keep LAN addressing, membership and pairing, access lists, QoS, port forwarding and triggering, guest radio profiles, LED schedules, WAN port selection and advanced radio settings on the manual checklist. Keep the private environment file with the matching YAML revision. Export replaces the local snapshot. The Pi backup is a separate copy and does not automatically follow later exports.

VictoriaMetrics stores 12 months of metrics with `-memory.allowedBytes=256MB` and scrapes all targets via `-promscrape.config=/etc/prometheus/prometheus.yml`.
