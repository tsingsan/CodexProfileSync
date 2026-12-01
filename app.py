from __future__ import annotations

import os
import queue
import sys
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QPushButton, QSystemTrayIcon, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from core import Auth, Store, SyncError
from settings import Settings, config_directory, set_autostart
from ssh_storage import SSHTarget, is_ssh_path


class Worker(QObject):
    finished = Signal(str, object, str)

    def __init__(self):
        super().__init__()
        self.jobs = queue.Queue()
        threading.Thread(target=self.run, daemon=True).start()

    def submit(self, kind, function):
        self.jobs.put((kind, function))

    def run(self):
        while True:
            kind, function = self.jobs.get()
            try:
                result = function()
                self.finished.emit(kind, result, "")
            except SyncError as error:
                self.finished.emit(kind, None, str(error))
            except OSError as error:
                # Never include file contents or arbitrary exception text in UI logs.
                code = getattr(error, "winerror", None) or error.errno
                self.finished.emit(kind, None, f"目录或文件访问失败（系统错误 {code}）。请检查权限、网络连接及 SMB 挂载状态")
            except Exception:
                self.finished.emit(kind, None, "操作失败，请检查配置后重试")
            finally:
                self.jobs.task_done()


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
        self.setWindowTitle("目录与启动设置")
        self.resize(640, 300)
        layout = QVBoxLayout(self)
        intro = QLabel("选择保存所有 Profile 的同步目录，以及此设备的 Codex 根目录。")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self.sync = QLineEdit(settings.sync_dir)
        self.sync.setPlaceholderText("本地 / UNC 路径，或 ssh://user@host:22/目录")
        self.root = QLineEdit(settings.codex_root)
        for title, field in (("Profile 同步目录", self.sync), ("Codex 根目录", self.root)):
            row = QHBoxLayout()
            row.addWidget(field)
            button = QPushButton("浏览…")
            button.clicked.connect(lambda checked=False, target=field: self.browse(target))
            row.addWidget(button)
            form.addRow(title, row)
        self.startup = QCheckBox("登录系统后自动启动，并驻留托盘")
        self.startup.setChecked(settings.autostart)
        form.addRow(self.startup)
        layout.addLayout(form)
        hint = QLabel("每 5 分钟自动同步。支持本地、已挂载的 SMB，以及 ssh://user@host:22/绝对目录（也支持 SSH 别名）。SSH 使用 ~/.ssh/config、密钥或 agent；首次连接请先用系统 ssh 核对主机指纹。所有目录需已存在。")
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        layout.addWidget(hint)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setObjectName("error")
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存设置")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.validate)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def browse(self, field):
        folder = QFileDialog.getExistingDirectory(self, "选择本地或已挂载的目录", "" if is_ssh_path(field.text()) else field.text())
        if folder:
            field.setText(folder)

    def validate(self):
        if not self.sync.text().strip() or not self.root.text().strip():
            self.error.setText("请填写两个目录")
            return
        for field in (self.sync, self.root):
            text = field.text().strip()
            if is_ssh_path(text):
                if field is self.root:
                    self.error.setText("Codex 根目录需为此设备上的绝对路径")
                    return
                try:
                    SSHTarget.parse(text)
                except SyncError as error:
                    self.error.setText(str(error))
                    return
                continue
            if text.lower().startswith("smb://"):
                self.error.setText("请使用 Windows UNC 路径或已挂载的 macOS 目录路径")
                return
            if "://" in text or not Path(text).expanduser().is_absolute():
                self.error.setText("请填写绝对路径；同步目录也可使用 ssh:// 远端路径")
                return
        self.accept()

    def value(self):
        return Settings(self.sync.text().strip(), self.root.text().strip(), self.startup.isChecked())


class AddDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("添加 Codex Profile")
        self.resize(650, 460)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Profile 名称"))
        self.name = QLineEdit()
        self.name.setPlaceholderText("例如 工作账号")
        layout.addWidget(self.name)
        layout.addWidget(QLabel("auth.json 完整文本"))
        self.auth = QPlainTextEdit()
        self.auth.setPlaceholderText('粘贴包含 tokens.account_id 和 last_refresh 的 JSON')
        self.auth.setFont(QFont("Courier New", 10))
        layout.addWidget(self.auth)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setObjectName("error")
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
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
        self.store = Store(settings.sync_dir, settings.codex_root) if settings.sync_dir else None
        self.busy = False
        self.profiles = []
        self.pending_settings = None
        self.setWindowTitle("Codex Profile Sync")
        self.setWindowIcon(icon)
        self.resize(920, 610)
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
        description = QLabel("管理多个账号，在此设备与共享目录之间同步登录凭据。")
        description.setObjectName("muted")
        layout.addWidget(description)
        self.paths = QLabel()
        self.paths.setWordWrap(True)
        self.paths.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.paths)
        toolbar = QHBoxLayout()
        self.add_button = QPushButton("＋ 添加 Profile")
        self.add_button.setObjectName("primary")
        self.add_button.clicked.connect(self.add_profile)
        self.switch_button = QPushButton("切换到选中账号")
        self.switch_button.setToolTip("请先完全退出 Codex；切换时会保留此设备上的本机项目")
        self.switch_button.clicked.connect(self.switch_selected)
        self.sync_button = QPushButton("立即同步")
        self.sync_button.clicked.connect(lambda: self.perform("sync"))
        self.refresh_button = QPushButton("刷新列表")
        self.refresh_button.clicked.connect(lambda: self.perform("scan"))
        self.repair_button = QPushButton("恢复本机项目")
        self.repair_button.setToolTip("先完全退出 Codex，再从旧账号快照恢复此设备上的项目；操作前自动备份")
        self.repair_button.clicked.connect(lambda: self.perform("repair"))
        self.settings_button = QPushButton("设置")
        self.settings_button.clicked.connect(self.configure)
        for button in (self.add_button, self.switch_button, self.sync_button, self.refresh_button, self.repair_button):
            toolbar.addWidget(button)
        toolbar.addStretch()
        toolbar.addWidget(self.settings_button)
        layout.addLayout(toolbar)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Profile", "账号 ID", "最后刷新时间", "状态"])
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setAlternatingRowColors(True)
        self.table.cellDoubleClicked.connect(lambda *_: self.switch_selected())
        layout.addWidget(self.table)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        self.notice.setObjectName("error")
        layout.addWidget(self.notice)
        self.status = QLabel("等待首次同步")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        footer = QLabel("每 5 分钟同步 · 关闭窗口后驻留托盘 · 通过托盘菜单退出")
        footer.setObjectName("muted")
        layout.addWidget(footer)
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.activated.connect(self.tray_activated)
        self.tray.setToolTip("Codex Profile Sync")
        self.tray_available = QSystemTrayIcon.isSystemTrayAvailable()
        self.rebuild_menu()
        if self.tray_available:
            self.tray.show()
        else:
            footer.setText("当前系统托盘不可用，关闭窗口会退出程序")
        self.timer = QTimer(self)
        self.timer.setInterval(5 * 60 * 1000)
        self.timer.timeout.connect(lambda: self.perform("sync", automatic=True))
        self.timer.start()
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setInterval(30 * 1000)
        self.refresh_timer.timeout.connect(lambda: self.perform("scan", automatic=True))
        self.refresh_timer.start()
        self.update_paths()

    def update_paths(self):
        self.paths.setText(f"同步目录  {self.settings.sync_dir or '尚未设置'}\nCodex 根目录  {self.settings.codex_root}")

    def show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.perform("scan", automatic=True)

    def tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            if sys.platform == "darwin":
                return
            self.show_window()

    def rebuild_menu(self):
        old_menu = self.tray.contextMenu()
        menu = QMenu(self)
        open_action = menu.addAction("打开主界面")
        open_action.triggered.connect(self.show_window)
        menu.addSeparator()
        title = menu.addAction("切换 Profile")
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
            menu.addAction("尚无可用 Profile").setEnabled(False)
        menu.addSeparator()
        sync = menu.addAction("立即同步")
        sync.setEnabled(not self.busy and self.store is not None)
        sync.triggered.connect(lambda: self.perform("sync"))
        repair = menu.addAction("恢复本机项目（先退出 Codex）")
        repair.setEnabled(not self.busy and self.store is not None)
        repair.triggered.connect(lambda: self.perform("repair"))
        settings = menu.addAction("设置")
        settings.setEnabled(not self.busy)
        settings.triggered.connect(self.configure)
        menu.addSeparator()
        menu.addAction("退出").triggered.connect(self.quit_app)
        self.tray.setContextMenu(menu)
        if old_menu:
            old_menu.deleteLater()

    def set_busy(self, busy):
        self.busy = busy
        for button in (self.add_button, self.switch_button, self.sync_button, self.refresh_button, self.repair_button, self.settings_button):
            button.setEnabled(not busy)
        self.rebuild_menu()

    def perform(self, kind, payload=None, automatic=False):
        if self.busy or self.store is None:
            return
        self.set_busy(True)
        if kind != "scan":
            self.status.setText("正在处理…")
        store = self.store

        def operation():
            message = ""
            if kind == "repair":
                return store.repair_projects(), None, automatic
            if kind == "sync":
                message = store.sync()
            elif kind == "switch":
                message = store.switch(payload)
            elif kind == "add":
                message = store.add(*payload)
            snapshot = store.snapshot()
            return message, snapshot, automatic

        self.worker.submit(kind, operation)

    def completed(self, kind, result, error):
        self.set_busy(False)
        if error:
            self.status.setText(f"{datetime.now():%H:%M:%S}  {error}")
            if kind == "settings":
                self.pending_settings = None
                self.show_window()
                QMessageBox.warning(self, "设置未保存", error)
            elif kind in ("add", "switch", "repair"):
                # An automatic scan here could overwrite the operation error.
                self.showNormal()
                self.raise_()
                self.activateWindow()
                QMessageBox.warning(self, "操作未完成", error)
            else:
                self.notice.setText(error)
            return
        if kind == "settings":
            candidate, store = self.pending_settings
            self.settings, self.store = candidate, store
            self.pending_settings = None
            self.update_paths()
            self.timer.start()
            self.perform("sync")
            return
        message, snapshot, automatic = result
        if kind == "repair":
            self.status.setText(f"{datetime.now():%H:%M:%S}  {message}")
            self.notice.setText("")
            return
        self.profiles = snapshot["profiles"]
        self.render_profiles()
        warnings = []
        if snapshot["local_issue"]:
            warnings.append(snapshot["local_issue"])
        if snapshot["invalid"]:
            warnings.append("以下文件未能加载")
            warnings.extend(f"{entry['name']}.json — {entry['reason']}"
                            for entry in snapshot["invalid_details"])
        self.notice.setText("\n".join(warnings))
        if message:
            self.status.setText(f"{datetime.now():%H:%M:%S}  {message}")
        if snapshot["invalid"] and not self.profiles:
            self.status.setText(f"发现 {len(snapshot['invalid'])} 个文件未能加载，请查看上方的具体原因")
        if kind == "switch":
            self.tray.showMessage("Codex Profile Sync", message, QSystemTrayIcon.MessageIcon.Information, 2500)
        self.rebuild_menu()

    def render_profiles(self):
        selected = self.table.currentRow()
        selected_name = self.table.item(selected, 0).data(Qt.ItemDataRole.UserRole) if selected >= 0 else None
        self.table.setRowCount(len(self.profiles))
        for row, profile in enumerate(self.profiles):
            stamp = profile["refresh"]
            if stamp != "未提供":
                stamp = datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
            values = [profile["name"], profile["account_id"], stamp, "当前账号" if profile["current"] else ""]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                item.setData(Qt.ItemDataRole.UserRole, profile["filename"])
                self.table.setItem(row, column, item)
            if profile["filename"] == selected_name:
                self.table.selectRow(row)
        if not self.profiles:
            self.status.setText("同步目录中尚无有效 Profile，点击「添加 Profile」导入账号")
        current = [p["name"] for p in self.profiles if p["current"]]
        self.tray.setToolTip("Codex Profile Sync" + (" · " + " / ".join(current) if current else ""))

    def add_profile(self):
        dialog = AddDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            payload = (dialog.name.text(), dialog.auth.toPlainText().encode("utf-8"))
            dialog.auth.clear()
            self.perform("add", payload)

    def switch_selected(self):
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(self, "选择 Profile", "请先选择一个 Profile")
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
        self.set_busy(True)
        self.status.setText("正在验证目录并保存设置…")

        def save():
            store = Store(candidate.sync_dir, candidate.codex_root)
            with store.locked():
                pass
            # Saving settings first means failure to register startup remains reviewable.
            # Roll settings back if registration fails.
            old = self.settings
            candidate.save()
            try:
                set_autostart(candidate.autostart)
            except Exception:
                old.save()
                raise
            return None

        self.pending_settings = candidate, Store(candidate.sync_dir, candidate.codex_root)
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
            QMessageBox.information(self, "正在处理", "请等待当前操作完成后再退出。网络目录无响应时，请先恢复网络连接。")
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
    app = QApplication(sys.argv)
    app.setApplicationName("CodexProfileSync")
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
        QMessageBox.information(None, "Codex Profile Sync", "程序已经运行，请从系统托盘打开")
        return 0
    try:
        settings = Settings.load()
        window = MainWindow(settings, icon)
    except (SyncError, OSError):
        QMessageBox.critical(None, "启动失败", f"无法读取配置，请检查此目录下的 settings.json\n{directory}")
        return 1
    if not settings.sync_dir:
        window.show()
        QTimer.singleShot(0, window.configure)
    else:
        if "--tray" not in sys.argv or not window.tray_available:
            window.show()
        QTimer.singleShot(0, lambda: window.perform("sync", automatic=True))
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
