import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import Auth, DirectoryLock, Store, SyncError, atomic_write, profile_name


def auth(account="a", stamp="2026-11-08T10:00:00Z", token="test-only"):
    return json.dumps({"tokens": {"account_id": account, "access_token": token},
                       "last_refresh": stamp}).encode()


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.remote = self.base / "profiles"
        self.root = self.base / "codex"
        self.remote.mkdir()
        self.root.mkdir()
        self.store = Store(str(self.remote), str(self.root))
        self.local = self.root / "auth.json"
        self.profile = self.remote / "Work.json"
        self.old = auth(stamp="2026-11-08T09:00:00Z")
        self.new = auth(stamp="2026-11-08T10:00:00Z", token="new-test-token")

    def tearDown(self):
        self.temp.cleanup()

    def test_local_newer_uploads_exact_bytes(self):
        self.local.write_bytes(self.new)
        self.profile.write_bytes(self.old)
        message = self.store.sync()
        self.assertEqual(self.profile.read_bytes(), self.new)
        self.assertIn("更新同步目录中的 1 个文件", message)

    def test_remote_newer_downloads_exact_bytes(self):
        self.local.write_bytes(self.old)
        self.profile.write_bytes(self.new)
        message = self.store.sync()
        self.assertEqual(self.local.read_bytes(), self.new)
        self.assertIn("更新本机 auth.json", message)
        self.assertIn("完全退出 Codex 后重新打开", message)
        message = self.store.sync()
        self.assertIn("本机凭据已与同步目录一致", message)
        self.assertIn("完全退出 Codex 后重新打开", message)

    def test_unmatched_does_nothing(self):
        self.local.write_bytes(self.new)
        self.profile.write_bytes(auth("b"))
        before = self.profile.read_bytes()
        self.store.sync()
        self.assertEqual(before, self.profile.read_bytes())
        self.assertEqual(self.local.read_bytes(), self.new)

    def test_missing_local_does_not_select_account(self):
        self.profile.write_bytes(self.new)
        self.store.sync()
        self.assertFalse(self.local.exists())

    def test_invalid_local_does_nothing(self):
        self.local.write_bytes(b'{"OPENAI_API_KEY":"test"}')
        self.profile.write_bytes(self.new)
        self.store.sync()
        self.assertEqual(self.local.read_bytes(), b'{"OPENAI_API_KEY":"test"}')

    def test_equal_timestamp_conflict(self):
        self.local.write_bytes(self.new)
        other = auth(token="different")
        self.profile.write_bytes(other)
        with self.assertRaises(SyncError):
            self.store.sync()
        self.assertEqual(self.local.read_bytes(), self.new)
        self.assertEqual(self.profile.read_bytes(), other)

    def test_missing_refresh_skips(self):
        self.local.write_bytes(auth(stamp=None))
        self.profile.write_bytes(self.new)
        with self.assertRaises(SyncError):
            self.store.sync()
        self.assertIsNone(json.loads(self.local.read_bytes())["last_refresh"])

    def test_duplicates_get_newest_and_other_accounts_untouched(self):
        self.local.write_bytes(self.old)
        self.profile.write_bytes(self.new)
        alias = self.remote / "Alias.json"
        alias.write_bytes(self.old)
        other = self.remote / "Other.json"
        other.write_bytes(auth("b"))
        self.store.sync()
        self.assertEqual(alias.read_bytes(), self.new)
        self.assertEqual(self.local.read_bytes(), self.new)
        self.assertEqual(json.loads(other.read_bytes())["tokens"]["account_id"], "b")

    def test_switch_preserves_outgoing_refresh(self):
        self.local.write_bytes(self.new)
        self.profile.write_bytes(self.old)
        next_profile = self.remote / "Personal.json"
        next_profile.write_bytes(auth("b"))
        self.store.switch(next_profile.name)
        self.assertEqual(self.local.read_bytes(), next_profile.read_bytes())
        self.assertEqual(self.profile.read_bytes(), self.new)

    def test_switch_detects_login_changed_after_sync(self):
        self.local.write_bytes(self.old)
        self.profile.write_bytes(auth("b"))
        original_read = __import__("core").read_auth

        def read_with_concurrent_login(path):
            result = original_read(path)
            if path == self.profile:
                self.local.write_bytes(self.new)
            return result

        with patch("core.read_auth", side_effect=read_with_concurrent_login):
            with self.assertRaises(SyncError):
                self.store.switch(self.profile.name)
        self.assertEqual(self.local.read_bytes(), self.new)

    def test_atomic_write_detects_external_change(self):
        self.local.write_bytes(self.new)
        with self.assertRaises(SyncError):
            atomic_write(self.local, self.old, self.old)
        self.assertEqual(self.local.read_bytes(), self.new)

    def test_replace_failure_leaves_old_auth_intact(self):
        self.local.write_bytes(self.old)
        with patch("core.os.replace", side_effect=OSError("simulated disconnect")):
            with self.assertRaises(OSError):
                atomic_write(self.local, self.new, self.old)
        self.assertEqual(self.local.read_bytes(), self.old)
        self.assertEqual(list(self.root.glob(".codex-sync-*.tmp")), [])

    def test_add_case_insensitive_collision(self):
        self.store.add("Work", self.new)
        with self.assertRaises(SyncError):
            self.store.add("work", self.old)
        self.assertEqual(self.profile.read_bytes(), self.new)

    def test_invalid_files_listed_without_credentials(self):
        self.profile.write_bytes(b"not-json-secret")
        result = self.store.snapshot()
        self.assertEqual(result["invalid"], ["Work"])
        self.assertNotIn("secret", str(result))

    def test_normalized_profile_names_and_invalid_names(self):
        self.assertEqual(profile_name("  工作账号  "), "工作账号")
        for name in ("../work", "CON", "a\\b", "a:", ".hidden", "trailing.", ""):
            with self.subTest(name=name), self.assertRaises(SyncError):
                profile_name(name)

    def test_timestamp_timezone_comparison(self):
        self.local.write_bytes(auth(stamp="2026-11-08T18:30:00+08:00"))
        self.profile.write_bytes(self.new)
        self.store.sync()
        self.assertEqual(self.profile.read_bytes(), self.local.read_bytes())

    def test_invalid_timestamp_rejected(self):
        for stamp in ("bad", "2026-11-08T10:00:00", 123):
            with self.subTest(stamp=stamp), self.assertRaises(SyncError):
                Auth.parse(auth(stamp=stamp))

    def test_json_duplicate_keys_rejected(self):
        with self.assertRaises(SyncError):
            Auth.parse(b'{"tokens":{"account_id":"a","account_id":"b"}}')

    def test_lock_released_on_failure(self):
        with self.assertRaises(RuntimeError):
            with DirectoryLock(self.remote):
                raise RuntimeError()
        self.assertFalse((self.remote / ".codex-profile-sync.lock").exists())

    def test_same_directory_rejected(self):
        with self.assertRaises(SyncError):
            Store(str(self.root), str(self.root))

    def test_disconnected_share_does_not_change_local(self):
        self.local.write_bytes(self.new)
        self.remote.rmdir()
        with self.assertRaises(SyncError):
            self.store.sync()
        self.assertEqual(self.local.read_bytes(), self.new)

    def test_missing_codex_root_is_identified(self):
        self.root.rmdir()
        with self.assertRaisesRegex(SyncError, "本机 Codex 根目录不存在") as caught:
            self.store.check_directories()
        self.assertIn(str(self.root), str(caught.exception))
        self.assertNotIn("SSH 已连接", str(caught.exception))

    def test_missing_local_sync_directory_is_identified(self):
        self.remote.rmdir()
        with self.assertRaisesRegex(SyncError, "Profile 同步目录不存在") as caught:
            self.store.check_directories()
        self.assertIn(str(self.remote), str(caught.exception))

    def test_path_escape_switch_rejected(self):
        with self.assertRaises(SyncError):
            self.store.switch("../elsewhere.json")


if __name__ == "__main__":
    unittest.main()
