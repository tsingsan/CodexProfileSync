"""Finder remount resolution with synthetic mount tables and credentials."""
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import Store, SyncError
from macos_mounts import parse_mounts, select_directory
from test_core import auth


class MountTests(unittest.TestCase):
    original = PurePosixPath("/Volumes/home/scripts/codex/.codex")
    initial = "//user@nas.example/home on /Volumes/home (smbfs, nodev, nosuid)"

    def setUp(self):
        self.identity = parse_mounts(self.initial)[PurePosixPath("/Volumes/home")]

    def test_remount_follows_original_server_share_and_user(self):
        mounts = parse_mounts(
            "//user@other.example/home on /Volumes/home (smbfs, nodev)\n"
            "//user@NAS.EXAMPLE/home on /Volumes/home-1 (smbfs, nodev)\n"
            "//another@nas.example/home on /Volumes/home-2 (smbfs, nodev)")
        self.assertEqual(select_directory(self.original, self.identity, mounts),
                         (PurePosixPath("/Volumes/home-1/scripts/codex/.codex"), self.identity))

    def test_remount_refuses_missing_unknown_or_ambiguous_share(self):
        mounts = parse_mounts("//user@nas.example/home on /Volumes/home-1 (smbfs, nodev)")
        with self.assertRaises(ValueError):
            select_directory(self.original, None, mounts)
        with self.assertRaises(ValueError):
            select_directory(self.original, self.identity, {})
        other = parse_mounts("//user@nas.example/other on /Volumes/home (smbfs, nodev)")
        with self.assertRaises(ValueError):
            select_directory(self.original, self.identity, other)
        mounts.update(parse_mounts("//user@nas.example/home on /Volumes/home-2 (smbfs, nodev)"))
        with self.assertRaisesRegex(ValueError, "多次"):
            select_directory(self.original, self.identity, mounts)

    def test_mount_paths_with_spaces_and_external_disks(self):
        mounts = parse_mounts(
            "//user@nas.example/My%20Share on /Volumes/My Share (smbfs, nodev)\n"
            "/dev/disk5s1 on /Volumes/External Disk (exfat, local, nodev)")
        shelf = PurePosixPath("/Volumes/My Share/Profiles")
        disk = PurePosixPath("/Volumes/External Disk/Profiles")
        self.assertIsNotNone(select_directory(shelf, None, mounts)[1])
        self.assertEqual(select_directory(disk, None, mounts), (disk, None))

    def test_disconnection_then_remount_syncs_without_changing_configured_path(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            original, remount, root = (base / name for name in ("home", "home-1", "codex"))
            for directory in (original, remount, root):
                directory.mkdir()
            local = root / "auth.json"
            older = auth(stamp="2026-11-08T09:00:00Z")
            newer = auth(token="newer-test-credential")
            local.write_bytes(older)
            (remount / "Work.json").write_bytes(newer)
            store = Store(str(original), str(root), self.identity)
            store._macos_volume = True
            with patch("macos_mounts.resolve_directory", side_effect=[
                    ValueError("volume disconnected"), (remount, self.identity)]) as resolve:
                with self.assertRaisesRegex(SyncError, "volume disconnected"):
                    store.sync()
                self.assertEqual(local.read_bytes(), older)
                store.sync()
            self.assertEqual(local.read_bytes(), newer)
            self.assertEqual(store.directory, original)
            self.assertEqual(resolve.call_count, 2)
            self.assertEqual(list(original.iterdir()), [])
