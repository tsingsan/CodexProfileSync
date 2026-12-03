import hashlib
import io
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from core import SyncError
from updater import RELEASES, available_update, extract_mac_package, install_update


class Reply(io.BytesIO):
    def __init__(self, content=b"", url=""):
        super().__init__(content)
        self.url = url

    def geturl(self):
        return self.url


class UpdateTests(unittest.TestCase):
    def test_published_release_version_is_compared_numerically(self):
        for tag, expected in (("v0.2.10", "v0.2.10"), ("v0.2.2", None)):
            with self.subTest(tag=tag), patch("updater.VERSION", "0.2.3"), patch(
                "updater.request", return_value=Reply(url=f"{RELEASES}/tag/{tag}")
            ) as request:
                self.assertEqual(available_update(), expected)
                request.assert_called_once_with(f"{RELEASES}/latest")

    def test_corrupt_download_leaves_installed_executable_intact(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / "renamed.exe"
            target.write_bytes(b"installed version")
            filename = "codex-profile-sync-windows-x64.exe"
            checksum = f"{hashlib.sha256(b'expected').hexdigest()}  {filename}\n".encode()
            with patch("updater.sys.frozen", True, create=True), patch("updater.sys.platform", "win32"), patch(
                "updater.sys.executable", str(target)
            ), patch("updater.request", side_effect=[Reply(checksum), Reply(b"corrupt")]), patch(
                "updater.launch_windows_update"
            ) as launcher:
                with self.assertRaises(SyncError):
                    install_update("v9.0.0", "cli")
            launcher.assert_not_called()
            self.assertEqual(target.read_bytes(), b"installed version")
            self.assertEqual(list(root.iterdir()), [target])

    def test_mac_bundle_blocks_symlinks_pointing_outside_the_bundle(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive = root / "update.zip"
            with zipfile.ZipFile(archive, "w") as package:
                entry = zipfile.ZipInfo("CodexProfileSync.app/Contents/library")
                entry.create_system = 3
                entry.external_attr = stat.S_IFLNK << 16
                package.writestr(entry, "../../../elsewhere")
            with patch("updater.subprocess.run") as ditto, self.assertRaises(SyncError):
                extract_mac_package(archive, root / "output")
            ditto.assert_not_called()
