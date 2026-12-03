"""Download verified releases from the project's public GitHub repository."""
from __future__ import annotations

import ctypes
import hashlib
import os
import platform
import posixpath
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from base64 import b64encode
from http.client import HTTPException
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

from core import SyncError
from i18n import tr
from settings import config_directory
from version import VERSION

RELEASES = "https://github.com/tsingsan/CodexProfileSync/releases"
TAG = r"v(\d+)\.(\d+)\.(\d+)"
DOWNLOAD_HOSTS = {"github.com", "release-assets.githubusercontent.com",
                  "objects.githubusercontent.com", "github-releases.githubusercontent.com"}
MAX_PACKAGE = 512 * 1024 * 1024
APP_BUNDLE = "CodexProfileSync.app"


class GitHubRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        destination = urlsplit(newurl)
        if destination.scheme != "https" or destination.netloc not in DOWNLOAD_HOSTS:
            raise SyncError(tr("GitHub 更新重定向到了无法验证的地址"))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(url):
    try:
        handlers = [GitHubRedirect()]
        if sys.platform == "darwin":
            # The frozen app cannot assume Python's certificate setup exists.
            import certifi
            context = ssl.create_default_context()
            context.load_verify_locations(cafile=certifi.where())
            handlers.append(HTTPSHandler(context=context))
        return build_opener(*handlers).open(
            Request(url, headers={"User-Agent": f"CodexProfileSync/{VERSION}"}), timeout=20)
    except (OSError, HTTPException):
        raise SyncError(tr("无法连接 GitHub Releases，请检查网络后重试")) from None


def available_update():
    with request(f"{RELEASES}/latest") as response:
        match = re.fullmatch(re.escape(f"{RELEASES}/tag/") + TAG, response.geturl())
    if not match:
        raise SyncError(tr("无法识别 GitHub 上的最新发布版本"))
    version = tuple(map(int, match.groups()))
    return match.group(0).rsplit("/", 1)[-1] if version > tuple(map(int, VERSION.split("."))) else None


def package_name(kind):
    if sys.platform == "win32":
        name = "CodexProfileSync" if kind == "desktop" else "codex-profile-sync"
        return f"{name}-windows-x64.exe"
    if sys.platform == "darwin":
        architecture = {"arm64": "arm64", "x86_64": "x64"}.get(platform.machine())
        if architecture:
            return f"CodexProfileSync-macos-{architecture}.zip"
    raise SyncError(tr("当前平台暂不支持自动安装更新"))


def download_package(tag, filename, path):
    url = f"{RELEASES}/download/{tag}/{filename}"
    try:
        with request(url + ".sha256") as response:
            checksum = response.read(1024)
        match = re.fullmatch(rb"([0-9a-fA-F]{64})[ \t]+\*?" + re.escape(filename.encode()) + rb"\s*", checksum)
        if not match:
            raise SyncError(tr("GitHub 发布包缺少有效的 SHA-256 校验值"))
        digest = hashlib.sha256()
        size = 0
        deadline = time.monotonic() + 5 * 60
        with request(url) as response, path.open("xb") as output:
            while chunk := response.read(256 * 1024):
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                size += len(chunk)
                if size > MAX_PACKAGE:
                    raise SyncError(tr("GitHub 更新包超过大小限制"))
                digest.update(chunk)
                output.write(chunk)
        if digest.hexdigest().encode() != match[1].lower():
            raise SyncError(tr("更新包的 SHA-256 校验失败"))
    except (OSError, HTTPException):
        raise SyncError(tr("下载更新失败，请检查网络连接和安装目录权限")) from None


def extract_mac_package(archive, directory):
    # ditto preserves the App bundle's symlinks and Apple archive attributes.
    with zipfile.ZipFile(archive) as package:
        seen = set()
        links = set()
        for entry in package.infolist():
            path = PurePosixPath(entry.filename)
            if (not path.parts or path.is_absolute() or ".." in path.parts
                    or "\\" in entry.filename or path in seen
                    or path.parts[0] not in {APP_BUNDLE, "codex-profile-sync", "__MACOSX"}):
                raise SyncError(tr("Mac 更新包的目录结构无效"))
            seen.add(path)
            if stat.S_ISLNK(entry.external_attr >> 16):
                if not 0 < entry.file_size < 4096:
                    raise SyncError(tr("Mac 更新包的目录结构无效"))
                destination = package.read(entry).decode("utf-8")
                resolved = PurePosixPath(posixpath.normpath(str(path.parent / destination)))
                if path.parts[0] != APP_BUNDLE or not resolved.is_relative_to(APP_BUNDLE):
                    raise SyncError(tr("Mac 更新包包含指向 App 目录之外的符号链接"))
                links.add(path)
        if any(parent in links for child in seen for parent in child.parents):
            raise SyncError(tr("Mac 更新包的目录结构无效"))
    subprocess.run(["/usr/bin/ditto", "-x", "-k", str(archive), str(directory)],
                   check=True, capture_output=True, timeout=90)


