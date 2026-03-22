# Deploy & upgrade OCI-based LXC containers on Proxmox

Deploy & upgrade OCI-based LXC containers on Proxmox VE 9.1+, no Docker needed.

Single `deploy` command — creates the container if it doesn't exist, upgrades it if it does.

## Setup

```bash
pip install -r requirements.txt
```

Create an API token in Proxmox: Datacenter → Permissions → API Tokens.
The token needs `VM.Allocate`, `VM.Audit`, `Datastore.AllocateTemplate` privileges,
plus `Sys.Audit` and `Sys.Modify` on `/` (required for pulling OCI images).

## Authentication

Auth is resolved in this order (first wins): CLI flags → environment variables → credentials file.

### Credentials file (recommended)

Run the init command to create `~/.pve/credentials` interactively:

```bash
python pve_oci_upgrade.py init
python pve_oci_upgrade.py init --profile staging   # named profile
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
python pve_oci_upgrade.py deploy \
    --vmid 100 \
    --image docker.io/library/nginx:1.0 \
    --hostname my-nginx \
    --memory 512 \
    --cores 2 \
    --net0 "name=eth0,bridge=vmbr0,ip=dhcp" \
    --mp0 "/mnt/data,mp=/app/data"
```

### Upgrade to a new version (same command)

```bash
python pve_oci_upgrade.py deploy \
    --vmid 100 \
    --image docker.io/library/nginx:2.0
```

On upgrade, the tool saves the existing config, stops the container,
destroys it (preserving data volumes), recreates with the new image
and the saved config, then starts it back up.

### Rollback

Every upgrade saves a config backup as `pve-ct-<vmid>-config-backup.json`.

```bash
python pve_oci_upgrade.py rollback \
    --vmid 100 \
    --backup-file pve-ct-100-config-backup.json \
    --template local:vztmpl/nginx-1.0.tar.zst
```

### Destroy

```bash
python pve_oci_upgrade.py destroy --vmid 100 --purge
```

## Deploy options

| Flag | Default | Description |
|------|---------|-------------|
| `--storage` | interactive | Storage for OCI image / templates |
| `--rootfs-storage` | interactive | Storage for container rootfs |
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
| `--profile` | default | Credentials profile to use |

## Important

- Always use bind mount points (`--mp0`) for persistent data — the rootfs gets replaced on upgrade.
  Proxmox-managed volumes (e.g. `local-lvm:8`) are destroyed along with the container.
  Only host bind mounts (e.g. `/mnt/data,mp=/app/data`) survive a destroy/recreate cycle.
- Old templates are kept (timestamped) so you can rollback.
- Node is auto-detected. Use `--node` to override.
