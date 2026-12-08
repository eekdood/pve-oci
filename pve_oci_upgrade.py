#!/usr/bin/env python3
"""
pve-oci-deploy: Deploy & upgrade OCI-based LXC containers on Proxmox VE 9.1+

- If the container doesn't exist yet, it creates it from the OCI image.
- If it already exists, it upgrades it (stop → save config → destroy → recreate → start).

Usage:
    # First deploy (creates container 100)
    python pve_oci_upgrade.py deploy --vmid 100 --image docker.io/library/nginx:1.0 \
    --hostname my-nginx --memory 512 --cores 2 --net0 "name=eth0,bridge=vmbr0,ip=dhcp"

    # Upgrade to v2.0 (same command, detects existing container)
    python pve_oci_upgrade.py deploy --vmid 100 --image docker.io/library/nginx:2.0

    # Rollback
    python pve_oci_upgrade.py rollback --vmid 100 \
        --backup-file pve-ct-100-config-backup.json \
        --template local:vztmpl/nginx-1.0.tar.zst

Environment variables (alternative to CLI flags):
    PVE_HOST, PVE_TOKEN_ID, PVE_TOKEN_SECRET, PVE_NODE, PVE_VERIFY_SSL
"""

import argparse
import configparser
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from proxmoxer import ProxmoxAPI

# ---------------------------------------------------------------------------
# Credentials file (~/.pve/credentials)
# ---------------------------------------------------------------------------

PVE_CREDENTIALS_PATH = Path.home() / ".pve" / "credentials"


def load_credentials(profile: str = "default") -> dict:
    """Load PVE credentials from ~/.pve/credentials (INI format).

    File format:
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

    Returns a dict with keys: host, token_id, token_secret, and optionally node, verify_ssl.
    Missing file or profile returns an empty dict (falls back to env/CLI).
    """
    if not PVE_CREDENTIALS_PATH.exists():
        return {}
    cfg = configparser.ConfigParser()
    cfg.read(PVE_CREDENTIALS_PATH)
    if profile not in cfg:
        return {}
    section = dict(cfg[profile])
    # Normalize verify_ssl to bool string for downstream
    if "verify_ssl" in section:
        section["verify_ssl"] = section["verify_ssl"].strip().lower()
    return section


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class DeployConfig:
    host: str
    token_id: str
    token_secret: str
    vmid: int
    image: str
    node: str | None = None
    storage: str | None = None
    rootfs_storage: str | None = None
    backup_storage: str | None = None
    verify_ssl: bool = False
    backup_config: bool = True
    poll_interval: int = 2
    poll_timeout: int = 300
    # Create-specific defaults (used only for fresh deploys)
    hostname: str | None = None
    memory: int = 512
    swap: int = 256
    cores: int = 1
    rootfs_size: str = "8"
    net: dict[str, str] = field(default_factory=dict)
    mp: dict[str, str] = field(default_factory=dict)
    start_after_create: bool = True
    unprivileged: bool = True
    purge_on_upgrade: bool = False


# ---------------------------------------------------------------------------
# Proxmox helpers
# ---------------------------------------------------------------------------

