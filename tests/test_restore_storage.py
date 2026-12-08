import unittest
from unittest.mock import Mock

from pve_oci_upgrade import PVEClient


class RestoreStorageTests(unittest.TestCase):
    def test_extracts_storage_from_saved_rootfs(self):
        for rootfs, expected in [
            ("local-zfs:subvol-120-disk-0,size=8G", "local-zfs"),
            ("ceph:vm-120-disk-0,size=16G", "ceph"),
            ("local-lvm:vm-120-disk-0", "local-lvm"),
        ]:
            with self.subTest(rootfs=rootfs):
                config = {"rootfs": rootfs}
                self.assertEqual(PVEClient.rootfs_storage_from_config(config), expected)
                self.assertEqual(config, {"rootfs": rootfs})

    def test_rejects_unknown_storage_instead_of_defaulting_to_local(self):
        for rootfs in [None, "", "/mnt/container", ":volume", "local-zfs:"]:
            with self.subTest(rootfs=rootfs):
                config = {} if rootfs is None else {"rootfs": rootfs}
                with self.assertRaises(ValueError):
                    PVEClient.rootfs_storage_from_config(config)

    def test_restore_request_includes_destination_storage(self):
        client = object.__new__(PVEClient)
        client.cfg = Mock(vmid=120)
        client.node = "pve2"
        client.api = Mock()
        endpoint = client.api.nodes.return_value.lxc
        endpoint.create.return_value = "restore-task"
        backup = "templates:backup/vzdump-lxc-120.tar.zst"
        result = client.restore_backup(backup, storage="local-zfs")
        self.assertEqual(result, "restore-task")
        client.api.nodes.assert_called_once_with("pve2")
        endpoint.create.assert_called_once_with(
            vmid=120, ostemplate=backup, restore=1, storage="local-zfs"
        )


if __name__ == "__main__":
    unittest.main()
