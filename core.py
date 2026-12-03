"""Credential synchronization. No GUI dependencies and no credential logging."""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from i18n import tr

MAX_AUTH_BYTES = 4 * 1024 * 1024


class SyncError(Exception):
    pass


def operation_error(error: SyncError | OSError) -> str:
    if isinstance(error, SyncError):
        return str(error)
    # Avoid displaying arbitrary exception text that might contain credentials.
    code = getattr(error, "winerror", None) or error.errno
    return tr("目录或文件访问失败（系统错误 {code}）。请检查权限、网络连接及 SMB 挂载状态", code=code)


def no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


@dataclass(frozen=True)
class Auth:
    raw: bytes
    account_id: str
    refreshed: datetime | None
    data: dict
    submicrosecond: str = ""

    @property
    def refresh_key(self):
        # Fractional digits beyond microseconds still participate in ordering.
        return self.refreshed, self.submicrosecond

    @classmethod
    def parse(cls, raw: bytes) -> "Auth":
        if len(raw) > MAX_AUTH_BYTES:
            raise SyncError(tr("auth.json 超过 4 MB"))
        try:
            data = json.loads(raw, object_pairs_hook=no_duplicate_keys,
                              parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except UnicodeError:
            raise SyncError(tr("文件编码无法识别，请使用 UTF-8、UTF-16 或 UTF-32 的纯文本 JSON")) from None
        except json.JSONDecodeError as error:
            raise SyncError(tr("JSON 格式错误，第 {line} 行第 {column} 列",
                               line=error.lineno, column=error.colno)) from None
        except ValueError:
            raise SyncError(tr("JSON 不能包含重复字段或 NaN/Infinity")) from None
        if not isinstance(data, dict):
            raise SyncError(tr("auth.json 的顶层必须是 JSON 对象"))
        tokens = data.get("tokens")
        account_id = tokens.get("account_id") if isinstance(tokens, dict) else None
        if not isinstance(account_id, str) or not account_id.strip():
            raise SyncError(tr("缺少有效的 tokens.account_id"))
        refreshed = None
        submicrosecond = ""
        stamp = data.get("last_refresh")
        if stamp is not None:
            if not isinstance(stamp, str):
                raise SyncError(tr("last_refresh 必须是带时区的 ISO 8601 时间"))
            try:
                normalized = stamp.replace("Z", "+00:00")
                fraction = re.match(r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}\.(\d+)", normalized)
                if fraction:
                    digits = fraction.group(1)
                    submicrosecond = digits[6:].rstrip("0")
                    normalized = (normalized[:fraction.start(1)] + digits[:6].ljust(6, "0")
                                  + normalized[fraction.end(1):])
                refreshed = datetime.fromisoformat(normalized)
                if refreshed.tzinfo is None:
                    raise ValueError()
                refreshed = refreshed.astimezone(timezone.utc)
            except ValueError:
                raise SyncError(tr("last_refresh 必须是带时区的 ISO 8601 时间")) from None
        return cls(raw, account_id, refreshed, data, submicrosecond)


def read_auth(path: Path) -> Auth:
    if path.is_symlink():
        raise SyncError(tr("凭据文件不能是符号链接"))
    with path.open("rb") as stream:
        return Auth.parse(stream.read(MAX_AUTH_BYTES + 1))


def current_bytes(path: Path) -> bytes | None:
    try:
        if path.is_symlink():
            raise SyncError(tr("凭据文件不能是符号链接"))
        with path.open("rb") as stream:
            return stream.read(MAX_AUTH_BYTES + 1)
    except FileNotFoundError:
        return None


def atomic_write(path: Path, content: bytes, expected: bytes | None):
    """Replace in the same directory, checking external changes before commit."""
    if hasattr(path, "atomic_write"):
        return path.atomic_write(content, expected)
    if current_bytes(path) != expected:
        raise SyncError(tr("文件已被其他程序修改，请重新操作"))
    fd, temporary = tempfile.mkstemp(prefix=".codex-sync-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if current_bytes(path) != expected:
            raise SyncError(tr("写入前检测到文件变化，请重新操作"))
        os.replace(temporary, path)
    finally:
        try:
            Path(temporary).unlink(missing_ok=True)
        except OSError:
            pass


class DirectoryLock:
    """mkdir is atomic on local filesystems and SMB. Never steal an active lock."""
    def __init__(self, directory: Path):
        self.path = directory / ".codex-profile-sync.lock"

    def __enter__(self):
        deadline = time.monotonic() + 3
        while True:
            try:
                self.path.mkdir(mode=0o700)
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise SyncError(tr("目录正在被其他同步程序使用。若程序曾异常退出，请确认所有设备都已停止同步，再删除目录中的 .codex-profile-sync.lock 文件夹")) from None
                time.sleep(0.1)
        try:
            owner = {"host": socket.gethostname(), "pid": os.getpid(),
                     "started": datetime.now(timezone.utc).isoformat()}
            (self.path / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
        except OSError:
            self.path.rmdir()
            raise
        return self

    def __exit__(self, *_):
        (self.path / "owner.json").unlink()
        self.path.rmdir()


def profile_name(name: str) -> str:
    name = unicodedata.normalize("NFKC", name.strip())
    if (not name or len(name) > 80 or name.startswith(".") or name.endswith((".", " "))
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)):
        raise SyncError(tr("名称需为 1–80 个字符，不能含路径分隔符或 Windows 文件名特殊字符"))
    if name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        raise SyncError(tr("此名称是 Windows 保留名称，请更换"))
    return name


class Store:
    def __init__(self, sync_dir: str, codex_root: str, sync_smb_id: str | None = None):
        from ssh_storage import SFTPStorage, is_ssh_path
        self.remote = SFTPStorage(sync_dir) if is_ssh_path(sync_dir) else None
        if "://" in sync_dir and self.remote is None:
            raise SyncError(tr("同步目录需为本地绝对路径、SMB 挂载路径或 ssh:// 远端路径"))
        if "://" in codex_root or not Path(codex_root).expanduser().is_absolute():
            raise SyncError(tr("Codex 根目录需为此设备上的绝对路径"))
        self.directory = self.remote.directory if self.remote else Path(sync_dir).expanduser().absolute()
        if sys.platform == "darwin" and not self.remote:
            self.directory = Path(os.path.abspath(self.directory))
        self.root = Path(codex_root).expanduser().absolute()
        if not self.remote and os.path.normcase(str(self.directory)) == os.path.normcase(str(self.root)):
            raise SyncError(tr("同步目录与 Codex 根目录需要分别设置"))
        self.local = self.root / "auth.json"
        self.sync_smb_id = sync_smb_id
        self._using_volume_path = False
        self._macos_volume = (sys.platform == "darwin" and not self.remote
                              and self.directory.is_relative_to("/Volumes")
                              and self.directory != Path("/Volumes"))

    def check_directories(self):
        with self.connected():
            self._check_directories()

    def _check_directories(self):
        directories = ((self.root, tr("本机 Codex 根目录")),
                       (self.directory, tr("SSH 远端同步目录") if self.remote else tr("Profile 同步目录")))
        for path, label in directories:
            try:
                is_directory = path.is_dir()
            except PermissionError:
                raise SyncError(tr("{label}没有访问权限：{path}", label=label, path=path)) from None
            except OSError as error:
                code = getattr(error, "winerror", None) or error.errno
                raise SyncError(tr("{label}无法访问：{path}（系统错误 {code}）",
                                   label=label, path=path, code=code)) from None
            if not is_directory:
                hint = tr("。SSH 已连接，请检查 SFTP 视角下的绝对路径") if self.remote and path is self.directory else ""
                raise SyncError(tr("{label}不存在或不是文件夹：{path}{hint}",
                                   label=label, path=path, hint=hint))
        if not self.remote and self.directory.samefile(self.root):
            raise SyncError(tr("同步目录与 Codex 根目录需要分别设置"))

    @contextmanager
    def connected(self):
        if self.remote:
            with self.remote.connected():
                yield
        elif self._macos_volume and not self._using_volume_path:
            from macos_mounts import resolve_directory
            original = self.directory
            try:
                directory, identity = resolve_directory(original, self.sync_smb_id)
            except ValueError as error:
                raise SyncError(str(error)) from None
            self.directory, self.sync_smb_id = directory, identity
            self._using_volume_path = True
            try:
                yield
            finally:
                self.directory = original
                self._using_volume_path = False
        else:
            yield

    @contextmanager
    def locked(self):
        with self.connected():
            self._check_directories()
            # Remote lock first; local paths retain stable ordering for swapped setups.
            paths = ((self.directory, self.root) if self.remote else
                     sorted((self.directory, self.root), key=lambda p: str(p).casefold()))
            with DirectoryLock(paths[0]), DirectoryLock(paths[1]):
                yield

    def scan(self):
        with self.connected():
            return self._scan()

    def _scan(self):
        self._check_directories()
        profiles, invalid = [], []
        for path in sorted(self.directory.iterdir(), key=lambda p: p.name.casefold()):
            if path.suffix.lower() != ".json" or path.name.startswith("."):
                continue
            try:
                auth = read_auth(path)
                profiles.append((path, auth))
            except SyncError as error:
                invalid.append({"name": path.stem, "reason": str(error)})
            except PermissionError:
                invalid.append({"name": path.stem, "reason": tr("没有文件读取权限，请检查文件或 SMB 共享权限")})
            except IsADirectoryError:
                invalid.append({"name": path.stem, "reason": tr("这是文件夹，需要 JSON 文件")})
            except FileNotFoundError:
                invalid.append({"name": path.stem, "reason": tr("文件已移动或删除，请刷新")})
            except OSError as error:
                code = getattr(error, "winerror", None) or error.errno
                invalid.append({"name": path.stem, "reason": tr("读取文件失败，系统错误 {code}", code=code)})
        return profiles, invalid

    def local_auth(self):
        try:
            return read_auth(self.local), ""
        except FileNotFoundError:
            local_issue = tr("Codex 根目录中还没有 auth.json，可选择一个 Profile 切换")
        except SyncError as error:
            local_issue = tr("本地 auth.json 无法使用，{error}", error=error)
        except OSError as error:
            code = getattr(error, "winerror", None) or error.errno
            local_issue = tr("本地 auth.json 无法读取，系统错误 {code}", code=code)
        return None, local_issue

    def snapshot(self, *, scanned=None):
        profiles, invalid = self.scan() if scanned is None else scanned
        local, local_issue = self.local_auth()
        local_id = local.account_id if local else None
        return {"profiles": [{"name": path.stem, "filename": path.name,
                              "account_id": auth.account_id,
                              "refresh": auth.refreshed.isoformat() if auth.refreshed else None,
                              "current": auth.account_id == local_id}
                             for path, auth in profiles],
                "invalid": [entry["name"] for entry in invalid],
                "invalid_details": invalid, "local_issue": local_issue}

    def _sync(self) -> tuple[str, bytes | None]:
        local_raw = current_bytes(self.local)
        if local_raw is None:
            return tr("本地没有 auth.json，已跳过同步"), None
        try:
            local = Auth.parse(local_raw)
        except SyncError:
            return tr("本地 auth.json 无效或缺少 account_id，已跳过同步"), local_raw
        profiles, _ = self.scan()
        matches = [(path, auth) for path, auth in profiles if auth.account_id == local.account_id]
        if not matches:
            return tr("没有 account_id 匹配的 Profile，已跳过同步"), local.raw
        if local.refreshed is None or any(auth.refreshed is None for _, auth in matches):
            raise SyncError(tr("匹配的凭据缺少 last_refresh，无法比较新旧，已跳过同步"))
        candidates = [(self.local, local), *matches]
        newest_time = max(auth.refresh_key for _, auth in candidates)
        newest = [auth for _, auth in candidates if auth.refresh_key == newest_time]
        if any(auth.data != newest[0].data for auth in newest[1:]):
            raise SyncError(tr("相同 account_id 的最新凭据时间相同但内容不同，请人工确认后重新导入"))
        winner = newest[0]
        winner_path = next(path for path, auth in candidates if auth is winner)
        # Check every participant before modifying any file.
        for path, auth in candidates:
            if current_bytes(path) != auth.raw:
                raise SyncError(tr("同步期间检测到文件变化，下次将重新比较"))
        changed = 0
        for path, auth in candidates:
            if auth.refresh_key < newest_time:
                if current_bytes(winner_path) != winner.raw:
                    raise SyncError(tr("最新凭据已被其他程序修改，下次将重新比较"))
                if current_bytes(self.local) not in (local.raw, winner.raw):
                    raise SyncError(tr("Codex 登录已变化，同步已中止，下次将重新比较"))
                atomic_write(path, winner.raw, auth.raw)
                changed += 1
        synced_local = local.raw
        if local.refresh_key < newest_time:
            message = tr("已从同步目录更新本机 auth.json。")
            synced_local = winner.raw
        elif changed:
            message = tr("本机凭据已是最新，已更新同步目录中的 {count} 个文件。", count=changed)
        else:
            message = tr("本机凭据已与同步目录一致。")
        if current_bytes(self.local) != synced_local:
            raise SyncError(tr("Codex 登录已变化，同步已中止，下次将重新比较"))
        return f"{message} {tr('若 Codex 仍提示登录过期，请完全退出 Codex 后重新打开。')}", synced_local

    def sync(self):
        with self.locked():
            return self._sync()[0]

    def add(self, name: str, raw: bytes):
        name = profile_name(name)
        Auth.parse(raw)
        with self.locked():
            if any(p.name.casefold() == f"{name}.json".casefold() for p in self.directory.iterdir()):
                raise SyncError(tr("同名 Profile 已存在，请更换名称"))
            atomic_write(self.directory / f"{name}.json", raw, None)
        return tr("已添加 Profile {name}", name=name)

    def switch(self, filename: str):
        if (Path(filename).name != filename or "/" in filename or "\\" in filename
                or filename.startswith(".") or not filename.lower().endswith(".json")):
            raise SyncError(tr("无效的 Profile 文件名"))
        with self.locked():
            from project_state import check_switch_ready, preserve_for_switch
            # Validate and prepare desktop state before syncing or changing auth.
            check_switch_ready(self.root)
            # Persist a refreshed outgoing account before replacing local credentials.
            _, previous = self._sync()
            chosen_path = self.directory / filename
            chosen = read_auth(chosen_path)
            preserve_for_switch(self.root, chosen)
            if current_bytes(chosen_path) != chosen.raw:
                raise SyncError(tr("Profile 已变化，请重试"))
            atomic_write(self.local, chosen.raw, previous)
        return tr("已切换到 {name}", name=Path(filename).stem)

    def repair_projects(self):
        from project_state import restore_projects
        # Recovery is local and must not require an available SSH/SMB share.
        with DirectoryLock(self.root):
            return restore_projects(self.root)
