# Deploy & upgrade OCI-based LXC containers on Proxmox

Deploy & upgrade OCI-based LXC containers on Proxmox VE 9.1+, no Docker needed.

Single `deploy` command — creates the container if it doesn't exist, upgrades it if it does.
Templates, rootfs volumes, and upgrade backups can use separate storage.

## Origin

Imported from [SouravDas25's Proxmox OCI LXC Gist](https://gist.github.com/SouravDas25/a74232c38d1ff0f3deaab306f63e4c28), preserving its Git history. This repository is an independent continuation for testing and improvements.

## Install

```bash
pip install -e .
```

This installs the `pve-oci` command globally. You can also run it directly with `python pve_oci_upgrade.py`.

## Setup

Create an API token in Proxmox: Datacenter → Permissions → API Tokens.
Configure roles and ACLs so the token has the following effective privileges:

| Scope | Privileges |
| --- | --- |
| `/vms` with propagation enabled | `VM.Allocate`, `VM.Audit`, `VM.PowerMgmt`, `VM.Backup`, `VM.Config.Disk`, `VM.Config.CPU`, `VM.Config.Memory`, `VM.Config.Network`, `VM.Config.Options` |
| `/storage/<storage>` for each template, rootfs, or backup storage used | `Datastore.AllocateTemplate`, `Datastore.Allocate`, `Datastore.AllocateSpace`, `Datastore.Audit` |
| `/nodes/<node>` for each target node | `Sys.AccessNetwork` |
| `/` | `Sys.Audit`, `Sys.Modify` |
| `/sdn/zones/localnetwork/<bridge>` (or individual VLAN paths) | `SDN.Use` for networks used by the container |

`VM.PowerMgmt` is needed to stop and start containers, `VM.Backup` for vzdump
backups, and `Datastore.AllocateSpace` for allocating container storage.
OCI registry pulls explicitly require `Sys.AccessNetwork` on the target node;
`Sys.Modify` does not substitute for that privilege on the OCI pull endpoint.

If **Privilege Separation** is enabled, assign the required permissions to both
the token and its associated user. The token's effective permissions are the
intersection of the user's and token's permissions. Permissions inherited from
`/` must have propagation enabled to cover the resource paths above.

Upgrade preflight requires inherited VM permissions on `/vms`, including for the
automatically allocated holding CT. A grant only on `/vms/<vmid>` is insufficient:
Proxmox destroys that CT's ACLs during deletion. This first implementation does
not support allocation through resource-pool-only permissions. Storage and
network permissions are checked on their resource paths as well.

## Authentication

Auth is resolved in this order (first wins): CLI flags → environment variables → credentials file.

### Credentials file (recommended)

```bash
pve-oci init
pve-oci init --profile staging   # named profile
```

This creates an INI-style file at `~/.pve/credentials`:

```ini
[default]
host = 192.168.1.10
token_id = user@pam!mytoken
token_secret = xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
node = mynode          # optional
verify_ssl = false     # optional

[staging]
host = 10.0.0.5
token_id = admin@pam!ci
token_secret = yyyyyyyy-yyyy-yyyy-yyyy-yyyyyyyyyyyy
```

Use `--profile staging` on any command to select a non-default profile.

### Environment variables

```bash
export PVE_HOST=192.168.1.10
export PVE_TOKEN_ID=user@pam!mytoken
export PVE_TOKEN_SECRET=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
```

These override values from the credentials file.

## Usage

### First deploy (creates the container)

```bash
pve-oci deploy \
    --vmid 100 \
    --image docker.io/library/nginx:1.0 \
    --hostname my-nginx \
    --memory 512 \
    --cores 2 \
    --net0 "name=eth0,bridge=vmbr0,ip=dhcp" \
    --mp0 "local-zfs:16,mp=/app/data,backup=1"
```

### Upgrade to a new version (same command)

```bash
pve-oci deploy \
    --vmid 100 \
    --image docker.io/library/nginx:2.0
```

On upgrade, the tool:

1. Checks configuration, permissions, snapshots, storage, networks, and existing recovery state.
2. Saves the configuration and a private recovery record.
3. Creates a stopped, networkless holding CT when managed data mounts are present.
4. Stops the original CT and completes a vzdump backup before moving any data.
5. Reassigns each managed `mpN` volume to the holding CT through Proxmox's `move_volume` API.
6. Verifies the source no longer references any data or unused volumes, then destroys it.
7. Creates the replacement rootfs from the new OCI image, without stale `mpN` volume IDs.
8. Reassigns the existing data volumes back, preserving their mount settings, and reapplies saved environment overrides.
9. Starts the replacement if the original was running, deletes the verified-empty holding CT, then removes the temporary backup and recovery record.

Proxmox's OCI extraction replaces the create request's environment with image
defaults. Before starting the replacement, the script merges the saved environment
over those defaults through the config API and verifies the result. All saved
variables take precedence; newly introduced image variables are retained.

The holding CT uses the pulled OCI template and the original rootfs storage and
size. It needs one additional root disk, but no network or running application.
Volume reassignment renames existing datasets; it does not copy their contents.
The script performs no SSH commands or host configuration edits.

### Supported upgrades and preflight limits

Managed data mounts are supported when they are owned volumes on:

| Backend | Volume format | Validation |
| --- | --- | --- |
| ZFS (`zfspool`) | Subvolume | `subvol-<vmid>-disk-N` |
| LVM-thin (`lvmthin`) | Raw logical volume | `vm-<vmid>-disk-N` |

Mixed ZFS and LVM-thin data mounts are supported. Preflight checks each mount's
backend and owner; after reassignment, the new volume ID is checked against the
target VMID using that backend's naming rules. Rootfs storage is derived from the
existing configuration during upgrades; `--rootfs-storage` selects it for fresh
deployments. The API does not expose a read-only `rename` capability probe, so unknown backends are
rejected rather than inferred from unrelated snapshot or copy capabilities.
Every `mpN` is discovered from the saved configuration, not just `mp0..mp2`.

Before shutdown, upgrades reject:

- CT snapshots, unused volumes, pending changes, locks, protection, and templates.
- HA or replication-managed CTs and custom CT firewall configuration.
- Host bind/device mounts, device passthrough, hook scripts, and custom raw `lxc` settings.
- Feature flags other than nesting on an unprivileged CT.
- SDN VNets; this version checks existing local Linux/OVS bridges and their VLAN permissions.
- Missing volumes, unsupported data-storage backends, missing privileges, or a template storage without `vztmpl`, or a selected backup storage without `backup` content.

OCI-generated `lxc.init.uid`, `lxc.init.gid`, `lxc.init.groups`,
`lxc.init.cwd`, and `lxc.signal.halt` entries are accepted for application CTs
with an entrypoint. They are regenerated by Proxmox from the image, and the
holding CT must match the saved settings before shutdown. Other raw LXC
entries, or changed generated values, stop the upgrade.

Create options for the holding CT are also checked by Proxmox before source
shutdown. Runtime failures (for example, a full disk or an API outage) can still
occur. Avoid concurrent manual configuration changes during an upgrade;
reassignment uses config digests, but the destroy API does not accept a digest.

### Interrupted upgrades and recovery

`pve-ct-<vmid>-upgrade-state.json` records the original config, holding VMID,
backup volume, completed volume locations, and submitted task UPIDs. It is
written with owner-only permissions and retained on any failure, including a
timeout or keyboard interruption. Failed or ambiguous moves never trigger
automatic deletion of either CT or the backup. A task may still be running
when the client loses its response: check its recorded UPID before recovery.

For upgrades with managed data mounts, recovery is operator-assisted in this
first version; there is no automatic resume command. Data may be split between
the original/replacement CT and the holding CT after a partial transfer. Inspect
both configs and the task results through the API before reassigning volumes.
Do not delete the holder or restore a full backup over preserved volumes blindly.
Keep the journal until all original data volumes are accounted for. Retrying
`deploy` is blocked by the local record; a remotely visible holding CT also
blocks a retry from another working directory.

For root-only containers, the script attempts backup restoration only after a
failed create task is confirmed stopped and the CT is absent. The recovery
record and backup are retained even after this fallback, for verification.

### Separate template, backup, and rootfs storage

For a fresh deployment, choose where templates and container volumes live:

```bash
pve-oci deploy --node pve2 --vmid 100 \
    --image docker.io/library/nginx:stable \
    --storage local --rootfs-storage local-lvm \
    --mp0 "local-lvm:8,mp=/app/data,backup=1"
```

Then select an independent upgrade backup destination:

```bash
pve-oci deploy --vmid 100 --image docker.io/library/nginx:stable \
    --storage local --backup-storage pbs1
```

`--backup-storage` accepts an active, backup-capable storage on the target node,
including PBS, directory, NFS, or CIFS storage configured for backups. Template
storage needs only `vztmpl`; rootfs/data storage needs `rootdir`. PBS cannot serve
as template or rootfs storage. No host storage configuration is changed.

When `--backup-storage` is omitted, a backup-capable template storage remains the
default for existing command lines. If it cannot hold backups, the only active
backup-capable storage is selected automatically. With multiple choices, an
interactive terminal prompts; noninteractive runs fail with a list of candidates
and require `--backup-storage`. An explicit invalid choice never silently falls
back to another destination. Permissions, availability and content types are
checked before shutdown.

Backup discovery, recovery records, and cleanup use the selected backup storage.
Cleanup waits for Proxmox's asynchronous deletion task and verifies the snapshot
or archive is no longer listed. A cleanup failure keeps the recovery record and
returns an error instead of reporting a completed upgrade.

### Upgrade with full purge

`--purge-on-upgrade` additionally removes references such as scheduled backup
job entries when Proxmox destroys the source CT. It does not enable preservation:
managed data volumes are always parked before destruction, and
`destroy-unreferenced-disks` is explicitly disabled. Proxmox destroys the old
rootfs with or without purge, so the script never deletes its old volume ID again
after recreation (Proxmox may have reused that ID).

### Rollback

By default, upgrades save `pve-ct-<vmid>-config-backup.json`.
Template rollback currently supports root-only containers. It refuses configs or
current containers with data mounts/unused volumes before shutdown; use the
preservation recovery record or a full backup restore for those containers.

```bash
pve-oci rollback \
    --vmid 100 \
    --backup-file pve-ct-100-config-backup.json \
    --template local:vztmpl/nginx-1.0.tar.zst
```

Use `--no-start` to restore the container without starting it:

```bash
pve-oci rollback \
    --vmid 100 \
    --backup-file pve-ct-100-config-backup.json \
    --template local:vztmpl/nginx-1.0.tar.zst \
    --no-start
```

### Destroy

```bash
pve-oci destroy --vmid 100 --purge
```

If destroy fails due to missing volumes (e.g. orphaned RBD references),
the tool prints the `rm /etc/pve/lxc/<vmid>.conf` command to run on the node.

## Deploy options

| Flag | Default | Description |
|------|---------|-------------|
| `--storage` | interactive | Storage for OCI images / templates (`vztmpl` content) |
| `--backup-storage` | automatic | Storage for upgrade backups (`backup` content), including PBS |
| `--rootfs-storage` | interactive | Rootfs storage for fresh deployments; upgrades retain the original rootfs storage |
| `--hostname` | image name | Container hostname |
| `--memory` | 512 | Memory in MB |
| `--swap` | 256 | Swap in MB |
| `--cores` | 1 | CPU cores |
| `--rootfs-size` | 8 | Root disk size in GB |
| `--net0` | — | Network config |
| `--mp0..mp2` | — | Mount points for persistent data |
| `--privileged` | false | Run as privileged container |
| `--no-start` | false | Don't auto-start after create |
| `--no-backup` | false | Skip config backup on upgrade |
| `--purge-on-upgrade` | false | Remove additional source CT references during destroy; parked data volumes are preserved |
| `--poll-timeout` | 300 | Task polling timeout in seconds |
| `--profile` | default | Credentials profile to use |

## Rollback options

| Flag | Default | Description |
|------|---------|-------------|
| `--backup-file` | required | Path to the config backup JSON |
| `--template` | required | Old template volid, e.g. `local:vztmpl/nginx-1.0.tar.zst` |
| `--no-start` | false | Don't start the container after rollback |

## Important

- Keep persistent data on supported managed ZFS or LVM-thin `mpN` volumes; the rootfs is replaced.
- `--no-backup` skips only the optional config JSON copy. The recovery record and vzdump backup remain mandatory for upgrades.
- Old templates are kept (timestamped) so you can rollback.
- Node is auto-detected. Use `--node` to override.
- Template file extension is auto-detected after pull (handles `.tar`, `.tar.zst`, `.tar.gz`).
- The temporary vzdump backup is removed only on a completed upgrade; failures retain it.
- Automated tests use a stateful API model, not a live Proxmox host. Run `python -m unittest discover -s tests -v` after installing the dependencies.

## Compatibility validation

Live API tests on Proxmox VE 9.3.1 (2026-12-08) verified these layouts with
CIFS template storage and independent PBS backups:

| Rootfs | Managed data volume | Upgrade and data marker | PBS restore and data marker |
| --- | --- | --- | --- |
| ZFS | ZFS | Passed | Passed |
| LVM-thin | LVM-thin | Passed | Passed |
| ZFS | LVM-thin | Passed | Passed |
| LVM-thin | ZFS | Passed | Passed |

The three LVM-thin control cases used a real thin pool on a temporary file-backed
loop device, with 1 GiB root filesystems. The updater used the normal Proxmox API
for CT creation, backup, volume reassignment, recreation and configuration. The
fixtures verified a random marker in the data volume after upgrade and after
PBS restore, as well as preservation of an environment variable. No updater
code changes were required by these tests.

An earlier USB-backed fixture produced ext4 inode/bitmap checksum errors and
fresh-rootfs mount failures. Its ZFS-root/LVM-thin-data transfer case passed,
but the USB fixture as a whole was not a clean validation result. Four small
raw write/read-back probes passed; those do not establish whole-drive health.
The file-backed control produced no storage errors in the kernel log. The USB
hardware/controller cause was not conclusively diagnosed, and no filesystem
integrity checks were disabled to make the tests pass.

All disposable CTs, data volumes, PBS snapshots and downloaded test templates
were removed. The temporary storage entries, thin pools, VGs/PVs, loop mapping,
backing file and test VG metadata backups were also removed. The host boot ID
and the existing Kuma PID remained unchanged. Fixture provisioning/cleanup used
privileged host commands where needed; those commands are not part of the
API-only updater.

Other managed data-volume backends remain rejected. Stateful API tests cover
backend-specific ownership validation, mixed mounts and failure paths in
addition to the live checks above.
