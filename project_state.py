"""Keep this device's local project metadata when Codex changes renderer accounts.

The desktop state format is private. Only the observed v1 account container is
supported; credentials, account atoms, remote selection and chat contents stay
outside this module's allowlist.
"""
from __future__ import annotations

import base64
import copy
import csv
import hashlib
import json
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from core import Auth, MAX_AUTH_BYTES, SyncError, atomic_write, current_bytes, no_duplicate_keys
from i18n import tr

ACCOUNT_STATE = "electron-account-renderer-state-v1"
STATE_FILE = ".codex-global-state.json"
DICT_KEYS = ("local-projects", "electron-workspace-root-labels", "project-appearances")
LIST_KEYS = ("project-order", "electron-saved-workspace-roots")
HOST_KEYS = ("app-server-project-id-by-legacy-project-id-by-host",
             "app-server-projects-migration-by-host")


def ensure_codex_closed():
    """The desktop caches this file; a file lock alone cannot protect it."""
    try:
        if sys.platform == "win32":
            result = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, check=True,
                creationflags=subprocess.CREATE_NO_WINDOW, timeout=15)
            names = {row[0].casefold() for row in csv.reader(
                result.stdout.decode(errors="replace").splitlines()) if row}
            running = bool(names & {"chatgpt.exe", "codex.exe"})
        else:
            result = subprocess.run(["ps", "-A", "-o", "comm="], capture_output=True,
                                    text=True, check=True, timeout=15)
            running = any(Path(line.strip()).name.casefold() in {"chatgpt", "codex"}
                          for line in result.stdout.splitlines())
    except (OSError, subprocess.SubprocessError):
        raise SyncError(tr("无法检查 Codex 是否退出，已保留原文件，请稍后重试")) from None
    if running:
        raise SyncError(tr("请先从 Codex 菜单完全退出 Codex，再切换账号或恢复本机项目；仅关闭窗口可能仍在后台运行"))


def renderer_owner(auth: Auth) -> str:
    # Matches the observed desktop v1 owner: sha256(JSON.stringify([userId, accountId])).
    # Decode locally for an index only; this is not JWT verification or authorization.
    for key in ("id_token", "access_token"):
        token = auth.data.get("tokens", {}).get(key)
        if not isinstance(token, str):
            continue
        try:
            part = token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            info = claims.get("https://api.openai.com/auth", {})
            user = info.get("chatgpt_user_id") or info.get("user_id")
            account = info.get("chatgpt_account_id")
            if not isinstance(user, str) or not user or account != auth.account_id:
                continue
            identity = json.dumps([user, auth.account_id], ensure_ascii=False, separators=(",", ":"))
            return hashlib.sha256(identity.encode("utf-8")).hexdigest()
        except (ValueError, IndexError, AttributeError, TypeError):
            continue
    raise SyncError(tr("无法识别 Profile 的桌面账号身份，不能安全保留项目；请重新导入完整 auth.json"))


