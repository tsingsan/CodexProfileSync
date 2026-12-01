"""Regression tests for the observed account-scoped desktop state transition."""
import base64
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import Auth, Store, SyncError
from project_state import (ACCOUNT_STATE, STATE_FILE, ensure_codex_closed,
                           preserve_for_switch, renderer_owner, restore_projects)


def credentials(account, user):
    claims = {"https://api.openai.com/auth": {
        "chatgpt_user_id": user, "chatgpt_account_id": account}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return Auth.parse(json.dumps({"tokens": {"account_id": account,
        "id_token": f"header.{payload}.signature"},
        "last_refresh": "2026-11-10T00:00:00Z"}).encode())


class ProjectStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / STATE_FILE
        self.a = credentials("account-a", "user-a")
        self.b = credentials("account-b", "user-b")
        self.owner_a = renderer_owner(self.a)
        self.owner_b = renderer_owner(self.b)
        self.project = {"id": "project-a", "name": "工作项目", "rootPaths": ["G:/work"]}
        self.globals = {"local-projects": {"project-a": self.project},
            "project-order": ["project-a"],
            "electron-saved-workspace-roots": ["G:/work"],
            "thread-project-assignments": {
                "local-chat": {"projectKind": "local", "projectId": "project-a"},
                "cloud-chat": {"projectKind": "chatgpt", "projectId": "cloud-project"}},
            "app-server-project-id-by-legacy-project-id-by-host": {
                "local:C:/codex": {"project-a": "db-id"},
                "remote:ssh": {"remote-project": "private-id"}},
            "app-server-projects-migration-by-host": {
                "local:C:/codex": {"version": 1, "projectsMigrated": True}},
            "selected-remote-host-id": "remote:ssh",
            "queued-follow-ups": {"private-chat": "private prompt"},
            "pinned-thread-ids": ["private-chat"]}
        self.state = {**copy.deepcopy(self.globals),
            "electron-persisted-atom-state": {"local-document-identity": "identity-a"},
            ACCOUNT_STATE: {"owner": self.owner_a, "inactive": {}}}
        self.closed = patch("project_state.ensure_codex_closed")
        self.closed.start()
        self.addCleanup(self.closed.stop)

    def write(self, state=None):
        raw = json.dumps(self.state if state is None else state, ensure_ascii=False).encode()
        self.path.write_bytes(raw)
        return raw

    def read(self):
        return json.loads(self.path.read_bytes())

    def test_switch_seeds_new_account_before_desktop_clears_active_globals(self):
        self.write()
        preserve_for_switch(self.root, self.b)
        state = self.read()
        target = state[ACCOUNT_STATE]["inactive"][self.owner_b]
        # The desktop replaces its global project keys with this target snapshot.
        active_after_restart = target["globals"]
        self.assertEqual(active_after_restart["local-projects"], {"project-a": self.project})
        self.assertEqual(active_after_restart["project-order"], ["project-a"])
        self.assertEqual(active_after_restart["thread-project-assignments"], {
            "local-chat": {"projectKind": "local", "projectId": "project-a"}})
        self.assertEqual(active_after_restart[
            "app-server-project-id-by-legacy-project-id-by-host"], {"local:C:/codex": {"project-a": "db-id"}})
        self.assertEqual(target["atoms"], {})
        for key in ("selected-remote-host-id", "queued-follow-ups", "pinned-thread-ids"):
            self.assertNotIn(key, active_after_restart)
        self.assertEqual(state["electron-persisted-atom-state"],
                         self.state["electron-persisted-atom-state"])
        self.assertEqual(state[ACCOUNT_STATE]["owner"], self.owner_a)

    def test_restore_recovers_inactive_projects_without_changing_identity_or_auth(self):
        self.state = {"electron-persisted-atom-state": {"identity": "b"},
            "selected-remote-host-id": "target-host",
            ACCOUNT_STATE: {"owner": self.owner_b, "inactive": {
                self.owner_a: {"atoms": {"identity": "a"}, "globals": self.globals}}}}
        self.write()
        (self.root / "auth.json").write_bytes(self.b.raw)
        message = restore_projects(self.root)
        result = self.read()
        self.assertIn("已恢复 1", message)
        self.assertEqual(result["local-projects"], {"project-a": self.project})
        self.assertEqual(result["selected-remote-host-id"], "target-host")
        self.assertEqual(result["electron-persisted-atom-state"], {"identity": "b"})
        self.assertEqual((self.root / "auth.json").read_bytes(), self.b.raw)
        self.assertEqual(result[ACCOUNT_STATE], self.state[ACCOUNT_STATE])

    def test_destination_entries_and_atoms_win_and_new_projects_are_added(self):
        self.state[ACCOUNT_STATE]["inactive"][self.owner_b] = {
            "atoms": {"identity": "b"}, "globals": {
                "local-projects": {"project-a": {**self.project, "name": "改过名字"},
                                   "project-b": {"name": "target only"}},
                "project-order": ["project-b", "project-a"],
                "selected-remote-host-id": "target-host"}}
        self.write()
        preserve_for_switch(self.root, self.b)
        target = self.read()[ACCOUNT_STATE]["inactive"][self.owner_b]
        self.assertEqual(target["globals"]["local-projects"]["project-a"]["name"], "改过名字")
        self.assertEqual(target["globals"]["project-order"], ["project-b", "project-a"])
        self.assertEqual(target["atoms"], {"identity": "b"})
        self.assertEqual(target["globals"]["selected-remote-host-id"], "target-host")

    def test_backup_is_exact_and_repeated_recovery_is_idempotent(self):
        self.state = {ACCOUNT_STATE: {"owner": self.owner_b, "inactive": {
            self.owner_a: {"atoms": {}, "globals": self.globals}}}}
        before = self.write()
        restore_projects(self.root)
        backups = list((self.root / ".codex-profile-sync-backups").glob("*.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), before)
        restored = self.path.read_bytes()
        restore_projects(self.root)
        self.assertEqual(self.path.read_bytes(), restored)
        self.assertEqual(len(list(backups[0].parent.glob("*.json"))), 1)

    def test_running_desktop_prevents_switch_before_any_auth_sync(self):
        self.write()
        profiles = self.root / "profiles"
        profiles.mkdir()
        (profiles / "A.json").write_bytes(self.a.raw)
        (profiles / "B.json").write_bytes(self.b.raw)
        local = self.root / "auth.json"
        local.write_bytes(self.a.raw)
        with patch("project_state.ensure_codex_closed", side_effect=SyncError("先退出")):
            with self.assertRaisesRegex(SyncError, "先退出"):
                Store(str(profiles), str(self.root)).switch("B.json")
        self.assertEqual(local.read_bytes(), self.a.raw)
        self.assertEqual((profiles / "A.json").read_bytes(), self.a.raw)

    def test_store_switch_prepares_target_and_writes_exact_auth(self):
        self.write()
        profiles = self.root / "profiles"
        profiles.mkdir()
        (profiles / "A.json").write_bytes(self.a.raw)
        (profiles / "B.json").write_bytes(self.b.raw)
        (self.root / "auth.json").write_bytes(self.a.raw)
        Store(str(profiles), str(self.root)).switch("B.json")
        self.assertEqual((self.root / "auth.json").read_bytes(), self.b.raw)
        target = self.read()[ACCOUNT_STATE]["inactive"][self.owner_b]
        self.assertIn("project-a", target["globals"]["local-projects"])

    def test_invalid_identity_and_corrupt_state_leave_files_intact(self):
        before = self.write()
        invalid = Auth.parse(b'{"tokens":{"account_id":"b","access_token":"bad"}}')
        with self.assertRaisesRegex(SyncError, "身份"):
            preserve_for_switch(self.root, invalid)
        self.assertEqual(self.path.read_bytes(), before)
        for bad in (b'not-json', b'[]', b'{"electron-account-renderer-state-v1":{}}'):
            self.path.write_bytes(bad)
            with self.assertRaises(SyncError):
                preserve_for_switch(self.root, self.b)
            self.assertEqual(self.path.read_bytes(), bad)

    def test_external_edit_after_backup_is_not_overwritten(self):
        self.write()
        from core import atomic_write

        def write_and_edit(path, content, expected):
            atomic_write(path, content, expected)
            if path.parent.name == ".codex-profile-sync-backups":
                self.path.write_bytes(b'{"changed":true}')

        with patch("project_state.atomic_write", side_effect=write_and_edit):
            with self.assertRaises(SyncError):
                preserve_for_switch(self.root, self.b)
        self.assertEqual(self.path.read_bytes(), b'{"changed":true}')

    def test_legacy_and_missing_state_do_not_require_jwt_or_write_files(self):
        invalid = Auth.parse(b'{"tokens":{"account_id":"b"}}')
        self.assertIsNone(preserve_for_switch(self.root, invalid))
        self.write(self.globals)
        before = self.path.read_bytes()
        self.assertIsNone(preserve_for_switch(self.root, invalid))
        self.assertEqual(self.path.read_bytes(), before)

    def test_backup_failure_blocks_state_and_auth_changes(self):
        before = self.write()
        with patch("project_state.atomic_write", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                preserve_for_switch(self.root, self.b)
        self.assertEqual(self.path.read_bytes(), before)


class ProcessGuardTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows process output")
    def test_tasklist_blocks_desktop_and_fails_closed_on_timeout(self):
        for name in ("ChatGPT.exe", "codex.exe"):
            output = subprocess.CompletedProcess([], 0, f'"{name}","123"\r\n'.encode())
            with patch("project_state.subprocess.run", return_value=output):
                with self.assertRaisesRegex(SyncError, "退出"):
                    ensure_codex_closed()
        with patch("project_state.subprocess.run", side_effect=subprocess.TimeoutExpired("tasklist", 15)):
            with self.assertRaisesRegex(SyncError, "无法检查"):
                ensure_codex_closed()


if __name__ == "__main__":
    unittest.main()
