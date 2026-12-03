"""Read Codex rate limits through an isolated app-server session."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Thread

from core import Auth, SyncError
from i18n import tr

QUERY_TIMEOUT = 20
MAX_REPLY_BYTES = 1024 * 1024
FIVE_HOURS = 5 * 60
ONE_WEEK = 7 * 24 * 60


def codex_executable():
    override = Path(os.environ.get("CODEX_CLI_PATH", ""))
    if override.is_absolute() and (executable := shutil.which(str(override))):
        return executable

    directories = os.get_exec_path()
    if sys.platform == "darwin":
        # Finder does not inherit the interactive shell's PATH.
        directories.extend(("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin")))
    for directory in map(Path, directories):
        if directory.is_absolute() and (executable := shutil.which(str(directory / "codex"))):
            return executable

    if executable := desktop_codex_executable():
        return executable
    raise SyncError(tr("找不到 Codex 程序，请安装 Codex，或将 CODEX_CLI_PATH 设为程序的完整路径"))


def desktop_codex_executable():
    if sys.platform == "win32":
        local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))
        if not local_app_data.is_absolute():
            return None
        runtime = local_app_data / "OpenAI/Codex/bin"
        # Desktop updates create versioned directories. Use the newest available
        # executable without relying on a particular version directory name.
        candidates = []
        for path in runtime.glob("*/codex.exe"):
            try:
                if executable := shutil.which(str(path)):
                    candidates.append((path.stat().st_mtime_ns, executable))
            except OSError:
                continue
        return max(candidates)[1] if candidates else None
    if sys.platform == "darwin":
        for directory in (Path("/Applications"), Path.home() / "Applications"):
            for relative in ("ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
                             "Codex.app/Contents/Resources/codex"):
                if executable := shutil.which(str(directory / relative)):
                    return executable
    return None


def rate_limit_windows(result):
    """Select the standard Codex bucket and identify windows by duration."""
    buckets = result.get("rateLimitsByLimitId")
    limits = buckets.get("codex") if isinstance(buckets, dict) else None
    if not isinstance(limits, dict):
        limits = result.get("rateLimits")
    if not isinstance(limits, dict):
        raise SyncError(tr("Codex 返回的额度数据格式无法识别"))
    if limits.get("limitId") not in (None, "codex"):
        return {}
    windows = {}
    for name in ("primary", "secondary"):
        window = limits.get(name)
        if not isinstance(window, dict):
            continue
        duration, used = window.get("windowDurationMins"), window.get("usedPercent")
        if duration not in (FIVE_HOURS, ONE_WEEK) or type(used) not in (int, float) or not 0 <= used:
            continue
        resets = window.get("resetsAt")
        try:
            reset_time = datetime.fromtimestamp(resets).astimezone() if type(resets) is int else None
        except (OSError, OverflowError, ValueError):
            reset_time = None
        windows[duration] = (max(0, 100 - used), reset_time)
    return windows


def format_window(window, *, multiline=False):
    if window is None:
        return tr("暂无数据")
    remaining, resets = window
    value = f"{remaining:g}%"
    if resets is None:
        return value
    timestamp = resets.strftime("%Y-%m-%d %H:%M") if multiline else resets.isoformat(sep=" ", timespec="minutes")
    reset = tr("重置于 {time}", time=timestamp)
    return f"{value}\n{reset}" if multiline else f"{value} ({reset})"


class AppServer:
    def __init__(self, process):
        self.process = process
        self.deadline = time.monotonic() + QUERY_TIMEOUT
        self.replies = Queue()
        self.request_id = 0
        # Separate ownership so closing the child does not wait on a blocked
        # buffered read if a launcher left its stdout open in a child process.
        stdout = os.fdopen(os.dup(process.stdout.fileno()), "rb")
        process.stdout.close()
        self.reader = Thread(target=self.read_replies, args=(stdout,), daemon=True)
        self.reader.start()

    def read_replies(self, stdout):
        try:
            with stdout:
                while line := stdout.readline(MAX_REPLY_BYTES + 1):
                    if len(line) > MAX_REPLY_BYTES:
                        break
                    self.replies.put(json.loads(line))
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            self.replies.put(None)

    def send(self, message):
        self.process.stdin.write((json.dumps(message) + "\n").encode("ascii"))
        self.process.stdin.flush()

    def request(self, method, params=None):
        self.request_id += 1
        message = {"id": self.request_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise Empty
            reply = self.replies.get(timeout=remaining)
            if not isinstance(reply, dict):
                raise SyncError(tr("无法与 Codex app-server 通信，请检查 Codex CLI 版本"))
            if "method" in reply:
                if "id" in reply:
                    self.send({"id": reply["id"], "error": {"code": -32601, "message": "Unsupported request"}})
                    if reply["method"] == "account/chatgptAuthTokens/refresh":
                        raise SyncError(tr("访问令牌已失效，请在 Codex 更新登录后同步 Profile"))
                continue
            if reply.get("id") != self.request_id:
                continue
            result = reply.get("result")
            if isinstance(result, dict):
                return result
            error = reply.get("error")
            message = str(error.get("message", "")) if isinstance(error, dict) else ""
            code = error.get("code") if isinstance(error, dict) else None
            if code == 401 or "401 Unauthorized" in message or "unauthorized" in message.casefold():
                raise SyncError(tr("访问令牌已失效，请在 Codex 更新登录后同步 Profile"))
            if method != "account/rateLimits/read":
                raise SyncError(tr("Codex app-server 无法接受此 Profile 的登录凭据，请检查 Codex CLI 版本和 Profile"))
            raise SyncError(tr("Codex 未能返回额度，请检查账号权限或网络连接"))


def read_quota(executable: str, auth: Auth):
    access_token = auth.data["tokens"].get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise SyncError(tr("此 Profile 缺少访问令牌"))
    # The child receives only the access token over stdio. An empty home gives
    # it no managed credentials, keyring settings, or existing sessions to use.
    try:
        with TemporaryDirectory(prefix="codex-profile-quota-") as home:
            env = os.environ.copy()
            for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "RUST_LOG"):
                env.pop(name, None)
            env.update(CODEX_HOME=home, CODEX_SQLITE_HOME=home)
            command = [executable, "app-server", "--listen", "stdio://",
                       "-c", "chatgpt_base_url=https://chatgpt.com/backend-api",
                       "-c", "cli_auth_credentials_store=file"]
            with start_app_server(command, home, env) as process:
                server = AppServer(process)
                try:
                    server.request("initialize", {
                        "clientInfo": {"name": "codex_profile_sync", "version": "1"},
                        "capabilities": {"experimentalApi": True},
                    })
                    server.send({"method": "initialized"})
                    login = server.request("account/login/start", {
                        "type": "chatgptAuthTokens",
                        "accessToken": access_token,
                        "chatgptAccountId": auth.account_id,
                    })
                    if login.get("type") != "chatgptAuthTokens":
                        raise SyncError(tr("无法与 Codex app-server 通信，请检查 Codex CLI 版本"))
                    return rate_limit_windows(server.request("account/rateLimits/read"))
                finally:
                    process.stdin.close()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    server.reader.join(timeout=2)
    except Empty:
        raise SyncError(tr("查询 Codex 额度超时")) from None
    except OSError:
        raise SyncError(tr("无法与 Codex app-server 通信，请检查 Codex CLI 版本")) from None


def start_app_server(command, home, env):
    options = dict(cwd=home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL)
    if sys.platform != "win32":
        return subprocess.Popen(command, **options)
    options["creationflags"] = subprocess.CREATE_NO_WINDOW
    if not getattr(sys, "frozen", False):
        return subprocess.Popen(command, **options)
    # The PyInstaller bootloader's DLL directory should not be inherited by Codex.
    import ctypes
    set_dll_directory = ctypes.windll.kernel32.SetDllDirectoryW
    set_dll_directory(None)
    try:
        return subprocess.Popen(command, **options)
    finally:
        set_dll_directory(sys._MEIPASS)
