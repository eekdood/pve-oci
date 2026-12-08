import copy

from test_preservation import APIFixture, PreservationTestCase
from pve_oci_upgrade import UpgradePreservation


class StorageBackendTests(PreservationTestCase):
    def test_lvmthin_preserves_data_and_replacement_root(self):
        fixture = APIFixture(backend="lvmthin")
        fixture.run()
        self.assertEqual(set(fixture.configs), {120})
        self.assertEqual(fixture.volumes["local-lvm:vm-120-disk-0"], "new root")
        for index in range(2):
            self.assertEqual(fixture.volumes[f"local-lvm:vm-120-disk-{index + 1}"], f"data:mp{index}")
            self.assertEqual(fixture.configs[120][f"mp{index}"], fixture.original[f"mp{index}"])

    def test_mixed_zfs_and_lvmthin_mounts(self):
        fixture = APIFixture()
        fixture.extra_storages = [{"storage": "local-lvm", "type": "lvmthin",
                                   "active": 1, "content": "rootdir"}]
        value = fixture.volumes.pop("local-zfs:subvol-120-disk-2")
        fixture.volumes["local-lvm:vm-120-disk-2"] = value
        fixture.configs[120]["mp1"] = "local-lvm:vm-120-disk-2,mp=/data1,backup=1,size=16G"
        fixture.original = copy.deepcopy(fixture.configs[120])
        fixture.run()
        self.assertEqual(fixture.volumes["local-lvm:vm-120-disk-2"], "data:mp1")
        self.assertEqual(fixture.volumes["local-zfs:subvol-120-disk-1"], "data:mp0")

    def test_lvmthin_partial_failure_does_not_destroy_source(self):
        fixture = APIFixture(backend="lvmthin")
        fixture.fail_move = (120, "mp1")
        with self.assertRaisesRegex(RuntimeError, "move rejected"):
            fixture.run()
        self.assertEqual(fixture.volumes["local-lvm:vm-121-disk-1"], "data:mp0")
        self.assertEqual(fixture.volumes["local-lvm:vm-120-disk-2"], "data:mp1")
        self.assertFalse(any(e[0] == "delete" for e in fixture.events))
        self.assertEqual(self.state()["storage_types"], {"local-lvm": "lvmthin"})

    def test_foreign_base_and_wrong_format_lvmthin_volumes_rejected(self):
        for name in ["vm-999-disk-1", "base-120-disk-1", "subvol-120-disk-1", "vm-120-disk-1.raw"]:
            fixture = APIFixture(backend="lvmthin")
            fixture.configs[120]["mp0"] = f"local-lvm:{name},mp=/data0"
            self.assert_rejected_before_mutation(fixture)

    def test_volume_name_validation_is_backend_specific(self):
        self.assertTrue(UpgradePreservation.owned_volume("lvmthin", "vm-120-disk-1", 120))
        self.assertTrue(UpgradePreservation.owned_volume("zfspool", "subvol-120-disk-1", 120))
        self.assertFalse(UpgradePreservation.owned_volume("rbd", "vm-120-disk-1", 120))
        self.assertFalse(UpgradePreservation.owned_volume("lvmthin", "vm-121-disk-1", 120))
