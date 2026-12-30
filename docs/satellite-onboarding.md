# Add a wired EasyMesh satellite

Tell the agent “I plugged in one new EX1500 in the garage. Onboard it.” Include the room and model. An explicit onboarding request authorizes that single addition. If you only want to inspect the device, ask for discovery.

## At the switch

1. Check the exact hardware revision and firmware for Ethernet backhaul support. Use a new factory-default unit. Do not reset an operating satellite or initialize an independent network.
2. Power it on and connect one LAN port to the switch. If adoption fails, try the [TP-Link Brazil procedure](https://www.tp-link.com/br/support/faq/3731/) directly from an Archer LAN port to a satellite LAN port. Once paired, move the cable back to the switch.
3. Wait until the controller reports a wired satellite. Pairing belongs to the controller. The command cannot enroll an unpaired router. Add one unit at a time and keep the original network running.

## At the workstation

Use Python 3.11+, PyYAML, SSH access to srv2 and the [private recovery files](../scripts/VAULT.md). The Pi needs Python 3 with PyYAML, Docker Compose, ping, ip and noninteractive sudo for arping on eth0. With the capability-restricted root VictoriaMetrics container, the sync also uses sudo chgrp to grant group 0 read access to the ignored probe file (0640). The Pi environment stays owner-only (0600). Run from the repository root or symlink scripts/tplink-mesh into your PATH.

```sh
scripts/tplink-mesh discover
scripts/tplink-mesh onboard --location Garage
# After checking the one new node, its lease and the proposed IP
scripts/tplink-mesh onboard --location Garage --yes
scripts/tplink-mesh verify --location Garage
```

Use the same optional `--name "Home - Garage"` on preview and apply. Without it, the location is the display name. Keep names unique. Discovery compares the paired mesh against private IaC. Check the model, lease and location before approval. A preview suggests the first unused infrastructure address from .5 through .9. Apply checks that address for conflicts from the Pi. If occupied, stop and reconcile the inventory. Never force a release or reuse an address based only on a failed ping.

Preview saves a private device and address fingerprint. Apply requires that same preview and an unlocked local Bitwarden session. If the candidate, lease or address changes, review a fresh preview before applying. It compares both recovery notes to the local mesh and Pi environment, backs up the inventory, writes only the new name and DHCP reservation, checks controller readback and updates the private YAML and environment. Verification checks wired status, lease, reservation and Pi neighbor identity. A stale topology address can differ from the verified lease. Investigate if the link negotiates below 1 Gbps.

The wrapper then refreshes the mesh note, adds ICMP targets in the ignored mesh-private.yaml and updates exporter targets on the Pi, recreates only the exporter if needed, verifies ICMP and exporter health, updates the srv2 note and renders ignored local probe targets. It never forwards the vault session. Lock Bitwarden after use. Keep private inventories out of Git. Confirm the new node in Grafana and update the private handbook inventory and diagram. These last two checks are agent tasks.

## Interrupted runs

- Pending DHCP renewal or temporary exporter failure — wait for recovery and repeat the same apply command. A private onboarding.json checkpoint prevents repeating a completed controller stage. Monitoring tries to restore its previous files on verification failure. Each vault note is verified separately.
- A controller error can leave a partial change. Compare the live name and reservation with the private before-onboard backup, local files and vault. Restore consistency before retrying. Archive the checkpoint only after reconciliation. Do not blindly re-export or force overwrite.
- If a vault note or unrelated Pi setting changed, compare privately and preserve concurrent edits. The Pi's optional full private recovery copy is separate from monitoring sync.
- Replacement, removal, independent satellite passwords, firmware changes and resets are outside this command.

## SSH and Telnet

An open port alone does not prove an unauthenticated shell. [TP-Link Brazil’s Aginet anti-theft guide](https://www.tp-link.com/br/support/faq/4994/) discusses Telnet alongside controls that can prevent a factory reset. Do not enable anti-theft as a hardening shortcut. The [generic login FAQ](https://www.tp-link.com/br/support/faq/3905/) does not establish a reversible SSH disable procedure for this EX1500 firmware.

Keep management off the WAN. Where supported, isolate untrusted clients on a guest network with LAN access disabled, then test DNS and isolation on every satellite. An unmanaged switch cannot enforce port ACLs and the gateway may never see traffic between LAN peers. Ask TP-Link or the ISP for a supported satellite-mode policy and rollback instructions. Validate on a spare before changing production. Check mesh membership, roaming, wired backhaul, DNS and recovery. No listener settings are changed during onboarding.
