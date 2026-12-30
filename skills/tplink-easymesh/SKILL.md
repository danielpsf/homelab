---
name: tplink-easymesh
description: Onboard a newly plugged wired EasyMesh satellite, read TP-Link EasyMesh telemetry, compare a private AX72 configuration with live state, and restore supported settings after approval.
---

Run from the homelab repository with Python 3 and PyYAML. Use the personal Bitwarden CLI session locally. Never paste secrets into chat, commit live exports or forward the vault session to a server.

```sh
python3 scripts/vault.py run mesh status
python3 scripts/vault.py run mesh topology
python3 scripts/vault.py run mesh iac validate --check-env
python3 scripts/vault.py run mesh iac plan
```

Client inventory, topology and logs can expose personal identifiers. Summarize them privately. The vault runner uses a temporary private directory and removes session variables from the child. If an administrator is active, allow one poll to finish. Never force another administrator out or retry rejected credentials.

For offline recovery restore the mesh note outside Git using the repository vault guide. Set TPLINK_CONFIG_DIR to that private directory. Run scripts/tplink_mesh.py from this skill for local operations. Export writes a local snapshot only. Use a fresh directory for a new export and preserve the previous snapshot. Confirm the plan, target and maintenance window before any apply. Use --section and --yes only with explicit approval. Restore is partial and sequential. Review srv2/README.md for exclusions. Keep satellite initialization disabled until the exact firmware behavior is verified.

## When a new satellite is plugged in

Follow [the onboarding runbook](../../docs/satellite-onboarding.md). From the repository root run `scripts/tplink-mesh discover`, then `scripts/tplink-mesh onboard --location ROOM`. Confirm a unique wired candidate and hardware identity. Use the wrapper with `--yes` only for an authorized addition. Use `scripts/tplink-mesh verify --location ROOM` after renewal. The lower-level Python CLI alone skips recovery and Pi sync. Never auto-pair, reset, replace or initialize satellite credentials.

After success check the new ICMP and mesh metrics in Grafana, review existing management exposure metrics, update the private Notion inventory and map, and report outstanding checks. Keep real identities and locations out of Git. Publish only reusable changes.