class PVEClient:
    """Thin wrapper around proxmoxer for OCI deploy/upgrade workflow."""

    def __init__(self, cfg: DeployConfig):
        self.cfg = cfg
        self.api = ProxmoxAPI(
            cfg.host,
            user=cfg.token_id.split("!")[0],
            token_name=cfg.token_id.split("!")[1],
            token_value=cfg.token_secret,
            verify_ssl=cfg.verify_ssl,
        )
        self.node = cfg.node or self._detect_node()

    # -- discovery ----------------------------------------------------------

    def _detect_node(self) -> str:
        """Auto-detect the node the VMID lives on.
        For fresh deploys (VMID not found), requires --node to be set explicitly."""
        from proxmoxer.core import ResourceException
        nodes = self.api.nodes.get()
        # Try to find the VMID on an existing node
        for node in nodes:
            try:
                self.api.nodes(node["node"]).lxc(self.cfg.vmid).status.current.get()
                return node["node"]
            except ResourceException as e:
                # 404 or 500 "does not exist" → CT not on this node, keep looking
                if e.status_code == 404:
                    continue
                if e.status_code == 500 and "does not exist" in str(e):
                    continue
                # Permission denied or other API error → warn but skip node
                print(f"  Warning: could not query node '{node['node']}': {e}")
                continue
            except Exception as e:
                print(f"  Warning: could not query node '{node['node']}': {e}")
                continue
        # VMID not found — refuse to guess on a multi-node cluster
        online_nodes = [n["node"] for n in nodes if n.get("status") == "online"]
        if not online_nodes:
            raise RuntimeError("No online Proxmox node found")
        if len(online_nodes) == 1:
            return online_nodes[0]
        raise RuntimeError(
            f"Container {self.cfg.vmid} not found and cluster has multiple nodes "
            f"({', '.join(online_nodes)}). Use --node to specify the target node."
        )

    def container_exists(self) -> bool:
        """Check if the VMID already exists on this node.
        Only treats HTTP 404/500 'does not exist' as absent.
        Re-raises network errors, auth failures, etc."""
        from proxmoxer.core import ResourceException
        try:
            self.api.nodes(self.node).lxc(self.cfg.vmid).status.current.get()
            return True
        except ResourceException as e:
            # proxmoxer raises ResourceException for HTTP errors;
            # 500 with "does not exist" or 404 means the CT is absent.
            if e.status_code == 404:
                return False
            if e.status_code == 500 and "does not exist" in str(e):
                return False
            raise

    def list_rootfs_storages(self) -> list[dict]:
        """Return storages on this node that support container rootfs (rootdir content)."""
        storages = self.api.nodes(self.node).storage.get(content="rootdir", enabled=1)
        return [
            {
                "storage": s["storage"],
                "type": s.get("type", "?"),
                "avail": s.get("avail", 0),
                "total": s.get("total", 0),
            }
            for s in storages
        ]

    def list_template_storages(self) -> list[dict]:
        """Return storages on this node that support container templates (vztmpl content)."""
        storages = self.api.nodes(self.node).storage.get(content="vztmpl", enabled=1)
        return [
            {
                "storage": s["storage"],
                "type": s.get("type", "?"),
                "avail": s.get("avail", 0),
                "total": s.get("total", 0),
            }
            for s in storages
        ]

    # -- container operations -----------------------------------------------

    def get_config(self) -> dict:
        return self.api.nodes(self.node).lxc(self.cfg.vmid).config.get()

    def get_status(self) -> dict:
        return self.api.nodes(self.node).lxc(self.cfg.vmid).status.current.get()

    def stop(self) -> str:
        print(f"  Stopping container {self.cfg.vmid} ...")
        return self.api.nodes(self.node).lxc(self.cfg.vmid).status.shutdown.post(
            forceStop=1, timeout=30
        )

    def destroy(self, purge: bool = False) -> str:
        print(f"  Destroying container {self.cfg.vmid} (purge={purge}) ...")
        return self.api.nodes(self.node).lxc(self.cfg.vmid).delete(
            purge=int(purge), **{"destroy-unreferenced-disks": 0}
        )

    def create(self, ostemplate: str, config: dict) -> str:
        print(f"  Creating container {self.cfg.vmid} from {ostemplate} ...")
        params = self._config_to_create_params(config)
        params["vmid"] = self.cfg.vmid
        params["ostemplate"] = ostemplate
        return self.api.nodes(self.node).lxc.create(**params)

    def create_fresh(self, ostemplate: str) -> str:
        """Create a brand new container from CLI-provided settings."""
        print(f"  Creating new container {self.cfg.vmid} from {ostemplate} ...")
        params = {
            "vmid": self.cfg.vmid,
            "ostemplate": ostemplate,
            "memory": self.cfg.memory,
            "swap": self.cfg.swap,
            "cores": self.cfg.cores,
            "rootfs": f"{self.cfg.rootfs_storage}:{self.cfg.rootfs_size}",
            "unprivileged": int(self.cfg.unprivileged),
            "start": int(self.cfg.start_after_create),
        }
        if self.cfg.hostname:
            params["hostname"] = self.cfg.hostname
        # Network interfaces: --net0 "name=eth0,bridge=vmbr0,ip=dhcp"
        for key, val in self.cfg.net.items():
            params[key] = val
        # Mount points: --mp0 "/data,mp=/app/data"
        for key, val in self.cfg.mp.items():
            params[key] = val
        return self.api.nodes(self.node).lxc.create(**params)

    def start(self) -> str:
        print(f"  Starting container {self.cfg.vmid} ...")
        return self.api.nodes(self.node).lxc(self.cfg.vmid).status.start.post()

    # -- vzdump backup/restore (safety net for upgrades) --------------------

    def vzdump_backup(self, storage: str) -> str:
        """Create a vzdump backup of the container. Returns UPID."""
        print(f"  Creating vzdump backup of container {self.cfg.vmid} on '{storage}' ...")
        return self.api.nodes(self.node).vzdump.create(
            vmid=self.cfg.vmid,
            mode="stop",
            compress="zstd",
            storage=storage,
        )

    def find_latest_backup(self, storage: str, exclude: set | None = None) -> str | None:
        """Find the most recent vzdump backup for this VMID on the given storage."""
        try:
            contents = self.api.nodes(self.node).storage(storage).content.get(
                content="backup", vmid=self.cfg.vmid
            )
            contents = [item for item in contents if item.get("volid") not in (exclude or set())]
            if not contents:
                return None
            contents.sort(key=lambda x: x.get("ctime", 0), reverse=True)
            return contents[0].get("volid")
        except Exception as e:
            print(f"  Warning: could not list backups: {e}")
            return None

    @staticmethod
    def rootfs_storage_from_config(config: dict) -> str:
        """Get the original rootfs storage without falling back to local."""
        rootfs = config.get("rootfs", "").split(",", 1)[0]
        storage, separator, volume = rootfs.partition(":")
        if not separator or not storage or not volume or "/" in storage:
            raise ValueError("Cannot determine restore storage from saved rootfs configuration")
        return storage

    def restore_backup(self, backup_volid: str, storage: str) -> str:
        """Restore a vzdump backup to the original rootfs storage. Returns UPID."""
        print(f"  Restoring container {self.cfg.vmid} from {backup_volid} ...")
        return self.api.nodes(self.node).lxc.create(
            vmid=self.cfg.vmid,
            ostemplate=backup_volid,
            restore=1,
            storage=storage,
        )

    def delete_backup(self, backup_volid: str):
        """Delete a vzdump backup file from storage."""
        if not backup_volid:
            return
        try:
            storage_name = backup_volid.split(":")[0]
            print(f"  Cleaning up vzdump backup: {backup_volid}")
            upid = self.api.nodes(self.node).storage(storage_name).content(backup_volid).delete()
            if upid:
                self.wait_for_task(upid, label="Backup cleanup")
            contents = self.api.nodes(self.node).storage(storage_name).content.get(
                content="backup", vmid=self.cfg.vmid)
            if any(item.get("volid") == backup_volid for item in contents):
                raise RuntimeError("Backup is still listed after cleanup")
        except Exception as e:
            raise RuntimeError(f"Could not remove backup {backup_volid}: {e}") from e

    # -- template / image ---------------------------------------------------

    def _init_template_ts(self):
        """Set the timestamp used for this deploy's template filename."""
        if not hasattr(self, "_template_ts"):
            from datetime import datetime, timezone
            self._template_ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

    def pull_oci_image(self) -> str:
        """Pull an OCI image from a registry to the configured storage. Returns UPID."""
        self._init_template_ts()
        print(f"  Pulling image {self.cfg.image} to storage '{self.cfg.storage}' ...")
        return self.api.nodes(self.node).storage(self.cfg.storage).post(
            "oci-registry-pull",
            reference=self.cfg.image,
            filename=self._image_base_name(),
        )

    def _image_base_name(self) -> str:
        """Derive a timestamped base name from the OCI reference.
        e.g. docker.io/library/nginx:2.0 → nginx-2.0-20260322-143000
        This ensures each pull creates a unique template."""
        self._init_template_ts()
        ref = self.cfg.image
        if "/" in ref:
            ref = ref.split("/")[-1]
        return f"{ref.replace(':', '-')}-{self._template_ts}"

    def _image_to_template_name(self) -> str:
        """Full template filename as it will appear on storage.
        After pulling, we scan the storage to find the actual file
        (extension may be .tar, .tar.zst, .tar.gz depending on PVE version)."""
        return self._image_base_name() + ".tar"

    def _detect_template_volid(self) -> str:
        """Scan the template storage for the pulled template, matching by base name.
        Handles varying extensions (.tar, .tar.zst, .tar.gz)."""
        base = self._image_base_name()
        try:
            contents = self.api.nodes(self.node).storage(self.cfg.storage).content.get(
                content="vztmpl"
            )
            for item in contents:
                volid = item.get("volid", "")
                # volid looks like "storage:vztmpl/nginx-2.0-20260322-143000.tar.zst"
                filename = volid.split("/")[-1] if "/" in volid else volid
                if filename.startswith(base):
                    return volid
        except Exception as e:
            print(f"  Warning: could not scan storage for template: {e}")
        # Fallback to the .tar guess
        return f"{self.cfg.storage}:vztmpl/{base}.tar"

    def template_volid(self) -> str:
        return self._detect_template_volid()

    # -- task polling -------------------------------------------------------

    def wait_for_task(self, upid: str, label: str = "task"):
        """Poll a Proxmox task until it completes or times out."""
        elapsed = 0
        while elapsed < self.cfg.poll_timeout:
            task = self.api.nodes(self.node).tasks(upid).status.get()
            status = task.get("status", "unknown")
            if status == "stopped":
                exitstatus = task.get("exitstatus", "")
                if exitstatus == "OK" or exitstatus.startswith("WARNINGS"):
                    if exitstatus.startswith("WARNINGS"):
                        print(f"  {label} completed with warnings: {exitstatus}")
                    else:
                        print(f"  {label} completed OK.")
                    return
                raise RuntimeError(f"{label} failed: {exitstatus}")
            time.sleep(self.cfg.poll_interval)
            elapsed += self.cfg.poll_interval
        raise TimeoutError(f"{label} timed out after {self.cfg.poll_timeout}s")

    # -- config translation -------------------------------------------------

    SKIP_KEYS = {"digest", "lxc", "status", "meta"}
    READONLY_KEYS = {"lock"}

    def _config_to_create_params(self, config: dict) -> dict:
        params = {}
        for k, v in config.items():
            if k in self.SKIP_KEYS or k in self.READONLY_KEYS:
                continue
            params[k] = v
        params.pop("ostype", None)

        # Rewrite rootfs: "storage:vm-XXX-disk-N,size=8G" → "storage:SIZE"
        # so PVE allocates a fresh volume instead of looking for the old one.
        # NOTE: if the original rootfs has no size= parameter, we fall back to
        # the configured rootfs_size (default 8G) to avoid silent data loss.
        rootfs = params.get("rootfs", "")
        if rootfs:
            parts = rootfs.split(",")
            storage_vol = parts[0]  # e.g. "pxpool01:vm-999-disk-0"
            size = None
            for p in parts[1:]:
                if p.startswith("size="):
                    raw_size = p.split("=", 1)[1]
                    match = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)", raw_size, re.I)
                    if not match:
                        raise ValueError(f"Unsupported rootfs size: {raw_size}")
                    size_gb = float(match[1]) * {"K": 1 / 1024**2, "M": 1 / 1024,
                                               "G": 1, "T": 1024, "": 1}[match[2].upper()]
                    size = f"{size_gb:g}"
                    break
            if size is None:
                size = self.cfg.rootfs_size
                print(f"  Warning: original rootfs had no size= parameter, "
                      f"using {size}G as fallback.")
            storage_name = storage_vol.split(":")[0]
            options = [p for p in parts[1:] if not p.startswith("size=")]
            params["rootfs"] = ",".join([f"{storage_name}:{size}", *options])

        return params



