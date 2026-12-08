"""Stateful API model: no Proxmox host or credentials are used by these tests."""
import copy
import io
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from pve_oci_upgrade import DeployConfig, PVEClient, UpgradePreservation, deploy, rollback


class APIFixture:
    def __init__(self, mounts=2, backend="zfspool"):
        self.cfg = DeployConfig(host="test", token_id="test@pve!token", token_secret="unused",
                                vmid=120, image="test/image:2", node="pve2", storage="templates")
        self.disk_storage = "local-lvm" if backend == "lvmthin" else "local-zfs"
        self.disk_prefix = "vm" if backend == "lvmthin" else "subvol"
        self.configs = {120: {
            "rootfs": f"{self.disk_storage}:{self.disk_prefix}-120-disk-0,size=8G", "hostname": "kuma",
            "unprivileged": 1, "memory": 512, "meta": "ctime=1", "lxc": [],
            "net0": "name=eth0,bridge=vmbr0,ip=dhcp",
        }}
        for i in range(mounts):
            self.configs[120][f"mp{i}"] = (
                f"{self.disk_storage}:{self.disk_prefix}-120-disk-{i + 1},mp=/data{i},backup=1,size=16G")
        self.original = copy.deepcopy(self.configs[120])
        self.volumes = {v.split(",")[0]: ("old root" if k == "rootfs" else f"data:{k}")
                        for k, v in self.configs[120].items() if k == "rootfs" or k.startswith("mp")}
        self.statuses = {120: "running"}
        self.events = []
        self.blocked_permission = None
        self.snapshots = [{"name": "current"}]
        self.pending = []
        self.ha = []
        self.replication = []
        self.storage_type = backend
        self.extra_storages = []
        self.storage_endpoints = {}
        self.last_backup_storage = None
        self.backup_content = "vztmpl,backup"
        self.fail_move = None
        self.fail_create = False
        self.fail_wait = None
        self.skip_move = False
        self.backup_found = True
        self.image_env = "PATH=/usr/bin"
        self.image_lxc = []
        self.serial = 0
        self.api = Mock()
        self.node = Mock()
        self.api.nodes.return_value = self.node
        self.api.cluster.nextid.get.return_value = 121
        self.api.cluster.resources.get.side_effect = lambda **kw: [
            {"vmid": vmid, "name": c.get("hostname", "")} for vmid, c in self.configs.items()]
        self.api.cluster.ha.resources.get.side_effect = lambda: self.ha
        self.api.cluster.replication.get.side_effect = lambda: self.replication
        self.api.access.permissions.get.side_effect = self.permissions
        self.node.network.get.return_value = [{"iface": "vmbr0", "type": "bridge"}]
        self.node.storage.get.side_effect = lambda **kw: self.storage_records()
        self.node.storage.side_effect = self.storage_endpoint
        self.node.lxc.side_effect = self.endpoint
        self.node.lxc.create.side_effect = self.create
        self.node.vzdump.create.side_effect = self.backup
        self.endpoints = {}
        self.client = object.__new__(PVEClient)
        self.client.cfg, self.client.node, self.client.api = self.cfg, "pve2", self.api
        self.client.pull_oci_image = Mock(return_value="pull")
        self.client.template_volid = Mock(return_value="templates:vztmpl/image.tar")
        self.client.wait_for_task = self.wait
        self.client.delete_backup = Mock()

    def storage_records(self):
        return [
            {"storage": "templates", "type": "dir", "active": 1, "content": self.backup_content},
            {"storage": self.disk_storage, "type": self.storage_type, "active": 1, "content": "rootdir"},
            *self.extra_storages,
        ]

    def storage_endpoint(self, storage):
        if storage not in self.storage_endpoints:
            endpoint = self.storage_endpoints[storage] = Mock()
            endpoint.content.get.side_effect = lambda **kw: self.contents(storage, **kw)
        return self.storage_endpoints[storage]

    def contents(self, storage, **params):
        if params.get("content") == "rootdir":
            return [{"volid": v} for v in self.volumes if v.split(":")[0] == storage]
        if self.backup_found and self.last_backup_storage == storage:
            volid = (f"{storage}:backup/ct/120/2026-12-08T00:00:00Z" if storage == "pbs1"
                     else f"{storage}:backup/120.tar.zst")
            return [{"volid": volid, "ctime": 1}]
        return []

    def volume_id(self, storage, vmid, index):
        backend = next(s["type"] for s in self.storage_records() if s["storage"] == storage)
        prefix = "vm" if backend == "lvmthin" else "subvol"
        return f"{storage}:{prefix}-{vmid}-disk-{index}"

    def permissions(self, path):
        privileges = UpgradePreservation.VM_PRIVILEGES | {
            "Sys.Audit", "Sys.Modify", "Sys.AccessNetwork", "Datastore.Audit",
            "Datastore.AllocateSpace", "Datastore.AllocateTemplate", "SDN.Use"}
        result = {p: 1 for p in privileges}
        if self.blocked_permission:
            result.pop(self.blocked_permission, None)
        return {path: result}

    def get_config(self, vmid):
        return dict(self.configs[vmid], digest=hashlib.sha1(
            json.dumps(self.configs[vmid], sort_keys=True).encode()).hexdigest())

    def endpoint(self, vmid):
        if vmid not in self.endpoints:
            endpoint = self.endpoints[vmid] = Mock()
            endpoint.config.get.side_effect = lambda **kw: self.get_config(vmid)
            endpoint.config.put.side_effect = lambda **kw: self.update(vmid, **kw)
            endpoint.status.current.get.side_effect = lambda: {"status": self.statuses[vmid]}
            endpoint.snapshot.get.side_effect = lambda: self.snapshots if vmid == 120 else []
            endpoint.pending.get.side_effect = lambda: self.pending
            endpoint.firewall.rules.get.return_value = []
            endpoint.firewall.options.get.return_value = {}
            endpoint.firewall.aliases.get.return_value = []
            endpoint.firewall.ipset.get.return_value = []
            endpoint.status.shutdown.post.side_effect = lambda **kw: self.stop(vmid)
            endpoint.status.start.post.side_effect = lambda: self.start(vmid)
            endpoint.delete.side_effect = lambda **kw: self.delete(vmid, **kw)
            endpoint.move_volume.post.side_effect = lambda **kw: self.move(vmid, **kw)
        return self.endpoints[vmid]

    def create(self, **params):
        vmid = params.pop("vmid")
        self.events.append(("create", vmid, copy.deepcopy(params)))
        if vmid == 120 and self.fail_create:
            raise RuntimeError("create rejected")
        assert vmid not in self.configs
        assert params.get("start", 0) == 0
        config = {k: v for k, v in params.items() if k not in {"start", "ostemplate"}}
        storage = config["rootfs"].split(":")[0]
        root = self.volume_id(storage, vmid, 0)
        config["rootfs"] = root + ",size=8G"
        config["lxc"] = copy.deepcopy(self.image_lxc)
        config["env"] = self.image_env
        self.volumes[root] = "new root"
        self.configs[vmid], self.statuses[vmid] = config, "stopped"
        self.serial += 1
        return f"create-{vmid}"

    def update(self, vmid, **params):
        self.events.append(("config", vmid))
        assert self.statuses[vmid] == "stopped"
        assert params.pop("digest") == self.get_config(vmid)["digest"]
        self.configs[vmid].update(params)

    def stop(self, vmid):
        self.events.append(("stop", vmid))
        self.statuses[vmid] = "stopped"
        return f"stop-{vmid}"

    def start(self, vmid):
        self.events.append(("start", vmid))
        # Starting a replacement before every data volume is back is forbidden.
        if vmid == 120:
            assert all(k in self.configs[120] for k in self.original if k.startswith("mp"))
        self.statuses[vmid] = "running"
        return f"start-{vmid}"

    def backup(self, **params):
        self.events.append(("backup", params["vmid"]))
        self.last_backup_storage = params["storage"]
        return "backup"

    def delete(self, vmid, **params):
        self.events.append(("delete", vmid, params))
        assert params["destroy-unreferenced-disks"] == 0
        for key, definition in self.configs[vmid].items():
            if key == "rootfs" or key.startswith(("mp", "unused")):
                self.volumes.pop(definition.split(",")[0], None)
        del self.configs[vmid]
        del self.statuses[vmid]
        self.serial += 1
        return f"delete-{vmid}"

    def move(self, source, **params):
        target, key = params["target-vmid"], params["volume"]
        assert params["target-volume"] == key
        assert "digest" in params and "target-digest" in params
        self.events.append(("move", source, target, key))
        if self.fail_move == (source, key):
            raise RuntimeError("move rejected")
        if not self.skip_move:
            definition = self.configs[source].pop(key)
            volume, options = definition.split(",", 1)
            new_volume = self.volume_id(volume.split(":")[0], target, volume.rsplit("-", 1)[1])
            self.volumes[new_volume] = self.volumes.pop(volume)
            self.configs[target][key] = new_volume + "," + options
            self.serial += 1
        return f"move-{source}-{target}-{key}"

    def wait(self, upid, label="task"):
        if label == self.fail_wait:
            raise TimeoutError("remote outcome unknown")

    def run(self):
        with patch("pve_oci_upgrade.PVEClient", return_value=self.client):
            deploy(self.cfg)


class PreservationTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.directory.name)
        self.output = redirect_stdout(io.StringIO())
        self.output.__enter__()

    def tearDown(self):
        self.output.__exit__(None, None, None)
        os.chdir(self.old_cwd)
        self.directory.cleanup()

    def state(self):
        return json.loads(Path("pve-ct-120-upgrade-state.json").read_text())

    def assert_rejected_before_mutation(self, fixture):
        with self.assertRaises((RuntimeError, ValueError)):
            fixture.run()
        self.assertEqual(fixture.events, [])
        self.assertEqual(fixture.statuses[120], "running")
        self.assertFalse(Path("pve-ct-120-upgrade-state.json").exists())


class PreservationTests(PreservationTestCase):
    def test_success_preserves_multiple_volumes_and_removes_empty_holder(self):
        fixture = APIFixture()
        fixture.run()
        self.assertEqual(set(fixture.configs), {120})
        self.assertEqual(fixture.statuses[120], "running")
        self.assertEqual(fixture.volumes["local-zfs:subvol-120-disk-0"], "new root")
        for i in range(2):
            self.assertEqual(fixture.volumes[f"local-zfs:subvol-120-disk-{i + 1}"], f"data:mp{i}")
            self.assertEqual(fixture.configs[120][f"mp{i}"], fixture.original[f"mp{i}"])
        fixture.client.delete_backup.assert_called_once_with("templates:backup/120.tar.zst")
        self.assertFalse(Path("pve-ct-120-upgrade-state.json").exists())
        replacement = next(e for e in fixture.events if e[:2] == ("create", 120))[2]
        self.assertNotIn("meta", replacement)
        self.assertFalse(any(k.startswith("mp") for k in replacement))
        self.assertLess(fixture.events.index(("move", 121, 120, "mp1")),
                        fixture.events.index(("start", 120)))

    def test_oci_generated_lxc_settings_are_regenerated(self):
        fixture = APIFixture()
        fixture.image_lxc = [["lxc.init.cwd", "/app"], ["lxc.signal.halt", "SIGTERM"]]
        fixture.configs[120].update(lxc=copy.deepcopy(fixture.image_lxc), entrypoint="node server.js")
        fixture.run()
        self.assertEqual(fixture.configs[120]["lxc"], fixture.image_lxc)

    def test_changed_oci_lxc_settings_block_shutdown(self):
        fixture = APIFixture()
        fixture.configs[120].update(lxc=[["lxc.init.cwd", "/custom"]], entrypoint="node server.js")
        fixture.image_lxc = [["lxc.init.cwd", "/app"]]
        with self.assertRaisesRegex(RuntimeError, "different LXC runtime"):
            fixture.run()
        self.assertEqual(fixture.statuses[120], "running")
        self.assertFalse(any(e[0] in {"stop", "move", "delete"} for e in fixture.events))

    def test_saved_environment_overrides_image_defaults_before_start(self):
        fixture = APIFixture()
        fixture.configs[120]["env"] = "UPTIME_KUMA_PORT=80\0TOKEN=a=b"
        fixture.image_env = "UPTIME_KUMA_PORT=3001\0NEW_DEFAULT=keep"
        fixture.run()
        self.assertEqual(UpgradePreservation.environment(fixture.configs[120]["env"]), {
            "UPTIME_KUMA_PORT": "80", "TOKEN": "a=b", "NEW_DEFAULT": "keep"})
        self.assertLess(fixture.events.index(("config", 120)), fixture.events.index(("start", 120)))

    def test_environment_update_failure_preserves_recovery_state(self):
        fixture = APIFixture()
        fixture.configs[120]["env"] = "UPTIME_KUMA_PORT=80"
        fixture.endpoint(120).config.put.side_effect = RuntimeError("environment update rejected")
        with self.assertRaisesRegex(RuntimeError, "environment update rejected"):
            fixture.run()
        self.assertNotIn(("start", 120), fixture.events)
        self.assertIn(121, fixture.configs)
        self.assertIn("mp0", fixture.configs[120])
        fixture.client.delete_backup.assert_not_called()
        self.assertEqual(self.state()["phase"], "Restoring saved environment (submitting)")

    def test_invalid_saved_environment_aborts_before_mutation(self):
        for env in ["INVALID", "=empty-name", "DUP=1\0DUP=2"]:
            with self.subTest(env=env):
                fixture = APIFixture()
                fixture.configs[120]["env"] = env
                self.assert_rejected_before_mutation(fixture)

    def test_stopped_source_stays_stopped(self):
        fixture = APIFixture()
        fixture.statuses[120] = "stopped"
        fixture.run()
        self.assertEqual(fixture.statuses[120], "stopped")
        self.assertFalse(any(e[0] == "start" for e in fixture.events))

    def test_root_only_upgrade_uses_no_holder(self):
        fixture = APIFixture(mounts=0)
        fixture.run()
        self.assertFalse(any(e[0] == "move" or e[:2] == ("create", 121) for e in fixture.events))

    def test_unsupported_configs_are_rejected_before_mutation(self):
        cases = [
            {"lock": "backup"}, {"protection": 1}, {"template": 1},
            {"lxc": [["lxc.idmap", "u 0 100000 65536"]]},
            {"hookscript": "local:snippets/hook.pl"}, {"dev0": "/dev/dri/renderD128"},
            {"features": "keyctl=1"}, {"features": "nesting=1", "unprivileged": 0},
            {"unused0": "local-zfs:subvol-120-disk-9"},
            {"mp0": "/mnt/data,mp=/app/data"},
            {"mp0": "local-zfs:subvol-999-disk-1,mp=/app/data"},
            {"mp0": "local-zfs:basevol-120-disk-1,mp=/app/data"},
            {"mp0": "local-zfs:subvol-120-disk-1,mp=/"},
            {"mp1": "local-zfs:subvol-120-disk-1,mp=/same"},
            {"rootfs": "local-zfs:subvol-120-disk-0"},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                fixture = APIFixture()
                fixture.configs[120].update(changes)
                self.assert_rejected_before_mutation(fixture)

    def test_api_preflight_failures_are_rejected_before_mutation(self):
        cases = [("snapshots", [{"name": "current"}, {"name": "before"}]),
                 ("pending", [{"key": "memory", "pending": 1024}]),
                 ("storage_type", "rbd"), ("backup_content", "vztmpl"),
                 ("ha", [{"sid": "ct:120"}]), ("replication", [{"id": "120-0"}])]
        for attribute, value in cases:
            with self.subTest(attribute=attribute):
                fixture = APIFixture()
                setattr(fixture, attribute, value)
                self.assert_rejected_before_mutation(fixture)
        for privilege in UpgradePreservation.VM_PRIVILEGES | {"Sys.AccessNetwork", "SDN.Use"}:
            with self.subTest(privilege=privilege):
                fixture = APIFixture()
                fixture.blocked_permission = privilege
                self.assert_rejected_before_mutation(fixture)

    def test_changed_configuration_aborts_before_shutdown(self):
        fixture = APIFixture()
        create = fixture.create
        def changed_create(**params):
            upid = create(**params)
            fixture.configs[120]["memory"] = 1024
            return upid
        fixture.node.lxc.create.side_effect = changed_create
        with self.assertRaisesRegex(RuntimeError, "changed since preflight"):
            fixture.run()
        self.assertFalse(any(e[0] in {"stop", "move", "delete"} for e in fixture.events))

    def test_helper_schema_failure_leaves_running_source_untouched(self):
        fixture = APIFixture()
        fixture.node.lxc.create.side_effect = RuntimeError("unsupported create property")
        with self.assertRaisesRegex(RuntimeError, "unsupported create"):
            fixture.run()
        self.assertEqual(fixture.statuses[120], "running")
        self.assertEqual(fixture.events, [])

    def test_missing_volume_and_sdn_vnet_are_rejected(self):
        fixture = APIFixture()
        fixture.volumes.pop("local-zfs:subvol-120-disk-1")
        self.assert_rejected_before_mutation(fixture)
        fixture = APIFixture()
        fixture.configs[120]["net0"] = "name=eth0,bridge=sdnvnet,ip=dhcp"
        self.assert_rejected_before_mutation(fixture)

    def test_firewall_configuration_is_rejected(self):
        for endpoint, response in [("rules", [{"action": "ACCEPT"}]),
                                   ("options", {"enable": 1}),
                                   ("aliases", [{"name": "host"}]),
                                   ("ipset", [{"name": "allowed"}])]:
            fixture = APIFixture()
            getattr(fixture.endpoint(120).firewall, endpoint).get.return_value = response
            self.assert_rejected_before_mutation(fixture)

    def test_remote_holder_blocks_rerun_without_local_journal(self):
        fixture = APIFixture()
        fixture.configs[121] = {"hostname": "pve-oci-hold-120"}
        self.assert_rejected_before_mutation(fixture)

    def test_start_failure_retains_journal_holder_and_backup(self):
        fixture = APIFixture()
        fixture.fail_wait = "Start"
        with self.assertRaises(TimeoutError):
            fixture.run()
        self.assertIn(121, fixture.configs)
        self.assertEqual(self.state()["phase"], "Start (waiting)")
        fixture.client.delete_backup.assert_not_called()

    def test_permission_must_propagate_to_recreated_and_holding_cts(self):
        fixture = APIFixture()
        permissions = fixture.permissions
        def no_propagation(path):
            response = permissions(path)
            if path == "/vms":
                response[path]["VM.Allocate"] = 0
            return response
        fixture.api.access.permissions.get.side_effect = no_propagation
        self.assert_rejected_before_mutation(fixture)

    def test_journal_is_private_and_excludes_api_credentials(self):
        fixture = APIFixture()
        fixture.fail_move = (120, "mp1")
        with self.assertRaises(RuntimeError):
            fixture.run()
        path = Path("pve-ct-120-upgrade-state.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("token_secret", path.read_text())
        self.assertNotIn("token_id", path.read_text())

    def test_partial_parking_failure_keeps_both_cts_and_backup(self):
        fixture = APIFixture()
        fixture.fail_move = (120, "mp1")
        with self.assertRaisesRegex(RuntimeError, "move rejected"):
            fixture.run()
        self.assertIn("mp0", fixture.configs[121])
        self.assertIn("mp1", fixture.configs[120])
        self.assertFalse(any(e[0] == "delete" for e in fixture.events))
        fixture.client.delete_backup.assert_not_called()
        self.assertEqual(self.state()["locations"]["mp0"]["vmid"], 121)

    def test_unverified_move_prevents_source_destruction(self):
        fixture = APIFixture()
        fixture.skip_move = True
        with self.assertRaisesRegex(RuntimeError, "Could not verify"):
            fixture.run()
        self.assertFalse(any(e[0] == "delete" for e in fixture.events))
        fixture.client.delete_backup.assert_not_called()

    def test_recreate_failure_keeps_original_data_on_holder(self):
        fixture = APIFixture()
        fixture.fail_create = True
        with self.assertRaisesRegex(RuntimeError, "create rejected"):
            fixture.run()
        self.assertNotIn(120, fixture.configs)
        self.assertIn(121, fixture.configs)
        self.assertEqual(fixture.volumes["local-zfs:subvol-121-disk-1"], "data:mp0")
        fixture.client.delete_backup.assert_not_called()
        self.assertEqual(self.state()["holder_vmid"], 121)
        # A rerun must not silently create a fresh CT now that source is absent.
        with patch("pve_oci_upgrade.PVEClient") as constructor:
            with self.assertRaisesRegex(RuntimeError, "Unfinished upgrade"):
                deploy(fixture.cfg)
            constructor.assert_not_called()

    def test_partial_reattach_failure_does_not_start_or_delete_holder(self):
        fixture = APIFixture()
        fixture.fail_move = (121, "mp1")
        with self.assertRaisesRegex(RuntimeError, "move rejected"):
            fixture.run()
        self.assertIn("mp0", fixture.configs[120])
        self.assertIn("mp1", fixture.configs[121])
        self.assertNotIn(("start", 120), fixture.events)
        self.assertFalse(any(e[:2] == ("delete", 121) for e in fixture.events))
        fixture.client.delete_backup.assert_not_called()

    def test_timeout_never_cleans_up_a_possibly_active_transfer(self):
        fixture = APIFixture()
        fixture.fail_wait = "Move mp0 from CT 120 to CT 121"
        with self.assertRaises(TimeoutError):
            fixture.run()
        state = self.state()
        self.assertTrue(state["phase"].endswith("(waiting)"))
        self.assertEqual(state["tasks"][-1]["upid"], "move-120-121-mp0")
        self.assertFalse(any(e[0] == "delete" for e in fixture.events))
        fixture.client.delete_backup.assert_not_called()

    def test_old_backup_is_not_accepted_as_this_runs_safety_backup(self):
        fixture = APIFixture()
        fixture.storage_endpoint("templates").content.get.side_effect = lambda **kw: (
            [{"volid": v} for v in fixture.volumes] if kw.get("content") == "rootdir" else
            [{"volid": "templates:backup/old-120.tar.zst", "ctime": 1}])
        with self.assertRaisesRegex(RuntimeError, "Cannot locate"):
            fixture.run()
        self.assertFalse(any(e[0] in {"move", "delete"} for e in fixture.events))

    def test_missing_backup_aborts_before_moves(self):
        fixture = APIFixture()
        fixture.backup_found = False
        with self.assertRaisesRegex(RuntimeError, "Cannot locate"):
            fixture.run()
        self.assertFalse(any(e[0] in {"move", "delete"} for e in fixture.events))

    def test_holder_with_data_cannot_be_cleaned_up(self):
        fixture = APIFixture()
        plan = UpgradePreservation(fixture.client, fixture.client.get_config())
        plan.holder = 121
        fixture.configs[121] = dict(fixture.original)
        plan.state["holder_rootfs"] = fixture.original["rootfs"].split(",")[0]
        with self.assertRaisesRegex(RuntimeError, "not empty"):
            plan.cleanup_holder()
        self.assertEqual(fixture.events, [])

    def test_legacy_rollback_rejects_data_before_stopping(self):
        fixture = APIFixture()
        Path("backup.json").write_text(json.dumps(fixture.original))
        with patch("pve_oci_upgrade.PVEClient", return_value=fixture.client):
            with self.assertRaisesRegex(RuntimeError, "data mounts"):
                rollback(fixture.cfg, "backup.json", "templates:vztmpl/old.tar")
        self.assertEqual(fixture.events, [])


if __name__ == "__main__":
    unittest.main()