def install_update(tag, kind):
    """Return True when a helper will finish after the current process exits."""
    if not re.fullmatch(TAG, tag) or tuple(map(int, tag[1:].split("."))) <= tuple(map(int, VERSION.split("."))):
        raise SyncError(tr("更新版本必须高于当前版本"))
    if not getattr(sys, "frozen", False):
        raise SyncError(tr("请从 GitHub Releases 安装打包版，源码运行模式只支持检查更新"))
    filename = package_name(kind)
    executable = Path(sys.executable).resolve()
    mac_app = sys.platform == "darwin" and kind == "desktop"
    target = executable.parents[2] if mac_app else executable
    if mac_app and target.suffix.lower() != ".app":
        raise SyncError(tr("无法确定当前 Mac App 的安装位置"))

    stage = None
    handed_off = False
    try:
        # Stage beside the target so replacement stays on the same filesystem.
        stage = Path(tempfile.mkdtemp(prefix=".codex-profile-update-", dir=target.parent))
        package = stage / filename
        download_package(tag, filename, package)
        if sys.platform == "win32":
            launch_windows_update(stage, package, target, kind == "desktop")
        else:
            extracted = stage / "extracted"
            extract_mac_package(package, extracted)
            update = extracted / (APP_BUNDLE if mac_app else "codex-profile-sync")
            binary = update / "Contents/MacOS/CodexProfileSync" if mac_app else update
            if not binary.is_file() or not os.access(binary, os.X_OK):
                raise SyncError(tr("Mac 更新包缺少可执行程序"))
            if not mac_app:
                os.replace(update, target)
                return False
            launch_mac_update(stage, update, target)
        handed_off = True
        return True
    except (OSError, subprocess.SubprocessError, zipfile.BadZipFile, UnicodeError):
        raise SyncError(tr("无法安装更新，请检查安装目录的写入权限，或从 GitHub 手动下载")) from None
    finally:
        if stage is not None and not handed_off:
            shutil.rmtree(stage, ignore_errors=True)


def update_log():
    return config_directory() / "update-error.log"


def launch_windows_update(stage, package, target, restart):
    log = update_log()
    log.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, CPS_UPDATE_PID=str(os.getpid()), CPS_UPDATE_STAGE=str(stage),
               CPS_UPDATE_PACKAGE=str(package), CPS_UPDATE_TARGET=str(target), CPS_UPDATE_LOG=str(log),
               CPS_UPDATE_RESTART="1" if restart else "0", PYINSTALLER_RESET_ENVIRONMENT="1")
    script = r"""
$ErrorActionPreference = 'Stop'
try {
    Wait-Process -Id ([int]$env:CPS_UPDATE_PID) -Timeout 30 -ErrorAction SilentlyContinue
    for ($attempt = 0; ; $attempt++) {
        try {
            [IO.File]::Replace($env:CPS_UPDATE_PACKAGE, $env:CPS_UPDATE_TARGET, [NullString]::Value)
            break
        } catch [IO.IOException] {
            if ($attempt -ge 39) { throw }
            Start-Sleep -Milliseconds 500
        }
    }
    Remove-Item -LiteralPath $env:CPS_UPDATE_LOG -Force -ErrorAction SilentlyContinue
    if ($env:CPS_UPDATE_RESTART -eq '1') {
        Start-Process -FilePath $env:CPS_UPDATE_TARGET
    }
} catch {
    $_.Exception.Message | Set-Content -LiteralPath $env:CPS_UPDATE_LOG
} finally {
    Remove-Item -LiteralPath $env:CPS_UPDATE_STAGE -Recurse -Force -ErrorAction SilentlyContinue
}
"""
    shell = Path(os.environ.get("WINDIR", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = [str(shell), "-NoProfile", "-NonInteractive", "-EncodedCommand",
               b64encode(script.encode("utf-16-le")).decode("ascii")]
    set_dll_directory = ctypes.windll.kernel32.SetDllDirectoryW
    frozen = getattr(sys, "frozen", False)
    if frozen:
        set_dll_directory(None)
    try:
        return subprocess.Popen(command, env=env, cwd=target.parent, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    finally:
        if frozen:
            set_dll_directory(sys._MEIPASS)


def launch_mac_update(stage, update, target):
    log = update_log()
    log.parent.mkdir(parents=True, exist_ok=True)
    script = r"""
set -eu
pid=$1 stage=$2 update=$3 target=$4 log=$5
for attempt in $(seq 1 30); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 1
done
backup="$stage/previous.app"
if kill -0 "$pid" 2>/dev/null; then
    echo "Codex Profile Sync did not exit in time." > "$log"
elif mv "$target" "$backup" 2>"$log"; then
    if mv "$update" "$target" 2>>"$log"; then
        rm -f "$log"
        /usr/bin/open "$target" || echo "Could not reopen the updated app." > "$log"
    elif ! mv "$backup" "$target" 2>>"$log"; then
        printf '\nPrevious app kept at %s\n' "$backup" >>"$log"
        exit 1
    fi
fi
rm -rf "$stage"
"""
    subprocess.Popen(["/bin/sh", "-c", script, "codex-profile-update", str(os.getpid()),
                      str(stage), str(update), str(target), str(log)],
                     cwd=target.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