class UpgradePreservation:
    """API-only transfer of managed data volumes, with a durable recovery record.

    Supports owned ZFS subvolumes and LVM-thin volumes. The API
    exposes no read-only rename-feature probe; unknown backends fail closed.
    """

    OCI_LXC_KEYS = {
        "lxc.init.uid", "lxc.init.gid", "lxc.init.groups",
        "lxc.init.cwd", "lxc.signal.halt",
    }

    VOLUME_NAMES = {
        "zfspool": r"subvol-{vmid}-disk-\d+",
        "lvmthin": r"vm-{vmid}-disk-\d+",
    }

    VM_PRIVILEGES = {
        "VM.Allocate", "VM.Audit", "VM.Backup", "VM.PowerMgmt",
        "VM.Config.Disk", "VM.Config.CPU", "VM.Config.Memory",
        "VM.Config.Network", "VM.Config.Options",
    }

    def __init__(self, client: PVEClient, config: dict):
        self.client = client
        self.config = config
        self.path = self.state_path(client.cfg.vmid)
        self.mounts = {k: v for k, v in config.items() if re.fullmatch(r"mp\d+", k)}
        self.holder = None
        self.state = {
            "host": client.cfg.host, "node": client.node, "vmid": client.cfg.vmid,
            "phase": "planned", "config": config, "mounts": self.mounts,
            "holder_vmid": None, "backup_volid": None, "tasks": [],
        }
        self.previous_backups = set()
        self.storage_types = {}

    @classmethod
    def owned_volume(cls, backend: str, volume: str, vmid: int) -> bool:
        pattern = cls.VOLUME_NAMES.get(backend)
        return bool(pattern and re.fullmatch(pattern.format(vmid=vmid), volume))

    def resolve_backup_storage(self, storages: dict):
        cfg = self.client.cfg
        if cfg.backup_storage:
            return
        candidates = sorted(name for name, info in storages.items()
                            if info.get("active") and "backup" in info.get("content", "").split(","))
        # Keep existing deployments noninteractive when their template store can
        # still hold backups. Otherwise choose an unambiguous backup-only store.
        if cfg.storage in candidates:
            cfg.backup_storage = cfg.storage
        elif len(candidates) == 1:
            cfg.backup_storage = candidates[0]
        elif not candidates:
            raise RuntimeError("No active backup storage on this node; configure one before upgrading")
        elif not sys.stdin.isatty():
            raise RuntimeError("Multiple backup storages available; specify --backup-storage: "
                               + ", ".join(candidates))
        else:
            print("\n  Available backup storages:")
            for index, name in enumerate(candidates, 1):
                print(f"    {index}) {name}")
            while True:
                try:
                    choice = int(input(f"  Select backup storage [1-{len(candidates)}]: "))
                except (ValueError, EOFError) as error:
                    if isinstance(error, EOFError):
                        raise RuntimeError("Select backup storage with --backup-storage") from error
                    continue
                if 1 <= choice <= len(candidates):
                    cfg.backup_storage = candidates[choice - 1]
                    break
        print(f"  Selected backup storage: {cfg.backup_storage}")

    @staticmethod
    def state_path(vmid: int) -> Path:
        return Path(f"pve-ct-{vmid}-upgrade-state.json")

    @staticmethod
    def mount_parts(value: str) -> tuple[str, dict]:
        volume, *options = value.split(",")
        return volume, dict(option.split("=", 1) for option in options)

    @staticmethod
    def environment(value: str) -> dict:
        variables = {}
        for entry in value.split("\0"):
            if not entry:
                continue
            name, separator, setting = entry.partition("=")
            if not name or not separator or name in variables:
                raise ValueError("Saved environment has invalid or duplicate variable names")
            variables[name] = setting
        return variables

    def require_permissions(self, path: str, required: set, propagate: bool = False):
        permissions = self.client.api.access.permissions.get(path=path).get(path, {})
        missing = sorted(p for p in required if p not in permissions
                         or (propagate and not permissions[p]))
        if missing:
            raise RuntimeError(f"Missing {'propagating ' if propagate else ''}permissions "
                               f"on {path}: {', '.join(missing)}")

    def check_config(self, config: dict):
        for key in ("lock", "protection", "template"):
            if config.get(key):
                raise RuntimeError(f"Upgrade does not support {key}={config[key]}")
        if config.get("lxc"):
            if (not config.get("entrypoint")
                    or any(key not in self.OCI_LXC_KEYS for key, value in config["lxc"])):
                raise RuntimeError("Custom low-level lxc settings cannot be preserved by this token workflow")
        if config.get("hookscript") or any(re.fullmatch(r"dev\d+", k) for k in config):
            raise RuntimeError("Hook scripts and device passthrough cannot be recreated with API tokens")
        if config.get("features"):
            features = dict(part.split("=", 1) for part in config["features"].split(","))
            if not config.get("unprivileged") or set(features) - {"nesting"}:
                raise RuntimeError("API-token upgrades support only nesting features on unprivileged CTs")
        if any(re.fullmatch(r"unused\d+", k) for k in config):
            raise RuntimeError("Remove or reattach unused volumes before upgrading; destroy deletes them")
        snapshots = self.client.api.nodes(self.client.node).lxc(self.client.cfg.vmid).snapshot.get()
        if any(s["name"] != "current" for s in snapshots):
            raise RuntimeError("Containers with snapshots are not supported for volume preservation")
        pending = self.client.api.nodes(self.client.node).lxc(self.client.cfg.vmid).pending.get()
        if any("pending" in item or item.get("delete") for item in pending):
            raise RuntimeError("Apply or revert pending configuration changes before upgrading")

    def preflight(self):
        """All calls here are read-only and run before shutdown or backup."""
        if self.path.exists():
            raise RuntimeError(f"Unfinished upgrade: inspect {self.path}; refusing a new deployment")
        self.check_config(self.config)
        self.environment(self.config.get("env", ""))
        api, cfg, node = self.client.api, self.client.cfg, self.client.node
        # Destroy removes CT-specific ACLs. Require inherited rights for recreation
        # and for the automatically allocated temporary CT, not a grant on /vms/120.
        self.require_permissions("/vms", self.VM_PRIVILEGES, propagate=True)
        self.require_permissions(f"/vms/{cfg.vmid}", self.VM_PRIVILEGES)
        self.require_permissions("/", {"Sys.Audit", "Sys.Modify"})
        self.require_permissions(f"/nodes/{node}", {"Sys.AccessNetwork"})
        if api.nodes(node).lxc(cfg.vmid).firewall.rules.get():
            raise RuntimeError("Container firewall rules are not preserved by this upgrade workflow")
        firewall_options = api.nodes(node).lxc(cfg.vmid).firewall.options.get()
        if any(key != "digest" for key in firewall_options):
            raise RuntimeError("Custom container firewall options are not supported")
        if (api.nodes(node).lxc(cfg.vmid).firewall.aliases.get()
                or api.nodes(node).lxc(cfg.vmid).firewall.ipset.get()):
            raise RuntimeError("Container firewall aliases/IP sets are not preserved")
        networks = {k: dict(option.split("=", 1) for option in v.split(","))
                    for k, v in self.config.items()
                    if re.fullmatch(r"net\d+", k)}
        if networks:
            bridges = {n["iface"] for n in api.nodes(node).network.get()
                       if n.get("type") in {"bridge", "OVSBridge"}}
            for key, options in networks.items():
                bridge = options.get("bridge")
                if not bridge:
                    continue
                if bridge not in bridges:
                    raise RuntimeError(f"{key}: only existing local bridges are supported; "
                                       "SDN VNets require additional handling")
                tags = set()
                if options.get("tag"):
                    tags.add(int(options["tag"]))
                for trunk in options.get("trunks", "").split(";"):
                    if trunk:
                        start, _, end = trunk.partition("-")
                        first, last = int(start), int(end or start)
                        if not 1 <= first <= last <= 4094:
                            raise RuntimeError(f"{key}: unsupported VLAN trunk {trunk}")
                        tags.update(range(first, last + 1))
                paths = [f"/sdn/zones/localnetwork/{bridge}/{tag}" for tag in tags]
                for path in paths or [f"/sdn/zones/localnetwork/{bridge}"]:
                    self.require_permissions(path, {"SDN.Use"})
        if any(r.get("sid") == f"ct:{cfg.vmid}" for r in api.cluster.ha.resources.get()):
            raise RuntimeError("HA-managed containers are not supported by destroy/recreate upgrades")
        if any(str(r.get("guest", "")) == str(cfg.vmid)
               or str(r.get("id", "")).startswith(f"{cfg.vmid}-")
               for r in api.cluster.replication.get()):
            raise RuntimeError("Containers with replication jobs are not supported")
        storages = {s["storage"]: s for s in api.nodes(node).storage.get(enabled=1)}
        self.resolve_backup_storage(storages)
        self.state["backup_storage"] = cfg.backup_storage

        def storage_info(name, content, permissions):
            info = storages.get(name, {})
            if not info.get("active") or content not in info.get("content", "").split(","):
                raise RuntimeError(f"Storage '{name}' must be active and support {content} on {node}")
            self.require_permissions(f"/storage/{name}", permissions)
            return info

        storage_info(cfg.storage, "vztmpl", {"Datastore.Audit", "Datastore.AllocateTemplate"})
        storage_info(cfg.backup_storage, "backup", {"Datastore.Audit", "Datastore.AllocateSpace"})
        self.previous_backups = {item["volid"] for item in api.nodes(node).storage(
            cfg.backup_storage).content.get(content="backup", vmid=cfg.vmid)}
        root_storage = self.client.rootfs_storage_from_config(self.config)
        storage_info(root_storage, "rootdir", {"Datastore.AllocateSpace"})
        root_volume = self.config["rootfs"].split(",", 1)[0]
        if not any(p.startswith("size=") for p in self.config["rootfs"].split(",")[1:]):
            raise RuntimeError("Saved rootfs must include its size; refusing to guess during upgrade")
        seen = {root_volume}
        volume_cache = {}

        def require_volume(storage, volume):
            if storage not in volume_cache:
                volume_cache[storage] = {v["volid"] for v in api.nodes(node).storage(
                    storage).content.get(content="rootdir", vmid=cfg.vmid)}
            if volume not in volume_cache[storage]:
                raise RuntimeError(f"Volume '{volume}' is not visible on {node}; refusing upgrade")

        require_volume(root_storage, root_volume)
        for key, definition in self.mounts.items():
            volume, options = self.mount_parts(definition)
            if volume.startswith("/"):
                raise RuntimeError(f"{key}: host bind/device mounts cannot be recreated with API tokens")
            if ":" not in volume or options.get("mp", "") in ("", "/"):
                raise RuntimeError(f"{key}: unsupported mount definition: {definition}")
            storage, name = volume.split(":", 1)
            info = storage_info(storage, "rootdir", {"Datastore.AllocateSpace"})
            backend = info.get("type")
            if not self.owned_volume(backend, name, cfg.vmid):
                raise RuntimeError(f"{key}: preservation requires an owned ZFS subvolume "
                                   "or LVM-thin volume; this backend/volume is unsupported")
            self.storage_types[storage] = backend
            if volume in seen:
                raise RuntimeError(f"{key}: the same volume is referenced more than once")
            require_volume(storage, volume)
            seen.add(volume)
        self.state["storage_types"] = self.storage_types
        if self.mounts:
            self.holder = int(api.cluster.nextid.get())
            if self.holder == cfg.vmid:
                raise RuntimeError("Temporary VMID conflicts with source VMID")
            self.require_permissions(f"/vms/{self.holder}", self.VM_PRIVILEGES)
            self.state["holder_vmid"] = self.holder
        # Force parameter translation now, so invalid sizes fail before shutdown.
        self.client._config_to_create_params(self.config)
        print(f"  Preflight passed: {len(self.mounts)} managed data mount(s) to preserve")

    def save(self, phase: str):
        self.state["phase"] = phase
        temporary = self.path.with_suffix(".json.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            os.chmod(temporary, 0o600)
            json.dump(self.state, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(self.path)

    def begin(self):
        # Exclusive creation prevents two local invocations from sharing a journal.
        with self.path.open("x", encoding="utf-8") as handle:
            os.chmod(self.path, 0o600)
            json.dump(self.state, handle, indent=2)
        self.save("planned")

    def task(self, label, submit):
        # Persist intent *before* POST: a lost response may still have started work.
        self.save(label + " (submitting)")
        upid = submit()
        self.state["tasks"].append({"label": label, "upid": upid})
        self.save(label + " (waiting)")
        self.client.wait_for_task(upid, label=label)
        self.save(label + " (finished)")

    def get_config(self, vmid):
        return self.client.api.nodes(self.client.node).lxc(vmid).config.get()

    def prepare_holder(self, ostemplate):
        if self.holder is None:
            return
        params = self.client._config_to_create_params(self.config)
        # No network, mounts, or automatic start. Validate the saved non-network
        # create options by using them for this otherwise disposable CT as well.
        params = {k: v for k, v in params.items()
                  if not re.fullmatch(r"(?:mp|net)\d+", k) and k not in {"tags", "startup"}}
        params.update(vmid=self.holder, ostemplate=ostemplate, start=0, onboot=0,
                      hostname=f"pve-oci-hold-{self.client.cfg.vmid}")
        self.task("Create holding container", lambda: self.client.api.nodes(
            self.client.node).lxc.create(**params))
        holder_config = self.get_config(self.holder)
        # These raw settings cannot be submitted through the create API. Verify
        # that OCI extraction regenerated them before touching the source CT.
        if dict(holder_config.get("lxc", [])) != dict(self.config.get("lxc", [])):
            raise RuntimeError("New image generates different LXC runtime settings; "
                               "refusing shutdown rather than losing an override")
        self.state["holder_rootfs"] = holder_config["rootfs"].split(",", 1)[0]
        self.save("holder ready")

    def transfer(self, source, target, key):
        source_config, target_config = self.get_config(source), self.get_config(target)
        old_volume, options = self.mount_parts(source_config[key])
        if key in target_config:
            raise RuntimeError(f"Refusing to overwrite {key} on CT {target}")
        self.task(f"Move {key} from CT {source} to CT {target}", lambda:
                  self.client.api.nodes(self.client.node).lxc(source).move_volume.post(**{
                      "volume": key, "target-vmid": target, "target-volume": key,
                      "digest": source_config["digest"], "target-digest": target_config["digest"],
                  }))
        after_source, after_target = self.get_config(source), self.get_config(target)
        new_volume, new_options = self.mount_parts(after_target.get(key, ""))
        storage = old_volume.split(":", 1)[0]
        new_storage, _, new_name = new_volume.partition(":")
        if (key in after_source or old_volume in [v.split(",", 1)[0]
                for k, v in after_source.items() if re.fullmatch(r"(?:mp|unused)\d+", k)]
                or new_storage != storage
                or not self.owned_volume(self.storage_types.get(storage), new_name, target)
                or new_options != options):
            raise RuntimeError(f"Could not verify reassignment of {key}; retained recovery state")
        self.state.setdefault("locations", {})[key] = {"vmid": target, "volume": new_volume}
        self.save(f"{key} verified on CT {target}")

    def park(self):
        for key in self.mounts:
            self.transfer(self.client.cfg.vmid, self.holder, key)
        source = self.get_config(self.client.cfg.vmid)
        if any(re.fullmatch(r"(?:mp|unused)\d+", k) for k in source):
            raise RuntimeError("Source still references data/unused volumes; refusing destruction")
        self.check_config(source)
        without_mounts = lambda config: {k: v for k, v in config.items()
                                        if k != "digest" and k not in self.mounts}
        if without_mounts(source) != without_mounts(self.config):
            raise RuntimeError("Source configuration changed while parking data; refusing destruction")
        self.save("data parked; source ready for destruction")

    def reattach(self):
        for key in self.mounts:
            self.transfer(self.holder, self.client.cfg.vmid, key)
        self.save("data reattached")

    def restore_environment(self):
        """OCI extraction overwrites env; reapply saved overrides before start."""
        saved = self.environment(self.config.get("env", ""))
        if not saved:
            return
        if self.client.get_status().get("status") != "stopped":
            raise RuntimeError("Replacement must be stopped before restoring environment")
        current = self.get_config(self.client.cfg.vmid)
        merged = self.environment(current.get("env", ""))
        merged.update(saved)
        self.save("Restoring saved environment (submitting)")
        self.client.api.nodes(self.client.node).lxc(self.client.cfg.vmid).config.put(
            env="\0".join(f"{name}={value}" for name, value in merged.items()),
            digest=current["digest"],
        )
        restored = self.get_config(self.client.cfg.vmid)
        if self.environment(restored.get("env", "")) != merged:
            raise RuntimeError("Saved environment could not be verified; refusing startup")
        self.save("saved environment restored")

    def cleanup_holder(self):
        if self.holder is None:
            return
        config = self.get_config(self.holder)
        if (any(re.fullmatch(r"(?:mp|unused)\d+", k) for k in config)
                or config["rootfs"].split(",", 1)[0] != self.state["holder_rootfs"]):
            raise RuntimeError(f"Holding CT {self.holder} is not empty; refusing to delete it")
        self.task("Delete empty holding container", lambda:
                  self.client.api.nodes(self.client.node).lxc(self.holder).delete(**{
                      "purge": 0, "destroy-unreferenced-disks": 0}))

    def failure_message(self):
        print(f"  Upgrade interrupted. Recovery record: {self.path.resolve()}")
        print(f"  CT {self.client.cfg.vmid} has been left as-is.")
        if self.holder is not None:
            print(f"  Holding CT {self.holder} has been left as-is.")
        print("  Do not delete either CT or rerun deploy until recorded tasks and volume locations are checked.")
        print("  The backup and any preserved data volumes have not been cleaned up.")


# ---------------------------------------------------------------------------
# Deploy orchestrator (create or upgrade)
# ---------------------------------------------------------------------------

def deploy(cfg: DeployConfig):
    """Unified deploy: creates if new, upgrades if existing."""
    if UpgradePreservation.state_path(cfg.vmid).exists():
        raise RuntimeError(f"Unfinished upgrade: inspect {UpgradePreservation.state_path(cfg.vmid)}; "
                           "refusing to deploy or create a fresh container")
    client = PVEClient(cfg)
    print(f"Node: {client.node}")

    # Also detect the holder remotely when the local journal is unavailable
    # (for example, a rerun from another working directory).
    holders = [r["vmid"] for r in client.api.cluster.resources.get(type="vm")
               if r.get("name") == f"pve-oci-hold-{cfg.vmid}"]
    if holders:
        raise RuntimeError(f"Holding container(s) {holders} exist for CT {cfg.vmid}; "
                           "resolve the interrupted upgrade before deploying again")

    exists = client.container_exists()

    # 0. Resolve template storage: prompt if not explicitly provided
    if not cfg.storage:
        storages = client.list_template_storages()
        if not storages:
            raise RuntimeError(
                f"No storages on node '{client.node}' support container templates (vztmpl)."
            )
        if len(storages) == 1:
            cfg.storage = storages[0]["storage"]
            print(f"  Auto-selected template storage: {cfg.storage}")
        else:
            print("\n  Available storages for OCI image / templates:")
            for i, s in enumerate(storages, 1):
                avail_gb = s["avail"] / (1024 ** 3)
                total_gb = s["total"] / (1024 ** 3)
                print(f"    {i}) {s['storage']}  ({s['type']}, "
                      f"{avail_gb:.1f} GB free / {total_gb:.1f} GB total)")
            while True:
                try:
                    choice = int(input(f"\n  Select template storage [1-{len(storages)}]: "))
                    if 1 <= choice <= len(storages):
                        cfg.storage = storages[choice - 1]["storage"]
                        break
                except (ValueError, EOFError):
                    pass
                print("  Invalid choice, try again.")

    # 1. Pull image
    print(f"\n[1] Pulling OCI image: {cfg.image} to storage '{cfg.storage}' ...")
    upid = client.pull_oci_image()
    client.wait_for_task(upid, label="Image pull")
    ostemplate = client.template_volid()

    if not exists:
        # --- Fresh deploy ---
        # Resolve rootfs storage: prompt if not provided
        if not cfg.rootfs_storage:
            storages = client.list_rootfs_storages()
            if not storages:
                raise RuntimeError(
                    f"No storages on node '{client.node}' support container rootfs (rootdir)."
                )
            if len(storages) == 1:
                cfg.rootfs_storage = storages[0]["storage"]
                print(f"  Auto-selected rootfs storage: {cfg.rootfs_storage}")
            else:
                print("\n  Available storages for container rootfs:")
                for i, s in enumerate(storages, 1):
                    avail_gb = s["avail"] / (1024 ** 3)
                    total_gb = s["total"] / (1024 ** 3)
                    print(f"    {i}) {s['storage']}  ({s['type']}, "
                          f"{avail_gb:.1f} GB free / {total_gb:.1f} GB total)")
                while True:
                    try:
                        choice = int(input(f"\n  Select storage [1-{len(storages)}]: "))
                        if 1 <= choice <= len(storages):
                            cfg.rootfs_storage = storages[choice - 1]["storage"]
                            break
                    except (ValueError, EOFError):
                        pass
                    print("  Invalid choice, try again.")

        print(f"\n[2] Container {cfg.vmid} does not exist — creating fresh ...")
        upid = client.create_fresh(ostemplate)
        client.wait_for_task(upid, label="Create")
        print(f"\nDone. Container {cfg.vmid} created from {cfg.image}")
    else:
        print(f"\n[2] Container {cfg.vmid} exists — upgrading ...")
        config = client.get_config()
        preservation = UpgradePreservation(client, config)
        preservation.preflight()
        was_running = client.get_status().get("status") == "running"
        preservation.state["was_running"] = was_running
        if cfg.backup_config:
            backup_path = Path(f"pve-ct-{cfg.vmid}-config-backup.json")
            backup_path.write_text(json.dumps(config, indent=2))
            print(f"  Config backed up to {backup_path}")
        preservation.begin()
        backup_volid = None
        try:
            # Build the stopped, networkless holding CT before touching the source.
            preservation.prepare_holder(ostemplate)
            if client.get_config().get("digest") != config.get("digest"):
                raise RuntimeError("Source configuration changed since preflight; refusing shutdown")
            print("\n[3] Stopping container ...")
            if was_running:
                preservation.task("Stop", client.stop)
            if client.get_status().get("status") != "stopped":
                raise RuntimeError("Source must be stopped before backup or volume reassignment")
            print("\n[4] Creating vzdump backup (safety net) ...")
            preservation.task("Vzdump backup", lambda: client.vzdump_backup(storage=cfg.backup_storage))
            backup_volid = client.find_latest_backup(cfg.backup_storage, exclude=preservation.previous_backups)
            if not backup_volid:
                raise RuntimeError("Cannot locate completed backup; refusing volume moves and destruction")
            preservation.state["backup_volid"] = backup_volid
            preservation.save("backup ready")
            if client.get_config().get("digest") != config.get("digest"):
                raise RuntimeError("Source configuration changed during backup; refusing volume moves")
            preservation.park()
            print(f"\n[5] Destroying old container (purge={cfg.purge_on_upgrade}) ...")
            preservation.task("Destroy source", lambda: client.destroy(purge=cfg.purge_on_upgrade))
            # Never send stale data-volume IDs to create. Reassignment will rename
            # and attach the existing volumes after the replacement rootfs is ready.
            create_config = {k: v for k, v in config.items() if k not in preservation.mounts}
            print("\n[6] Recreating with new image ...")
            try:
                preservation.task("Create replacement", lambda: client.create(ostemplate, create_config))
            except Exception:
                # With managed data, avoid an automatic restore that could create
                # duplicate mount volumes or race a still-running create task.
                # Retain holder, backup and UPIDs for API-assisted recovery.
                if preservation.mounts:
                    raise
                # Preserve the original root-only recovery path, but never race
                # a create task whose outcome is unknown.
                if (preservation.state["phase"] == "Create replacement (waiting)"
                        and not client.container_exists()):
                    last_task = preservation.state["tasks"][-1]["upid"]
                    status = client.api.nodes(client.node).tasks(last_task).status.get()
                    if status.get("status") == "stopped":
                        preservation.task("Restore backup", lambda: client.restore_backup(
                            backup_volid, storage=client.rootfs_storage_from_config(config)))
                        if was_running:
                            preservation.task("Start restored container", client.start)
                raise
            preservation.reattach()
            preservation.restore_environment()
            print("\n[7] Starting container ...")
            if was_running:
                preservation.task("Start", client.start)
            else:
                print("  Was stopped before upgrade, skipping start.")
            preservation.cleanup_holder()
            preservation.save("Cleaning up backup")
            client.delete_backup(backup_volid)
            preservation.save("complete")
        except BaseException:
            # KeyboardInterrupt, timeout and a lost HTTP response must not trigger
            # destructive cleanup. A remote task might still be running.
            preservation.failure_message()
            raise
        preservation.path.unlink()
        print(f"\nDone. Container {cfg.vmid} upgraded to {cfg.image}")

# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------

def rollback(cfg: DeployConfig, backup_file: str, old_template: str, no_start: bool = False):
    """Rollback to a previous config + template."""
    client = PVEClient(cfg)
    print(f"Rolling back container {cfg.vmid} using {backup_file} ...")

    config = json.loads(Path(backup_file).read_text())

    if UpgradePreservation.state_path(cfg.vmid).exists():
        raise RuntimeError("Unfinished upgrade: resolve its recovery record before rollback")
    if any(re.fullmatch(r"mp\d+", k) for k in config):
        raise RuntimeError("Template rollback with data mounts is not supported; use the preserved "
                           "volumes/recovery record or restore a full backup")
    if client.container_exists():
        current = client.get_config()
        if any(re.fullmatch(r"(?:mp|unused)\d+", k) for k in current):
            raise RuntimeError("Rollback would destroy data volumes; refusing before shutdown")
        status = client.get_status()
        was_running = status.get("status") == "running"
        if was_running:
            upid = client.stop()
            client.wait_for_task(upid, label="Stop")
        upid = client.destroy(purge=False)
        client.wait_for_task(upid, label="Destroy")
    else:
        was_running = True  # default: start after rollback unless --no-start

    upid = client.create(old_template, config)
    client.wait_for_task(upid, label="Create")

    if was_running and not no_start:
        upid = client.start()
        client.wait_for_task(upid, label="Start")
    elif no_start:
        print("  --no-start specified, skipping start.")

    print(f"Rollback complete. Container {cfg.vmid} restored.")


# ---------------------------------------------------------------------------
# Destroy
# ---------------------------------------------------------------------------

def destroy_container(cfg: DeployConfig, purge: bool = False):
    """Stop and destroy a container."""
    client = PVEClient(cfg)
    print(f"Node: {client.node}")

    if not client.container_exists():
        print(f"Container {cfg.vmid} does not exist. Nothing to do.")
        return

    status = client.get_status()
    if status.get("status") == "running":
        print(f"\n[1] Stopping container {cfg.vmid} ...")
        upid = client.stop()
        client.wait_for_task(upid, label="Stop")
    else:
        print(f"\n[1] Container {cfg.vmid} already stopped.")

    print(f"\n[2] Destroying container {cfg.vmid} (purge={purge}) ...")
    upid = client.destroy(purge=purge)
    try:
        client.wait_for_task(upid, label="Destroy")
    except RuntimeError as e:
        if "No such file" in str(e) or "rbd error" in str(e) or "unable to parse" in str(e):
            print(f"\n  Destroy failed: {e}")
            print(f"  The container references a volume that no longer exists.")
            print(f"  To force-remove, run on the Proxmox node:")
            print(f"    rm /etc/pve/lxc/{cfg.vmid}.conf")
            return
        raise
    print(f"\nDone. Container {cfg.vmid} destroyed.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def init_credentials(profile: str = "default"):
    """Interactively create or update ~/.pve/credentials."""
    creds_dir = PVE_CREDENTIALS_PATH.parent
    creds_dir.mkdir(parents=True, exist_ok=True)

    cfg = configparser.ConfigParser()
    if PVE_CREDENTIALS_PATH.exists():
        cfg.read(PVE_CREDENTIALS_PATH)

    if profile in cfg:
        print(f"Profile [{profile}] already exists in {PVE_CREDENTIALS_PATH}")
        overwrite = input("Overwrite? [y/N]: ").strip().lower()
        if overwrite != "y":
            print("Aborted.")
            return

    print(f"\nConfiguring profile [{profile}] in {PVE_CREDENTIALS_PATH}\n")
    host = input("  PVE host (e.g. 192.168.1.10): ").strip()
    token_id = input("  API token ID (e.g. user@pam!mytoken): ").strip()
    token_secret = input("  API token secret: ").strip()
    node = input("  Default node (leave empty to auto-detect): ").strip()
    verify_ssl = input("  Verify SSL? [y/N]: ").strip().lower()

    cfg[profile] = {"host": host, "token_id": token_id, "token_secret": token_secret}
    if node:
        cfg[profile]["node"] = node
    cfg[profile]["verify_ssl"] = "true" if verify_ssl == "y" else "false"

    with open(PVE_CREDENTIALS_PATH, "w") as f:
        cfg.write(f)

    print(f"\nCredentials saved to {PVE_CREDENTIALS_PATH}")


def _add_common_args(parser):
    """Add auth/connection args shared by all subcommands."""
    parser.add_argument("--profile", default="default",
                        help="Credentials profile from ~/.pve/credentials (default: default)")
    parser.add_argument("--host", default=None,
                        help="Proxmox host (or PVE_HOST env, or ~/.pve/credentials)")
    parser.add_argument("--token-id", default=None,
                        help="API token ID, e.g. user@pam!tokenname (or PVE_TOKEN_ID env)")
    parser.add_argument("--token-secret", default=None,
                        help="API token secret (or PVE_TOKEN_SECRET env)")
    parser.add_argument("--vmid", type=int, required=True, help="Container VMID")
    parser.add_argument("--node", default=None,
                        help="Proxmox node (auto-detected if omitted)")
    parser.add_argument("--verify-ssl", action="store_true", default=None,
                        help="Verify SSL certificate")


def _resolve_auth(args) -> tuple[str, str, str, str | None, bool]:
    """Resolve host, token_id, token_secret, node, verify_ssl.
    Priority: CLI flag > env var > credentials file."""
    creds = load_credentials(args.profile)

    host = args.host or os.environ.get("PVE_HOST") or creds.get("host")
    token_id = args.token_id or os.environ.get("PVE_TOKEN_ID") or creds.get("token_id")
    token_secret = args.token_secret or os.environ.get("PVE_TOKEN_SECRET") or creds.get("token_secret")
    node = args.node or os.environ.get("PVE_NODE") or creds.get("node")

    if not host:
        sys.exit("Error: --host, PVE_HOST env, or 'host' in ~/.pve/credentials is required.")
    if not token_id:
        sys.exit("Error: --token-id, PVE_TOKEN_ID env, or 'token_id' in ~/.pve/credentials is required.")
    if not token_secret:
        sys.exit("Error: --token-secret, PVE_TOKEN_SECRET env, or 'token_secret' in ~/.pve/credentials is required.")

    if args.verify_ssl is not None:
        verify_ssl = args.verify_ssl
    elif os.environ.get("PVE_VERIFY_SSL", "").lower() == "true":
        verify_ssl = True
    elif creds.get("verify_ssl") == "true":
        verify_ssl = True
    else:
        verify_ssl = False

    return host, token_id, token_secret, node or None, verify_ssl


def parse_args():
    p = argparse.ArgumentParser(
        description="Deploy & upgrade OCI-based LXC containers on Proxmox VE 9.1+",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="command", required=True)

    # -- deploy subcommand --------------------------------------------------
    dp = sub.add_parser("deploy", help="Create or upgrade a container from an OCI image")
    _add_common_args(dp)
    dp.add_argument("--image", required=True,
                    help="OCI image reference, e.g. docker.io/library/nginx:2.0")
    dp.add_argument("--storage", default=None,
                    help="Storage for OCI image / templates (interactive if omitted)")
    dp.add_argument("--rootfs-storage", default=None,
                    help="Storage for container rootfs (interactive if omitted)")
    dp.add_argument("--backup-storage", default=None,
                    help="Storage for upgrade backups, including PBS (defaults to template storage "
                         "if backup-capable, otherwise selected from active backup storages)")
    dp.add_argument("--no-backup", action="store_true", help="Skip config backup on upgrade")
    dp.add_argument("--poll-timeout", type=int, default=300)
    # Create-specific options (only used for fresh deploys)
    dp.add_argument("--hostname", help="Container hostname (defaults to image name)")
    dp.add_argument("--memory", type=int, default=512, help="Memory in MB (default: 512)")
    dp.add_argument("--swap", type=int, default=256, help="Swap in MB (default: 256)")
    dp.add_argument("--cores", type=int, default=1, help="CPU cores (default: 1)")
    dp.add_argument("--rootfs-size", default="8", help="Root disk size in GB (default: 8)")
    dp.add_argument("--net0", help="Network config, e.g. name=eth0,bridge=vmbr0,ip=dhcp")
    dp.add_argument("--net1", help="Second network interface (optional)")
    dp.add_argument("--mp0", help="Mount point 0, e.g. /data,mp=/app/data")
    dp.add_argument("--mp1", help="Mount point 1 (optional)")
    dp.add_argument("--mp2", help="Mount point 2 (optional)")
    # --unprivileged is the default; only --privileged flips it
    # No explicit --unprivileged flag needed (it's always true unless --privileged)
    dp.add_argument("--privileged", action="store_true",
                    help="Create as privileged container")
    dp.add_argument("--no-start", action="store_true",
                    help="Don't start after fresh create")
    dp.add_argument("--purge-on-upgrade", action="store_true",
                    help="Purge volumes, firewall refs, and replication jobs when destroying "
                         "during upgrade (preserved data volumes remain on the holding CT)")

    # -- rollback subcommand ------------------------------------------------
    rb = sub.add_parser("rollback", help="Rollback a container to a previous config")
    _add_common_args(rb)
    rb.add_argument("--backup-file", required=True,
                    help="Path to the config backup JSON")
    rb.add_argument("--template", required=True,
                    help="Old template volid, e.g. local:vztmpl/nginx-1.0.tar.zst")
    rb.add_argument("--no-start", action="store_true",
                    help="Don't start the container after rollback")

    # -- destroy subcommand -------------------------------------------------
    ds = sub.add_parser("destroy", help="Stop and destroy a container")
    _add_common_args(ds)
    ds.add_argument("--purge", action="store_true",
                    help="Also remove replication jobs and firewall refs")

    # -- init subcommand ----------------------------------------------------
    ip = sub.add_parser("init", help="Create ~/.pve/credentials file interactively")
    ip.add_argument("--profile", default="default",
                    help="Profile name to create (default: default)")

    return p.parse_args()


def main():
    args = parse_args()

    if args.command == "init":
        init_credentials(args.profile)
        return

    host, token_id, token_secret, node, verify_ssl = _resolve_auth(args)

    if args.command == "deploy":
        # Collect net/mp args into dicts
        net = {}
        for i in range(2):
            val = getattr(args, f"net{i}", None)
            if val:
                net[f"net{i}"] = val
        mp = {}
        for i in range(3):
            val = getattr(args, f"mp{i}", None)
            if val:
                mp[f"mp{i}"] = val

        cfg = DeployConfig(
            host=host,
            token_id=token_id,
            token_secret=token_secret,
            vmid=args.vmid,
            image=args.image,
            node=node,
            storage=args.storage,
            rootfs_storage=args.rootfs_storage,
            backup_storage=args.backup_storage,
            verify_ssl=verify_ssl,
            backup_config=not args.no_backup,
            poll_timeout=args.poll_timeout,
            hostname=args.hostname,
            memory=args.memory,
            swap=args.swap,
            cores=args.cores,
            rootfs_size=args.rootfs_size,
            net=net,
            mp=mp,
            start_after_create=not args.no_start,
            unprivileged=not args.privileged,
            purge_on_upgrade=args.purge_on_upgrade,
        )
        deploy(cfg)

    elif args.command == "rollback":
        cfg = DeployConfig(
            host=host,
            token_id=token_id,
            token_secret=token_secret,
            vmid=args.vmid,
            image="",
            node=node,
            verify_ssl=verify_ssl,
        )
        rollback(cfg, args.backup_file, args.template, no_start=args.no_start)

    elif args.command == "destroy":
        cfg = DeployConfig(
            host=host,
            token_id=token_id,
            token_secret=token_secret,
            vmid=args.vmid,
            image="",
            node=node,
            verify_ssl=verify_ssl,
        )
        destroy_container(cfg, purge=args.purge)


if __name__ == "__main__":
    main()
