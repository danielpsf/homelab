# Personal homelab recovery

Use Bitwarden Password Manager from a trusted workstation. Each scope is a personal Secure Note named `Homelab / SCOPE / v1`. Keep the CLI session local and short-lived. The Pi needs only its runtime files. Never install a personal vault session on either host or in CI.

Run from the repository root with Python 3, PyYAML and the Bitwarden CLI. Unlock interactively with shell tracing off.

```sh
set +x
export BW_SESSION="$(bw unlock --raw)"
python3 scripts/vault.py run mesh iac validate --check-env
python3 scripts/vault.py run mesh iac plan
python3 scripts/vault.py targets mesh
python3 scripts/vault.py check mesh --dir ~/.config/tplink-easymesh
set -o pipefail
env -u BW_SESSION ssh srv2 'cat ~/homelab/srv2/.env' | python3 scripts/vault.py check srv2 --stdin
bw lock
unset BW_SESSION
```

The mesh runner accepts read commands only. It reads the synchronized vault note into a temporary private directory, strips vault and local override variables from the child, then cleans up. The targets command writes ignored private ping targets. Transfer them separately with read access for the monitoring container. Avoid copying the full configuration to the Pi.

## Recovery and rotation

Use `python3 scripts/vault.py restore mesh --dir ~/.config/mesh-recovery` with a fresh private destination. The mesh scope contains credentials.env, network.env and easymesh.yaml. The srv2 and srv1 scopes each contain a separate .env. For a host recovery, restore its scope locally, review the destination and transfer only the required runtime file over SSH with mode 0600. Re-render dependent configuration such as AdGuard before restarting affected services.

Use `seed` in place of `check` only to enroll a missing scope. It creates a note, syncs and compares the saved data. It never replaces an existing note. The CLI accepts one file on stdin or an explicit private source directory. On drift, reconcile against the authoritative vault entry before deploying. Update the note in Bitwarden after reviewing changes. Keep both copies of the controller password in sync when rotating it. No background sync or automatic rotation runs.

Additional scopes are opt-in. Use srv1 for its environment, portainer for portainer_admin_password, wazuh for internal_users.yml and terraform for terraform.tfvars. Preserve the existing n8n encryption key. Treat Terraform state, Wazuh keys and certificates as separate encrypted backups. Large files need separate backup storage. The wrapper limits new notes to 9500 bytes.

Before publishing run both unit suites and scan the proposed Git files. Never stage private exports, generated targets, session keys or rendered configuration, even with force-add.

## Satellite additions

The [onboarding wrapper](../docs/satellite-onboarding.md) is the scoped exception to manual note updates. With explicit apply and a local session, it checks both original snapshots, verifies controller and monitoring changes in stages, and refreshes the personal mesh and srv2 notes. It stops on disagreement. The read-only vault runner and seed behavior are unchanged.
