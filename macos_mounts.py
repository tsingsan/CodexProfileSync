"""Resolve a saved macOS volume path after Finder remounts an SMB share."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from i18n import tr


def volume_root(path: PurePosixPath) -> PurePosixPath | None:
    if len(path.parts) >= 3 and path.parts[:2] == ("/", "Volumes"):
        return PurePosixPath(*path.parts[:3])
    return None


def _share_id(source: str) -> str | None:
    try:
        url = urlsplit("smb:" + source)
        if not url.hostname or not url.path.strip("/") or url.query or url.fragment:
            return None
        # Keep the user and share in the identity. A NAS may map "home" to
        # different data for different users. Exclude passwords and raw URLs.
        values = [unquote(url.username or ""), url.hostname.casefold(),
                  url.port or 445, unquote(url.path.rstrip("/"))]
    except ValueError:
        return None
    return hashlib.sha256(json.dumps(values).encode("utf-8")).hexdigest()


def parse_mounts(output: str) -> dict[PurePosixPath, str | None]:
    """Map Finder volume roots to SMB identities or None for local volumes."""
    volumes = {}
    for line in output.splitlines():
        description, separator, flags = line.rpartition(" (")
        source, delimiter, folder = description.partition(" on /")
        if not separator or not delimiter or not flags.endswith(")"):
            continue
        path = PurePosixPath("/" + folder)
        if path != volume_root(path) or ".." in path.parts:
            continue
        fs_type = flags[:-1].split(",", 1)[0]
        if fs_type == "smbfs":
            identity = _share_id(source)
            if identity is not None:
                volumes[path] = identity
        else:
            volumes[path] = None
    return volumes


def select_directory(configured: PurePosixPath, saved_id: str | None,
                     volumes: dict[PurePosixPath, str | None]) -> tuple[PurePosixPath, str | None]:
    original = volume_root(configured)
    if original is None:
        return configured, None
    if saved_id is None and original in volumes:
        return configured, volumes[original]
    if saved_id is not None:
        if volumes.get(original) == saved_id:
            return configured, saved_id
        matches = [mount for mount, identity in volumes.items() if identity == saved_id]
        if len(matches) == 1:
            return matches[0] / configured.relative_to(original), saved_id
        if matches:
            raise ValueError(tr("检测到同一 SMB 共享挂载了多次。请只保留一个连接，或重新选择同步目录。"))
    raise ValueError(tr("找不到已配置的 NAS 挂载。请在 Finder 重新连接原来的 SMB 共享，然后重试。目录：{path}",
                        path=configured))


def resolve_directory(configured: Path, saved_id: str | None) -> tuple[Path, str | None]:
    try:
        result = subprocess.run(["/sbin/mount"], capture_output=True, check=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        raise ValueError(tr("无法读取 macOS 的挂载列表，请检查 NAS 连接后重试。")) from None
    volumes = parse_mounts(os.fsdecode(result.stdout))
    selected, identity = select_directory(PurePosixPath(configured.as_posix()), saved_id, volumes)
    path = Path(selected)
    root = volume_root(selected)
    if root is None:
        return path, identity
    mount = Path(root)
    # Reject an unmounted placeholder or a symlink leading outside the share.
    if not os.path.ismount(mount) or not path.resolve().is_relative_to(mount.resolve()):
        raise ValueError(tr("NAS 挂载已变化或目录指向共享以外的位置，请检查连接。"))
    if path.exists() and path.stat().st_dev != mount.stat().st_dev:
        raise ValueError(tr("NAS 挂载已变化或目录指向共享以外的位置，请检查连接。"))
    return path, identity