def load_state(root: Path):
    path = root / STATE_FILE
    raw = current_bytes(path)
    if raw is None:
        return path, None, None
    try:
        if len(raw) > MAX_AUTH_BYTES:
            raise ValueError()
        state = json.loads(raw, object_pairs_hook=no_duplicate_keys,
                           parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        if not isinstance(state, dict):
            raise ValueError()
        accounts = state.get(ACCOUNT_STATE)
        if accounts is not None:
            if (not isinstance(accounts, dict) or not isinstance(accounts.get("inactive"), dict)
                    or not isinstance(accounts.get("owner"), (str, type(None)))):
                raise ValueError()
            for snapshot in accounts["inactive"].values():
                if (not isinstance(snapshot, dict) or not isinstance(snapshot.get("atoms"), dict)
                        or not isinstance(snapshot.get("globals"), dict)):
                    raise ValueError()
    except (ValueError, UnicodeError):
        raise SyncError(tr("Codex 项目状态格式无法识别或超过 4 MB，已保留原文件")) from None
    return path, raw, state


def _merge_projects(target: dict, sources: list[dict]):
    """Add missing metadata, keeping destination entries on conflicts."""
    for scope in [target, *sources]:
        for key in (*DICT_KEYS, *HOST_KEYS, "thread-project-assignments"):
            if key in scope and not isinstance(scope[key], dict):
                raise SyncError(tr("Codex 项目状态格式无法识别，已保留原文件"))
        for key in LIST_KEYS:
            if key in scope and not isinstance(scope[key], list):
                raise SyncError(tr("Codex 项目状态格式无法识别，已保留原文件"))
    for source in sources:
        for key in DICT_KEYS:
            value = source.get(key)
            if isinstance(value, dict):
                destination = target.setdefault(key, {})
                if not isinstance(destination, dict):
                    raise SyncError(tr("Codex 项目状态格式无法识别，已保留原文件"))
                for name, item in value.items():
                    destination.setdefault(name, copy.deepcopy(item))
        for key in LIST_KEYS:
            value = source.get(key)
            if isinstance(value, list):
                destination = target.setdefault(key, [])
                if not isinstance(destination, list):
                    raise SyncError(tr("Codex 项目状态格式无法识别，已保留原文件"))
                for item in value:
                    if item not in destination:
                        destination.append(copy.deepcopy(item))
        for key in HOST_KEYS:
            value = source.get(key)
            if not isinstance(value, dict):
                continue
            for host, entries in value.items():
                if not host.startswith("local:") or not isinstance(entries, dict):
                    continue
                destination = target.setdefault(key, {}).setdefault(host, {})
                if not isinstance(destination, dict):
                    raise SyncError(tr("Codex 项目状态格式无法识别，已保留原文件"))
                for name, item in entries.items():
                    destination.setdefault(name, copy.deepcopy(item))
    # Local chat/project links are metadata. Do not copy pins, cloud projects,
    # account atoms, chat contents, writable roots, or remote host selection.
    projects = target.get("local-projects", {})
    for source in sources:
        for thread, assignment in source.get("thread-project-assignments", {}).items():
            if (isinstance(assignment, dict) and assignment.get("projectKind") == "local"
                    and assignment.get("projectId") in projects):
                target.setdefault("thread-project-assignments", {}).setdefault(
                    thread, copy.deepcopy(assignment))


def _sources(state: dict):
    accounts = state.get(ACCOUNT_STATE, {})
    return [state, *(v["globals"] for v in accounts.get("inactive", {}).values())]


def _save(path: Path, previous: bytes, state: dict) -> Path | None:
    content = json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    if len(content) > MAX_AUTH_BYTES:
        raise SyncError(tr("合并后的项目状态超过 4 MB，已保留原文件"))
    if json.loads(previous) == state:
        return None
    ensure_codex_closed()
    if current_bytes(path) != previous:
        raise SyncError(tr("Codex 项目状态已变化，请完全退出 Codex 后重试"))
    backup_dir = path.parent / ".codex-profile-sync-backups"
    if backup_dir.is_symlink():
        raise SyncError(tr("项目备份目录不能是符号链接"))
    backup_dir.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = backup_dir / f"projects-{stamp}-{uuid.uuid4().hex[:8]}.json"
    atomic_write(backup, previous, None)
    ensure_codex_closed()
    atomic_write(path, content, previous)
    return backup


def check_switch_ready(root: Path):
    _, _, state = load_state(root)
    if state is not None and ACCOUNT_STATE in state:
        ensure_codex_closed()


def preserve_for_switch(root: Path, chosen: Auth) -> Path | None:
    path, previous, state = load_state(root)
    if state is None or ACCOUNT_STATE not in state:
        return None  # Older desktop versions share their project state already.
    ensure_codex_closed()
    sources = copy.deepcopy(_sources(state))
    if not any(s.get("local-projects") for s in sources):
        return None
    owner = renderer_owner(chosen)
    accounts = state[ACCOUNT_STATE]
    if owner == accounts["owner"]:
        target = state
    else:
        target = accounts["inactive"].setdefault(owner, {"atoms": {}, "globals": {}})["globals"]
    _merge_projects(target, sources)
    return _save(path, previous, state)


def restore_projects(root: Path) -> str:
    ensure_codex_closed()
    path, previous, state = load_state(root)
    if state is None:
        raise SyncError(tr("没有找到 Codex 项目状态文件，请检查 Codex 根目录设置"))
    if ACCOUNT_STATE in state and state[ACCOUNT_STATE]["owner"] is None:
        raise SyncError(tr("Codex 尚未记录当前账号，请先打开 Codex 完成登录，再完全退出后恢复"))
    before = len(state.get("local-projects", {}))
    _merge_projects(state, copy.deepcopy(_sources(state)))
    after = len(state.get("local-projects", {}))
    if not after:
        raise SyncError(tr("当前状态和账号快照中均未找到可恢复的本机项目"))
    backup = _save(path, previous, state)
    if backup is None:
        return tr("本机项目已完整，共 {count} 个；可重新启动 Codex", count=after)
    return tr("已恢复 {restored} 个本机项目，共 {total} 个；可重新启动 Codex。备份：{backup}",
              restored=after - before, total=after, backup=backup)
