import unittest
from unittest.mock import Mock, patch
from pathlib import Path

from pve_oci_upgrade import PVEClient, parse_args
from test_preservation import APIFixture, PreservationTestCase


class BackupStorageTests(PreservationTestCase):
    def add_backup_store(self, fixture, name="pbs1", active=1):
        fixture.extra_storages.append({"storage": name, "type": "pbs", "active": active, "content": "backup"})

    def test_explicit_pbs_backup_is_independent_of_template_storage(self):
        fixture = APIFixture()
        self.add_backup_store(fixture)
        fixture.backup_content = "vztmpl"
        fixture.cfg.backup_storage = "pbs1"
        fixture.run()
        self.assertEqual(fixture.node.vzdump.create.call_args.kwargs["storage"], "pbs1")
        fixture.storage_endpoint("pbs1").content.get.assert_called()
        fixture.client.delete_backup.assert_called_once_with("pbs1:backup/ct/120/2026-12-08T00:00:00Z")
        self.assertEqual(fixture.volumes["local-zfs:subvol-120-disk-1"], "data:mp0")

    def test_default_prefers_compatible_template_store(self):
        fixture = APIFixture()
        self.add_backup_store(fixture)
        fixture.run()
        self.assertEqual(fixture.cfg.backup_storage, "templates")

    def test_single_backup_store_is_selected_automatically(self):
        fixture = APIFixture()
        fixture.backup_content = "vztmpl"
        self.add_backup_store(fixture)
        fixture.run()
        self.assertEqual(fixture.cfg.backup_storage, "pbs1")

    def test_ambiguous_noninteractive_selection_aborts_before_mutation(self):
        fixture = APIFixture()
        fixture.backup_content = "vztmpl"
        self.add_backup_store(fixture)
        self.add_backup_store(fixture, "pbs2")
        with patch("sys.stdin.isatty", return_value=False):
            self.assert_rejected_before_mutation(fixture)

    def test_interactive_selection(self):
        fixture = APIFixture()
        fixture.backup_content = "vztmpl"
        self.add_backup_store(fixture)
        self.add_backup_store(fixture, "pbs2")
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=["bad", "9", "2"]):
            fixture.run()
        self.assertEqual(fixture.cfg.backup_storage, "pbs2")

    def test_invalid_explicit_storage_aborts_without_fallback(self):
        for name in ["missing", "local-zfs", "pbs1"]:
            fixture = APIFixture()
            self.add_backup_store(fixture, active=0)
            fixture.cfg.backup_storage = name
            self.assert_rejected_before_mutation(fixture)

    def test_journal_remembers_pbs_destination_on_failure(self):
        fixture = APIFixture()
        self.add_backup_store(fixture)
        fixture.cfg.backup_storage = "pbs1"
        fixture.fail_move = (120, "mp0")
        with self.assertRaises(RuntimeError):
            fixture.run()
        state = self.state()
        self.assertEqual(state["backup_storage"], "pbs1")
        self.assertTrue(state["backup_volid"].startswith("pbs1:backup/ct/120/"))

    def test_cleanup_failure_keeps_journal_and_reports_failure(self):
        fixture = APIFixture()
        fixture.client.delete_backup.side_effect = RuntimeError("PBS cleanup failed")
        with self.assertRaisesRegex(RuntimeError, "PBS cleanup failed"):
            fixture.run()
        self.assertTrue(Path("pve-ct-120-upgrade-state.json").exists())
        self.assertEqual(self.state()["phase"], "Cleaning up backup")

    def test_cli_accepts_three_storage_roles(self):
        with patch("sys.argv", ["pve-oci", "deploy", "--vmid", "120", "--image", "busybox:1",
                                "--storage", "templates", "--rootfs-storage", "local-lvm",
                                "--backup-storage", "pbs1"]):
            args = parse_args()
        self.assertEqual((args.storage, args.rootfs_storage, args.backup_storage),
                         ("templates", "local-lvm", "pbs1"))


class BackupCleanupTests(unittest.TestCase):
    def client(self):
        client = object.__new__(PVEClient)
        client.cfg, client.node, client.api = Mock(vmid=120), "pve2", Mock()
        client.wait_for_task = Mock()
        client.api.nodes.return_value.storage.return_value.content.get.return_value = []
        return client

    def test_async_pbs_cleanup_is_awaited_and_verified(self):
        client = self.client()
        endpoint = client.api.nodes.return_value.storage.return_value.content
        endpoint.return_value.delete.return_value = "UPID:test"
        volid = "pbs1:backup/ct/120/2026-12-08T00:00:00Z"
        client.delete_backup(volid)
        client.api.nodes.return_value.storage.assert_called_with("pbs1")
        endpoint.assert_called_once_with(volid)
        client.wait_for_task.assert_called_once_with("UPID:test", label="Backup cleanup")
        endpoint.get.assert_called_once_with(content="backup", vmid=120)

    def test_cleanup_failure_is_not_silenced(self):
        client = self.client()
        client.wait_for_task.side_effect = RuntimeError("delete denied")
        with self.assertRaisesRegex(RuntimeError, "delete denied"):
            client.delete_backup("pbs1:backup/ct/120/time")

    def test_still_listed_backup_fails_verification(self):
        client = self.client()
        endpoint = client.api.nodes.return_value.storage.return_value.content
        endpoint.return_value.delete.return_value = None
        volid = "pbs1:backup/ct/120/time"
        endpoint.get.return_value = [{"volid": volid}]
        with self.assertRaisesRegex(RuntimeError, "still listed"):
            client.delete_backup(volid)
