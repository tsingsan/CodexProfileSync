from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from core import SyncError, atomic_write, current_bytes
from i18n import LANGUAGES, tr

APP_NAME = "CodexProfileSync"
LAUNCH_LABEL = "local.codexprofilesync.agent"


def config_directory() -> Path:
    override = os.environ.get("CODEX_PROFILE_SYNC_CONFIG")
    if override:
        return Path(override).expanduser().absolute()
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", str(Path.home() / "AppData/Roaming"))) / APP_NAME
    return Path.home() / "Library/Application Support" / APP_NAME


@dataclass
class Settings:
    sync_dir: str = ""
    codex_root: str = ""
    autostart: bool = True
    language: str = "system"
    sync_smb_id: str | None = None

    def __post_init__(self):
        if not self.codex_root:
            self.codex_root = os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))

    @classmethod
    def load(cls):
        path = config_directory() / "settings.json"
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or not isinstance(data.get("sync_dir"), str)
                    or not isinstance(data.get("codex_root"), str)
                    or not isinstance(data.get("autostart"), bool)
                    or data.get("language", "system") not in LANGUAGES):
                raise ValueError()
            share = data.get("sync_smb_id")
            if share is not None and (not isinstance(share, str) or not re.fullmatch("[0-9a-f]{64}", share)):
                raise ValueError()
            return cls(**data)
        except (ValueError, TypeError):
            raise SyncError(tr("设置文件无效，请修复或移走应用配置目录中的 settings.json 后重新启动")) from None

    def save(self):
        directory = config_directory()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / "settings.json"
        atomic_write(path, json.dumps(asdict(self), ensure_ascii=False, indent=2).encode("utf-8"), current_bytes(path))


def launch_command():
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        return [str(executable), "--tray"]
    if sys.platform == "win32" and executable.with_name("pythonw.exe").exists():
        executable = executable.with_name("pythonw.exe")
    return [str(executable), str(Path(__file__).with_name("app.py").resolve()), "--tray"]


def set_autostart(enabled: bool):
    if sys.platform == "win32":
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, subprocess.list2cmdline(launch_command()))
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
    elif sys.platform == "darwin":
        path = Path.home() / "Library/LaunchAgents" / f"{LAUNCH_LABEL}.plist"
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True)
            content = plistlib.dumps({"Label": LAUNCH_LABEL, "ProgramArguments": launch_command(),
                                     "RunAtLoad": True, "ProcessType": "Interactive"})
            atomic_write(path, content, current_bytes(path))
        else:
            path.unlink(missing_ok=True)
    elif enabled:
        raise SyncError(tr("开机启动目前支持 Windows 和 macOS"))
