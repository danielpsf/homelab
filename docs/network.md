# Brazil network operations

Reviewed 29 December 2026. Start with the [Pi runbook](../srv2/README.md), [Bitwarden recovery](../scripts/VAULT.md) or [EasyMesh commands](../skills/tplink-easymesh/SKILL.md). The [sample](../srv2/network/easymesh.example.yaml) is synthetic. Keep the live topology, identifiers, credentials and generated probe targets out of Git.

## Follow a connection

The ISP terminates on the Archer controller, which owns the WAN session, DHCP and EasyMesh policy. Three satellites use Ethernet backhaul. The Pi runs DNS filtering and observability. Losing a satellite can affect one room. Losing Pi DNS can affect clients across the house even when the WAN and radios are working.

Local clients use AdGuard Home. Remote administrative access uses Cloudflare Tunnel with Access or an authorized Tailscale route. Verify the path in use before debugging a login problem. The Pi also advertises the LAN subnet. The Germany stack is independent of mesh polling and controller logs.

## Adding a satellite

Follow the [wired satellite onboarding guide](satellite-onboarding.md) for pairing, discovery, reservation, monitoring, recovery and management access.

## Address plan

The [example](../srv2/network/easymesh.example.yaml) uses the documentation subnet `192.0.2.0/24`. Substitute the private LAN prefix before deployment. Treat these as target roles. Check actual leases and hardware addresses in the private inventory.

| Last octet | Assignment |
|---|---|
| .1 | Static controller and gateway. No DHCP reservation. |
| .2–.4 | Three wired satellites, each reserved against its DHCP hardware address. |
| .10 | Static Pi Ethernet and primary DNS. Keep the reservation as an inventory record where supported. |
| .5–.9 and .11–.99 | Available for planned infrastructure after existing leases expire. |
| .100–.253 | Dynamic DHCP clients with a two-hour lease. |

### Changing addresses without interrupting DNS

1. Save the controller export, host network profile and DNS configuration privately. Confirm independent access. Match each lease to its hardware address. EasyMesh can display a different virtual address.
2. Check that the new Pi address is unused, including static inventory and ARP duplicate detection. Add it to the wired profile while retaining the old address. Protect both addresses from DHCP allocation throughout the overlap.
3. Update `LAN_IPV4`, the three local AdGuard A records and any hardcoded DNS or log destinations. Preserve existing AdGuard customizations. Verify DNS and HTTPS at both addresses before changing DHCP’s primary DNS.
4. Review the private DHCP plan. Confirm the controller honors reservations outside the pool before relying on them. Narrow the pool and let affected clients renew or reconnect individually. Deleting a lease on the router does not release the address on the client. Verify the destination is free before moving a satellite. Confirm its address after renewal, wired backhaul and reachability.
5. Update the private mesh and Pi vault snapshots, regenerate private probe targets and check monitoring. Keep the old Pi address through the previous lease interval unless the lease table confirms every earlier dynamic lease expired or renewed. Check for residual DNS and HTTPS traffic to the old address before retiring it. Remove the alias before releasing its reservation. If checks fail, restore the old DNS answers and DHCP settings while both Pi addresses remain reachable.

The controller can keep an old topology address after a lease changes. For recovery, the IaC exporter uses the satellite’s unique enabled DHCP reservation when available. The exporter uses the new address only when the configured satellite target, unique active lease, enabled reservation and device identity agree. It retains both addresses in `tplink_mesh_node_topology_ip_mismatch`. Check the reported address before replacing hardware. A Grafana alert for infrastructure address changes remains deferred.

## What to check first

| Symptom | First evidence | Next action |
|---|---|---|
| One room loses Wi-Fi | Compare that node's LAN probes and backhaul with the other nodes. | Check power, cable and switch link before attempting to pair again. |
| Connected without internet | Compare gateway ping, an external IP probe and a DNS lookup through AdGuard. | If IP works and DNS fails, inspect the Pi and upstream resolvers. If only the gateway responds, check the WAN session. |
| Grafana shows gaps | Check tplink_exporter_session_busy and tplink_exporter_scrape_success alongside ICMP. | Close idle admin sessions and allow two polling cycles. Never force a login. |
| Logs stop | Compare Loki readiness, the last push and router log activity. | A quiet router may have no new entries. Check for rejected timestamps and preserve the deduplication volume. |
| Remote LAN fails | Confirm the Pi is reachable over Tailscale, then check forwarding, route advertisement, approval, access rules and client route acceptance. | Check for overlapping local subnets before changing routes. |
| A service works locally only | Compare local and public DNS answers, TLS and Access responses. | Check the tunnel and its origin separately from local DNS. |

## Signals and interpretation

VictoriaMetrics scrapes the exporter every 30 seconds. The exporter collects independently, so adjacent samples can repeat. ICMP runs once per minute. The failed-probe panel counts failed attempts over a window, not individual dropped packets. WAN counters can reset on reconnect. Check uptime before comparing totals.

Grafana joins metrics with controller logs from Loki. Filter logs with `{job="tplink-easymesh"}`. Delayed entries retain the router clock in `router_time`. Satellite events are not independently forwarded. Configured retention is seven days for DNS history, 90 days for Loki and 12 months for metrics. Retention does not provide disaster recovery.

## Recovery drill

1. Preserve current wiring, a working wired admin path and the last known configuration. Record the hardware label and region before selecting firmware.
2. Recover the controller and WAN first. Check LAN addressing, DHCP and one wired client. Review the private plan section by section before writes. Restore cannot recreate every setting.
3. Verify each wired satellite from the controller. Avoid resetting a working node. Re-pair only a failed or replacement unit using instructions for its exact product family.
4. Restore the Pi environment, separate TLS material and backed-up data volumes. Render DNS configuration and private ping targets before starting services. Check DNS locally before directing clients to it.
5. Confirm the controller, three satellites, port speeds, client bands, external probes and a recent log query. Verify remote access separately. Record gaps and rollback steps.

## Research and open decisions

- [EX1500 product information](https://www.tp-link.com/br/home-networking/wifi-router/ex1500/) identifies EasyMesh support. The [satellite login instructions](https://www.tp-link.com/uk/support/faq/3905/) list other models. An open port and setup flags alone do not establish access without a password. Leave initialization disabled pending model-specific confirmation.
- [Aginet pairing](https://www.tp-link.com/br/support/faq/4368/) and [consumer Ethernet pairing](https://www.tp-link.com/br/support/faq/3731/) describe different port choices. Preserve working links. [Pairing troubleshooting](https://www.tp-link.com/br/support/faq/3925/) warns against logging in again during setup.
- Match the physical revision and sales region against [AX72 Pro downloads](https://www.tp-link.com/br/support/download/archer-ax72-pro/). A web interface build string alone is insufficient for image selection.
- [Tailscale subnet routing](https://tailscale.com/docs/features/subnet-routers) separates route approval from access control. Check both.

## Maintenance

After a change, compare the deployed Compose service list, probe targets, dashboard queries and private desired state. Record observed behavior separately from what is committed. Recheck vendor advice after firmware changes. Keep credentials in Bitwarden and record only the scope and verification date in operational notes.
