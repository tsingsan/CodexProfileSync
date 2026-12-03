"""Offscreen integration tests with synthetic credentials and isolated settings."""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
from app import AddDialog, MainWindow, SettingsDialog, app_icon
from core import SyncError
from i18n import resolve_language, set_language
from settings import Settings


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.profiles = self.base / "profiles"
        self.codex = self.base / "codex"
        self.profiles.mkdir()
        self.codex.mkdir()
        self.env = patch.dict(os.environ, {"CODEX_PROFILE_SYNC_CONFIG": str(self.base / "config")})
        self.env.start()
        self.window = MainWindow(Settings(str(self.profiles), str(self.codex), False, "zh-CN"), app_icon())
        self.addCleanup(set_language, "zh-CN")
        self.window.timer.stop()
        self.window.refresh_timer.stop()

    def tearDown(self):
        self.window.tray.hide()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()
        self.env.stop()
        self.temp.cleanup()

    def wait_for_worker(self):
        deadline = time.monotonic() + 10
        while self.window.busy and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.window.busy, "background operation did not finish")

    def test_add_switch_tray_and_sync_through_ui(self):
        raw = json.dumps({"tokens": {"account_id": "demo-account"},
                          "last_refresh": "2026-11-08T10:00:00Z"})

        def fill_dialog():
            dialog = QApplication.activeModalWidget()
            self.assertIsInstance(dialog, AddDialog)
            dialog.name.setText("工作账号")
            dialog.auth.setPlainText(raw)
            dialog.validate()

        QTimer.singleShot(0, fill_dialog)
        self.window.add_button.click()
        self.wait_for_worker()
        self.assertTrue((self.profiles / "工作账号.json").exists())
        self.assertEqual(self.window.table.rowCount(), 1)
        self.window.table.selectRow(0)
        self.window.switch_button.click()
        self.wait_for_worker()
        self.assertEqual((self.codex / "auth.json").read_text(), raw)
        self.assertEqual(self.window.table.item(0, 3).text(), "当前账号")
        menu = self.window.tray.contextMenu()
        profile_action = next(a for a in menu.actions() if a.text() == "工作账号")
        self.assertTrue(profile_action.isChecked())
        profile_action.trigger()
        self.wait_for_worker()
        newer = json.loads(raw)
        newer["last_refresh"] = "2026-11-08T11:00:00Z"
        (self.codex / "auth.json").write_text(json.dumps(newer))
        self.window.sync_button.click()
        self.wait_for_worker()
        self.assertEqual(json.loads((self.profiles / "工作账号.json").read_text()), newer)

    def test_settings_round_trip_through_dialog(self):
        def fill_dialog():
            dialog = QApplication.activeModalWidget()
            self.assertIsInstance(dialog, SettingsDialog)
            dialog.startup.setChecked(False)
            dialog.validate()

        with patch("app.set_autostart") as autostart:
            QTimer.singleShot(0, fill_dialog)
            self.window.configure()
            self.wait_for_worker()
            autostart.assert_called_once_with(False)
        self.assertEqual(Settings.load(), self.window.settings)
        self.assertEqual(self.window.timer.interval(), 300000)
        self.window.timer.stop()

    def test_sync_reports_local_update_even_if_list_refresh_fails(self):
        from core import SyncError
        from test_core import auth

        local = self.codex / "auth.json"
        local.write_bytes(auth(stamp="2026-11-08T09:00:00Z"))
        refreshed = auth(token="refreshed-test-credential")
        (self.profiles / "Work.json").write_bytes(refreshed)

        with patch.object(self.window.store, "snapshot", side_effect=SyncError("同步目录暂时不可用")):
            self.window.sync_button.click()
            self.wait_for_worker()

        self.assertEqual(local.read_bytes(), refreshed)
        self.assertIn("更新本机 auth.json", self.window.status.text())
        self.assertIn("完全退出 Codex 后重新打开", self.window.status.text())
        self.assertIn("列表刷新失败", self.window.notice.text())

    def test_refresh_quota_shows_both_windows_and_keeps_results_on_list_refresh(self):
        raw = json.dumps({"tokens": {"account_id": "demo", "access_token": "fake-access"}})
        (self.profiles / "Work.json").write_text(raw, encoding="utf-8")
        (self.codex / "auth.json").write_text(raw, encoding="utf-8")
        zone = timezone(timedelta(hours=8))
        short_reset = datetime(2026, 12, 3, 15, 30, tzinfo=zone)
        weekly_reset = datetime(2026, 12, 9, 8, 0, tzinfo=zone)
        with patch("app.codex_executable", return_value="fake-codex"), patch(
            "app.read_quota", return_value={300: (72, short_reset), 10080: (38, weekly_reset)}
        ) as query:
            self.window.quota_button.click()
            self.assertFalse(self.window.quota_button.isEnabled())
            self.wait_for_worker()
            self.window.refresh_button.click()
            self.wait_for_worker()
        query.assert_called_once()
        self.assertEqual(self.window.table.item(0, 4).text(), "72%\n重置于 2026-12-03 15:30")
        self.assertEqual(self.window.table.item(0, 5).text(), "38%\n重置于 2026-12-09 08:00")
        self.assertIn("+08:00", self.window.table.item(0, 4).toolTip())
        self.assertEqual((self.codex / "auth.json").read_text(encoding="utf-8"), raw)
        self.assertEqual((self.profiles / "Work.json").read_text(encoding="utf-8"), raw)

    def test_quota_failure_is_shown_on_the_affected_profile_only(self):
        for name in ("Personal", "Work"):
            (self.profiles / f"{name}.json").write_text(
                json.dumps({"tokens": {"account_id": name}}), encoding="utf-8")
        with patch("app.codex_executable", return_value="fake-codex"), patch(
            "app.read_quota", side_effect=[SyncError("测试凭据已过期"), {300: (0, None)}]
        ):
            self.window.quota_button.click()
            self.wait_for_worker()
        self.assertEqual(self.window.table.item(0, 4).text(), "查询失败")
        self.assertEqual(self.window.table.item(0, 4).toolTip(), "测试凭据已过期")
        self.assertEqual(self.window.table.item(1, 4).text(), "0%")
        self.assertEqual(self.window.table.item(1, 5).text(), "暂无数据")
        self.assertIn("1 个 Profile 查询额度失败", self.window.status.text())

    def test_update_button_works_without_profile_storage_and_waits_for_confirmation(self):
        self.window.store = None
        with patch("app.available_update", return_value="v9.0.0") as check, patch(
            "app.QMessageBox.question", return_value=QMessageBox.StandardButton.No
        ) as confirm, patch("app.install_update") as install:
            self.window.update_button.click()
            self.wait_for_worker()
        check.assert_called_once_with()
        confirm.assert_called_once()
        install.assert_not_called()
        self.assertIn("v9.0.0", self.window.status.text())

    def test_language_setting_applies_without_connecting_and_localizes_worker_output(self):
        def choose_language():
            dialog = QApplication.activeModalWidget()
            dialog.language.setCurrentIndex(dialog.language.findData("en"))
            dialog.validate()

        with patch.object(self.window.store, "locked", side_effect=AssertionError("must stay local")), patch(
                "app.set_autostart") as autostart:
            QTimer.singleShot(0, choose_language)
            self.window.settings_button.click()
            self.wait_for_worker()
            autostart.assert_not_called()

        self.assertEqual(Settings.load().language, "en")
        self.assertEqual(self.window.settings_button.text(), "Settings")
        self.assertEqual(self.window.table.horizontalHeaderItem(1).text(), "Account ID")
        self.assertIn("Open main window", [action.text() for action in self.window.tray.contextMenu().actions()])

        (self.profiles / "invalid.json").write_text("not valid JSON", encoding="utf-8")
        self.window.sync_button.click()
        self.wait_for_worker()
        self.assertIn("Invalid JSON at line 1, column 1.", self.window.notice.text())
        self.assertIn("Sync skipped because local auth.json is missing.", self.window.status.text())

    def test_existing_settings_follow_system_language(self):
        settings = self.window.settings
        path = Path(os.environ["CODEX_PROFILE_SYNC_CONFIG"]) / "settings.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"sync_dir": settings.sync_dir, "codex_root": settings.codex_root,
                                    "autostart": settings.autostart}), encoding="utf-8")
        preference = Settings.load().language
        self.assertEqual(preference, "system")
        self.assertIsNone(Settings.load().sync_smb_id)
        self.assertEqual(resolve_language(preference, "zh-Hans-CN"), "zh-CN")
        self.assertEqual(resolve_language(preference, "en-GB"), "en")
        self.assertEqual(resolve_language(preference, "fr-FR"), "en")

    def test_saving_sync_directory_remembers_verified_smb_share(self):
        share_id = "a" * 64
        self.window.store.sync_smb_id = share_id
        with patch("app.set_autostart"):
            QTimer.singleShot(0, lambda: QApplication.activeModalWidget().validate())
            self.window.settings_button.click()
            self.wait_for_worker()
        self.assertEqual(Settings.load().sync_smb_id, share_id)

    def test_repair_button_restores_projects_without_scanning_offline_share(self):
        from project_state import ACCOUNT_STATE, STATE_FILE
        state = {ACCOUNT_STATE: {"owner": "current", "inactive": {
            "old": {"atoms": {}, "globals": {"local-projects": {
                "p": {"id": "p", "name": "工作项目", "rootPaths": ["G:/work"]}}}}}}}
        (self.codex / STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
        with patch("project_state.ensure_codex_closed"), patch.object(
                self.window.store, "snapshot", side_effect=AssertionError("must stay local")):
            self.window.repair_button.click()
            self.wait_for_worker()
        self.assertIn("已恢复 1", self.window.status.text())
        self.assertEqual(json.loads((self.codex / STATE_FILE).read_bytes())["local-projects"]["p"]["name"], "工作项目")

    def test_repair_error_is_visible(self):
        from core import SyncError
        with patch.object(self.window.store, "repair_projects", side_effect=SyncError("请先退出 Codex")), patch(
                "app.QMessageBox.warning") as warning:
            self.window.repair_button.click()
            self.wait_for_worker()
        self.assertIn("请先退出", self.window.status.text())
        warning.assert_called_once()

    def test_settings_accepts_ssh_directory_and_saves_url(self):
        dialog = SettingsDialog(self.window.settings)
        dialog.sync.setText("ssh://test@server:2222/data/profiles")
        dialog.validate()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.value().sync_dir, "ssh://test@server:2222/data/profiles")
        dialog.value().save()
        self.assertEqual(Settings.load().sync_dir, dialog.value().sync_dir)

    def test_settings_rejects_ssh_codex_root_and_password_url(self):
        dialog = SettingsDialog(self.window.settings)
        dialog.root.setText("ssh://server/codex")
        dialog.validate()
        self.assertIn("此设备", dialog.error.text())
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        dialog.root.setText(str(self.codex))
        dialog.sync.setText("ssh://user:secret@server/profiles")
        dialog.validate()
        self.assertIn("不能包含密码", dialog.error.text())
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)


if __name__ == "__main__":
    unittest.main()
