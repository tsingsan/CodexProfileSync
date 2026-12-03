from __future__ import annotations

import os
import queue
import sys
import threading
from contextvars import copy_context
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QLocale, QLockFile, QObject, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QPushButton, QSystemTrayIcon, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from core import Auth, Store, SyncError, operation_error
from i18n import resolve_language, set_language, tr
from quota import FIVE_HOURS, ONE_WEEK, codex_executable, format_window, read_quota
from settings import Settings, config_directory, set_autostart
from ssh_storage import SSHTarget, check_ssh_dependency, is_ssh_path
from updater import available_update, install_update, update_log
from version import VERSION


class Worker(QObject):
    finished = Signal(str, object, str)

    def __init__(self):
        super().__init__()
        self.jobs = queue.Queue()
        threading.Thread(target=self.run, daemon=True).start()

    def submit(self, kind, function):
        self.jobs.put((copy_context(), kind, function))

    def run(self):
        while True:
            context, kind, function = self.jobs.get()
            try:
                context.run(self.run_job, kind, function)
            finally:
                self.jobs.task_done()

    def run_job(self, kind, function):
        try:
            result = function()
            self.finished.emit(kind, result, "")
        except (SyncError, OSError) as error:
            self.finished.emit(kind, None, operation_error(error))
        except Exception:
            self.finished.emit(kind, None, tr("操作失败，请检查配置后重试"))


def ui_language(preference):
    system = QLocale.system()
    return resolve_language(preference, next(iter(system.uiLanguages()), system.name()))


def fetch_profile_quotas(store):
    scanned = store.scan()
    profiles, _ = scanned
    snapshot = store.snapshot(scanned=scanned)
    if not profiles:
        return {}, snapshot
    executable = codex_executable()
    results = {}
    for path, auth in profiles:
        stamp = auth.refreshed.isoformat() if auth.refreshed else None
        key = (path.name, auth.account_id, stamp)
        try:
            results[key] = read_quota(executable, auth), ""
        except SyncError as error:
            results[key] = {}, str(error)
    return results, snapshot


def app_icon():
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#2d6cdf"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(4, 4, 56, 56, 15, 15)
    painter.setPen(QColor("white"))
    painter.setFont(QFont("Arial", 30, QFont.Weight.Bold))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "C")
    painter.end()
    return QIcon(pixmap)


class SettingsDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.original = settings
        self.sync_reselected = False
        self.setWindowTitle(tr("目录与启动设置"))
        self.resize(640, 300)
        layout = QVBoxLayout(self)
        intro = QLabel(tr("选择保存所有 Profile 的同步目录，以及此设备的 Codex 根目录。"))
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self.sync = QLineEdit(settings.sync_dir)
        self.sync.setPlaceholderText(tr("本地 / UNC 路径，或 ssh://user@host:22/目录"))
        self.root = QLineEdit(settings.codex_root)
        for title, field in ((tr("Profile 同步目录"), self.sync), (tr("Codex 根目录"), self.root)):
            row = QHBoxLayout()
            row.addWidget(field)
            button = QPushButton(tr("浏览…"))
            button.clicked.connect(lambda checked=False, target=field: self.browse(target))
            row.addWidget(button)
            form.addRow(title, row)
        self.language = QComboBox()
        for key, label in (("system", tr("跟随系统")), ("en", "English"), ("zh-CN", "简体中文")):
            self.language.addItem(label, key)
        self.language.setCurrentIndex(self.language.findData(settings.language))
        form.addRow(tr("界面语言"), self.language)
        self.startup = QCheckBox(tr("登录系统后自动启动，并驻留托盘"))
        self.startup.setChecked(settings.autostart)
        form.addRow(self.startup)
        layout.addLayout(form)
        hint = QLabel(tr("每 5 分钟自动同步。支持本地、已挂载的 SMB，以及 ssh://user@host:22/绝对目录（也支持 SSH 别名）。SSH 使用 ~/.ssh/config、密钥或 agent；首次连接请先用系统 ssh 核对主机指纹。所有目录需已存在。"))
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        layout.addWidget(hint)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setObjectName("error")
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(tr("保存设置"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr("取消"))
        buttons.accepted.connect(self.validate)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def browse(self, field):
        folder = QFileDialog.getExistingDirectory(self, tr("选择本地或已挂载的目录"), "" if is_ssh_path(field.text()) else field.text())
        if folder:
            field.setText(folder)
            if field is self.sync:
                self.sync_reselected = True

    def validate(self):
        if not self.sync.text().strip() or not self.root.text().strip():
            self.error.setText(tr("请填写两个目录"))
            return
        for field in (self.sync, self.root):
            text = field.text().strip()
            if is_ssh_path(text):
                if field is self.root:
                    self.error.setText(tr("Codex 根目录需为此设备上的绝对路径"))
                    return
                try:
                    SSHTarget.parse(text)
                except SyncError as error:
                    self.error.setText(str(error))
                    return
                continue
            if text.lower().startswith("smb://"):
                self.error.setText(tr("请使用 Windows UNC 路径或已挂载的 macOS 目录路径"))
                return
            if "://" in text or not Path(text).expanduser().is_absolute():
                self.error.setText(tr("请填写绝对路径；同步目录也可使用 ssh:// 远端路径"))
                return
        self.accept()

    def value(self):
        sync_dir = self.sync.text().strip()
        smb_id = self.original.sync_smb_id if sync_dir == self.original.sync_dir and not self.sync_reselected else None
        return Settings(sync_dir, self.root.text().strip(), self.startup.isChecked(),
                        self.language.currentData(), smb_id)


class AddDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle(tr("添加 Codex Profile"))
        self.resize(650, 460)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("Profile 名称")))
        self.name = QLineEdit()
        self.name.setPlaceholderText(tr("例如 工作账号"))
        layout.addWidget(self.name)
        layout.addWidget(QLabel(tr("auth.json 完整文本")))
        self.auth = QPlainTextEdit()
        self.auth.setPlaceholderText(tr('粘贴包含 tokens.account_id 和 last_refresh 的 JSON'))
        self.auth.setFont(QFont("Courier New", 10))
        layout.addWidget(self.auth)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setObjectName("error")
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(tr("保存"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr("取消"))
        buttons.accepted.connect(self.validate)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def validate(self):
        from core import profile_name
        try:
            profile_name(self.name.text())
            Auth.parse(self.auth.toPlainText().encode("utf-8"))
        except SyncError as error:
            self.error.setText(str(error))
            return
        self.accept()


class MainWindow(QMainWindow):
    def __init__(self, settings, icon):
        super().__init__()
        self.settings = settings
        self.language = ui_language(settings.language)
        set_language(self.language)
        self.store = Store(settings.sync_dir, settings.codex_root, settings.sync_smb_id) if settings.sync_dir else None
        self.busy = False
        self.profiles = []
        self.profile_quotas = {}
        self.pending_settings = None
        self.setWindowTitle(f"Codex Profile Sync {VERSION}")
        self.setWindowIcon(icon)
        self.resize(1140, 610)
        self.worker = Worker()
        self.worker.finished.connect(self.completed)
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(28, 24, 28, 20)
        layout.setSpacing(14)
        heading = QLabel("Codex Profile Sync")
        heading.setObjectName("heading")
        layout.addWidget(heading)
        self.description = QLabel()
        self.description.setWordWrap(True)
        self.description.setObjectName("muted")
        layout.addWidget(self.description)
        self.paths = QLabel()
        self.paths.setWordWrap(True)
        self.paths.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.paths)
        toolbar = QHBoxLayout()
        self.add_button = QPushButton()
        self.add_button.setObjectName("primary")
        self.add_button.clicked.connect(self.add_profile)
        self.switch_button = QPushButton()
        self.switch_button.clicked.connect(self.switch_selected)
        self.sync_button = QPushButton()
        self.sync_button.clicked.connect(lambda: self.perform("sync"))
        self.refresh_button = QPushButton()
        self.refresh_button.clicked.connect(lambda: self.perform("scan"))
        self.quota_button = QPushButton()
        self.quota_button.setEnabled(self.store is not None)
        self.quota_button.clicked.connect(lambda: self.perform("quota"))
        self.repair_button = QPushButton()
        self.repair_button.clicked.connect(lambda: self.perform("repair"))
        self.settings_button = QPushButton()
        self.settings_button.clicked.connect(self.configure)
        self.update_button = QPushButton()
        self.update_button.clicked.connect(lambda: self.perform("check_update"))
        for button in (self.add_button, self.switch_button, self.sync_button, self.refresh_button,
                       self.quota_button, self.repair_button):
            toolbar.addWidget(button)
        toolbar.addStretch()
        toolbar.addWidget(self.update_button)
        toolbar.addWidget(self.settings_button)
        layout.addLayout(toolbar)
        self.table = QTableWidget(0, 6)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setAlternatingRowColors(True)
        self.table.cellDoubleClicked.connect(self.profile_double_clicked)
        layout.addWidget(self.table)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        self.notice.setObjectName("error")
        layout.addWidget(self.notice)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.footer = QLabel()
        self.footer.setWordWrap(True)
        self.footer.setObjectName("muted")
        layout.addWidget(self.footer)
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.activated.connect(self.tray_activated)
        self.tray.setToolTip("Codex Profile Sync")
        self.tray_available = QSystemTrayIcon.isSystemTrayAvailable()
        self.retranslate()
        self.status.setText(tr("等待首次同步"))
        if self.tray_available:
            self.tray.show()
        self.timer = QTimer(self)
        self.timer.setInterval(5 * 60 * 1000)
        self.timer.timeout.connect(lambda: self.perform("sync"))
        self.timer.start()
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setInterval(30 * 1000)
        self.refresh_timer.timeout.connect(lambda: self.perform("scan"))
        self.refresh_timer.start()

    def retranslate(self):
        self.description.setText(tr("管理多个账号，在此设备与共享目录之间同步登录凭据。"))
        self.add_button.setText(tr("＋ 添加 Profile"))
        self.switch_button.setText(tr("切换到选中账号"))
        self.switch_button.setToolTip(tr("请先完全退出 Codex；切换时会保留此设备上的本机项目"))
        self.sync_button.setText(tr("立即同步"))
        self.refresh_button.setText(tr("刷新列表"))
        self.quota_button.setText(tr("刷新额度"))
        self.quota_button.setToolTip(tr("查询所有 Profile 的 Codex 额度"))
        self.repair_button.setText(tr("恢复本机项目"))
        self.repair_button.setToolTip(tr("先完全退出 Codex，再从旧账号快照恢复此设备上的项目；操作前自动备份"))
        self.settings_button.setText(tr("设置"))
        self.update_button.setText(tr("检查更新"))
        self.table.setHorizontalHeaderLabels(["Profile", tr("账号 ID"), tr("最后刷新时间"), tr("状态"),
                                              tr("5 小时剩余"), tr("1 周剩余")])
        self.footer.setText(tr("每 5 分钟同步 · 关闭窗口后驻留托盘 · 通过托盘菜单退出")
                            if self.tray_available else tr("当前系统托盘不可用，关闭窗口会退出程序"))
        self.update_paths()
        self.render_profiles()
        self.rebuild_menu()

    def update_paths(self):
        sync_dir = self.settings.sync_dir or tr("尚未设置")
        self.paths.setText(f"{tr('同步目录')}  {sync_dir}\n{tr('Codex 根目录')}  {self.settings.codex_root}")

    def show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.perform("scan")

    def tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            if sys.platform == "darwin":
                return
            self.show_window()

    def rebuild_menu(self):
        old_menu = self.tray.contextMenu()
        menu = QMenu(self)
        open_action = menu.addAction(tr("打开主界面"))
        open_action.triggered.connect(self.show_window)
        menu.addSeparator()
        title = menu.addAction(tr("切换 Profile"))
        title.setEnabled(False)
        group = QActionGroup(menu)
        group.setExclusive(False)
        for profile in self.profiles:
            action = QAction(profile["name"], menu)
            action.setCheckable(True)
            action.setChecked(profile["current"])
            action.setEnabled(not self.busy)
            filename = profile["filename"]
            action.triggered.connect(lambda checked=False, file=filename: self.perform("switch", file))
            group.addAction(action)
            menu.addAction(action)
        if not self.profiles:
            menu.addAction(tr("尚无可用 Profile")).setEnabled(False)
        menu.addSeparator()
        sync = menu.addAction(tr("立即同步"))
        sync.setEnabled(not self.busy and self.store is not None)
        sync.triggered.connect(lambda: self.perform("sync"))
        repair = menu.addAction(tr("恢复本机项目（先退出 Codex）"))
        repair.setEnabled(not self.busy and self.store is not None)
        repair.triggered.connect(lambda: self.perform("repair"))
        settings = menu.addAction(tr("设置"))
        settings.setEnabled(not self.busy)
        settings.triggered.connect(self.configure)
        update = menu.addAction(tr("检查更新"))
        update.setEnabled(not self.busy)
        update.triggered.connect(lambda: self.perform("check_update"))
        menu.addSeparator()
        menu.addAction(tr("退出")).triggered.connect(self.quit_app)
        self.tray.setContextMenu(menu)
        if old_menu:
            old_menu.deleteLater()

    def set_busy(self, busy):
        self.busy = busy
        for button in (self.add_button, self.switch_button, self.sync_button, self.refresh_button, self.repair_button, self.settings_button):
            button.setEnabled(not busy)
        self.quota_button.setEnabled(not busy and self.store is not None)
        self.update_button.setEnabled(not busy)
        self.rebuild_menu()

    def perform(self, kind, payload=None):
        if self.busy:
            return
        if kind in ("check_update", "install_update"):
            self.set_busy(True)
            self.status.setText(tr("正在检查 GitHub 更新…") if kind == "check_update"
                                else tr("正在下载并校验更新…"))
            self.worker.submit(kind, available_update if kind == "check_update"
                               else lambda: install_update(payload, "desktop"))
            return
        if self.store is None:
            return
        self.set_busy(True)
        if kind == "quota":
            self.status.setText(tr("正在查询 Codex 额度…"))
            self.worker.submit(kind, lambda store=self.store: fetch_profile_quotas(store))
            return
        if kind != "scan":
            self.status.setText(tr("正在处理…"))
        store = self.store

        def operation():
            message = ""
            if kind == "repair":
                return store.repair_projects(), None, ""
            if kind == "sync":
                message = store.sync()
            elif kind == "switch":
                message = store.switch(payload)
            elif kind == "add":
                message = store.add(*payload)
            try:
                snapshot = store.snapshot()
            except (SyncError, OSError) as error:
                if not message:
                    raise
                return message, None, tr("凭据操作的结果见下方。列表刷新失败：{reason}",
                                         reason=operation_error(error))
            return message, snapshot, ""

        self.worker.submit(kind, operation)

    def completed(self, kind, result, error):
        self.set_busy(False)
        if kind in ("check_update", "install_update"):
            self.update_completed(kind, result, error)
            return
        if kind == "quota":
            if error:
                message = tr("额度查询失败：{error}", error=error)
            else:
                self.profile_quotas, snapshot = result
                self.apply_snapshot(snapshot)
                failed = sum(bool(reason) for _, reason in self.profile_quotas.values())
                if not self.profile_quotas:
                    message = tr("没有可用的 Profile")
                elif failed:
                    message = tr("{count} 个 Profile 查询额度失败，悬停查看原因", count=failed)
                else:
                    message = tr("额度已刷新")
            self.status.setText(f"{datetime.now():%H:%M:%S}  {message}")
            return
        if error:
            self.status.setText(f"{datetime.now():%H:%M:%S}  {error}")
            if kind == "settings":
                self.pending_settings = None
                self.show_window()
                QMessageBox.warning(self, tr("设置未保存"), error)
            elif kind in ("add", "switch", "repair"):
                # An automatic scan here could overwrite the operation error.
                self.showNormal()
                self.raise_()
                self.activateWindow()
                QMessageBox.warning(self, tr("操作未完成"), error)
            else:
                self.notice.setText(error)
            return
        if kind == "settings":
            candidate = self.pending_settings
            store, language_only = result
            previous = self.settings
            self.settings, self.store, self.pending_settings = candidate, store, None
            if (candidate.sync_dir, candidate.codex_root, candidate.sync_smb_id) != (
                    previous.sync_dir, previous.codex_root, previous.sync_smb_id):
                self.profile_quotas.clear()
                self.render_profiles()
            self.quota_button.setEnabled(store is not None)
            language = ui_language(candidate.language)
            if language != self.language:
                self.language = language
                set_language(language)
                self.retranslate()
                self.notice.clear()
            else:
                self.update_paths()
            self.status.setText(tr("设置已保存"))
            if not language_only:
                self.timer.start()
                self.perform("sync")
            return
        message, snapshot, list_issue = result
        if snapshot is None:
            self.status.setText(f"{datetime.now():%H:%M:%S}  {message}")
            self.notice.setText(list_issue)
            return
        self.apply_snapshot(snapshot)
        if message:
            self.status.setText(f"{datetime.now():%H:%M:%S}  {message}")
        if snapshot["invalid"] and not self.profiles and not message:
            self.status.setText(tr("发现 {count} 个文件未能加载，请查看上方的具体原因",
                                   count=len(snapshot["invalid"])))
        if kind == "switch":
            self.tray.showMessage("Codex Profile Sync", message, QSystemTrayIcon.MessageIcon.Information, 2500)

    def update_completed(self, kind, tag, error):
        title = tr("检查更新")
        if error:
            self.status.setText(error)
            QMessageBox.warning(self, title, error)
        elif kind == "install_update":
            self.status.setText(tr("下载已验证，程序退出后安装。若未完成，请查看 {path}", path=update_log()))
            self.quit_app()
        elif tag is None:
            message = tr("已是最新版本（{version}）", version=VERSION)
            self.status.setText(message)
            QMessageBox.information(self, title, message)
        else:
            message = tr("发现新版本 {tag}（当前 {version}）", tag=tag, version=VERSION)
            self.status.setText(message)
            self.set_busy(True)
            try:
                answer = QMessageBox.question(self, title, message + "\n\n" + tr("下载并安装更新？安装后会重新打开桌面版。"),
                                              defaultButton=QMessageBox.StandardButton.No)
            finally:
                self.set_busy(False)
            if answer == QMessageBox.StandardButton.Yes:
                self.perform("install_update", tag)

    def apply_snapshot(self, snapshot):
        self.profiles = snapshot["profiles"]
        self.render_profiles()
        warnings = []
        if snapshot["local_issue"]:
            warnings.append(snapshot["local_issue"])
        if snapshot["invalid"]:
            warnings.append(tr("以下文件未能加载"))
            warnings.extend(f"{entry['name']}.json — {entry['reason']}"
                            for entry in snapshot["invalid_details"])
        self.notice.setText("\n".join(warnings))
        self.rebuild_menu()

    def render_profiles(self):
        selected = self.table.currentRow()
        selected_name = self.table.item(selected, 0).data(Qt.ItemDataRole.UserRole) if selected >= 0 else None
        self.table.setRowCount(len(self.profiles))
        for row, profile in enumerate(self.profiles):
            stamp = profile["refresh"]
            stamp = (datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
                     if stamp else tr("未提供"))
            values = [profile["name"], profile["account_id"], stamp, tr("当前账号") if profile["current"] else ""]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                item.setData(Qt.ItemDataRole.UserRole, profile["filename"])
                self.table.setItem(row, column, item)
            key = (profile["filename"], profile["account_id"], profile["refresh"])
            quota = self.profile_quotas.get(key)
            windows, reason = quota if quota is not None else ({}, "")
            for column, duration in ((4, FIVE_HOURS), (5, ONE_WEEK)):
                if reason:
                    value = tr("查询失败")
                elif quota is None:
                    value = "—"
                else:
                    value = format_window(windows.get(duration), multiline=True)
                item = QTableWidgetItem(value)
                item.setToolTip(format_window(windows[duration]) if duration in windows else reason or value)
                self.table.setItem(row, column, item)
            if profile["filename"] == selected_name:
                self.table.selectRow(row)
        self.table.resizeRowsToContents()
        if not self.profiles:
            self.status.setText(tr("同步目录中尚无有效 Profile，点击「添加 Profile」导入账号"))
        current = [p["name"] for p in self.profiles if p["current"]]
        self.tray.setToolTip("Codex Profile Sync" + (" · " + " / ".join(current) if current else ""))

    def profile_double_clicked(self, _row, column):
        if column < 4:
            self.switch_selected()

    def add_profile(self):
        dialog = AddDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            payload = (dialog.name.text(), dialog.auth.toPlainText().encode("utf-8"))
            dialog.auth.clear()
            self.perform("add", payload)

    def switch_selected(self):
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(self, tr("选择 Profile"), tr("请先选择一个 Profile"))
            return
        self.perform("switch", self.table.item(row, 0).data(Qt.ItemDataRole.UserRole))

    def configure(self):
        if self.busy:
            return
        dialog = SettingsDialog(self.settings, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            if self.store is None:
                self.quit_app()
            return
        candidate = dialog.value()
        old, current_store = self.settings, self.store
        if current_store is not None and candidate.sync_dir == old.sync_dir and not dialog.sync_reselected:
            candidate.sync_smb_id = current_store.sync_smb_id
        language_only = (current_store is not None and candidate.language != old.language
                         and not dialog.sync_reselected
                         and (candidate.sync_dir, candidate.codex_root, candidate.autostart)
                         == (old.sync_dir, old.codex_root, old.autostart))
        self.set_busy(True)
        self.status.setText(tr("正在处理…") if language_only else tr("正在验证目录并保存设置…"))

        def save():
            if language_only:
                candidate.save()
                return current_store, True
            store = Store(candidate.sync_dir, candidate.codex_root, candidate.sync_smb_id)
            with store.locked():
                pass
            candidate.sync_smb_id = store.sync_smb_id
            # Saving settings first means failure to register startup remains reviewable.
            # Roll settings back if registration fails.
            candidate.save()
            try:
                set_autostart(candidate.autostart)
            except Exception:
                old.save()
                raise
            return store, False

        self.pending_settings = candidate
        self.worker.submit("settings", save)

    def closeEvent(self, event):
        if self.tray_available:
            self.hide()
            event.ignore()
        else:
            self.quit_app()
            event.ignore()

    def quit_app(self):
        if self.busy:
            QMessageBox.information(self, tr("正在处理"), tr("请等待当前操作完成后再退出。网络目录无响应时，请先恢复网络连接。"))
            return
        self.tray.hide()
        QApplication.instance().quit()


STYLE = """
QWidget { font-family: 'Segoe UI', 'PingFang SC', sans-serif; font-size: 13px; }
QMainWindow, QDialog { background: #f5f7fb; }
QLabel { color: #18263b; }
QLabel#heading { font-size: 26px; font-weight: 700; }
QLabel#muted { color: #64748b; }
QLabel#error { color: #b45309; }
QPushButton { padding: 8px 13px; border: 1px solid #cbd5e1; border-radius: 6px; background: white; color: #18263b; }
QPushButton:hover { background: #eaf0fb; }
QPushButton:disabled { color: #94a3b8; background: #f1f5f9; }
QPushButton#primary { color: white; background: #2d6cdf; border-color: #2d6cdf; }
QLineEdit, QPlainTextEdit { padding: 8px; color: #18263b; background: white; border: 1px solid #cbd5e1; border-radius: 5px; }
QTableWidget { background: white; alternate-background-color: #f8fafc; color: #18263b; border: 1px solid #dce3ed; border-radius: 6px; gridline-color: #edf1f7; selection-background-color: #dbeafe; selection-color: #153569; }
QHeaderView::section { background: #edf2fa; color: #334155; padding: 9px; border: none; font-weight: 600; }
QMenu { color: #18263b; background: white; padding: 5px; }
QMenu::item { padding: 7px 22px; }
QMenu::item:selected { background: #dbeafe; }
"""


def main():
    if sys.argv[1:] == ["--check-ssh-dependency"]:
        return check_ssh_dependency()
    app = QApplication(sys.argv)
    app.setApplicationName("CodexProfileSync")
    set_language(ui_language("system"))
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    icon = app_icon()
    app.setWindowIcon(icon)
    directory = config_directory()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = QLockFile(str(directory / "instance.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        QMessageBox.information(None, "Codex Profile Sync", tr("程序已经运行，请从系统托盘打开"))
        return 0
    try:
        settings = Settings.load()
        window = MainWindow(settings, icon)
    except (SyncError, OSError):
        QMessageBox.critical(None, tr("启动失败"),
                             tr("无法读取配置，请检查此目录下的 settings.json\n{directory}", directory=directory))
        return 1
    if not settings.sync_dir:
        window.show()
        QTimer.singleShot(0, window.configure)
    else:
        if "--tray" not in sys.argv or not window.tray_available:
            window.show()
        QTimer.singleShot(0, lambda: window.perform("sync"))
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
