"""SFTP paths used by the synchronization engine; no shell commands or tokens logged."""
from __future__ import annotations

import errno
import getpass
import socket
import stat
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from core import SyncError, current_bytes
from i18n import tr

SSH_TIMEOUT = 15


def load_paramiko():
    try:
        import paramiko
    except (ImportError, OSError):
        message = ("此安装包无法加载 SSH 组件，请换用修复后的安装包"
                   if getattr(sys, "frozen", False)
                   else "缺少 SSH 依赖，请安装 requirements.txt 中的 paramiko 后重试")
        raise SyncError(tr(message)) from None
    return paramiko


def check_ssh_dependency():
    try:
        load_paramiko()
    except SyncError as error:
        if sys.stderr is not None:
            print(f"{error}\n{error.__context__}", file=sys.stderr)
        return 1
    return 0


def is_ssh_path(value: str) -> bool:
    return value.lower().startswith(("ssh://", "sftp://"))


@dataclass(frozen=True)
class SSHTarget:
    host: str
    user: str | None
    port: int | None
    directory: str

    @classmethod
    def parse(cls, value: str):
        try:
            if any(ord(c) < 32 or ord(c) == 127 for c in value):
                raise ValueError()
            url = urlsplit(value)
            host, port = url.hostname, url.port
            directory = unquote(url.path, errors="strict")
            user = unquote(url.username, errors="strict") if url.username is not None else None
            if (url.scheme.lower() not in ("ssh", "sftp") or not host
                    or url.password is not None or url.query or url.fragment
                    or (port is not None and not 1 <= port <= 65535)
                    or not directory.startswith("/") or directory.startswith("//")
                    or "\\" in directory or ".." in PurePosixPath(directory).parts
                    or any(ord(c) < 32 or ord(c) == 127 for c in directory + (user or ""))
                    or (user is not None and not user)):
                raise ValueError()
            return cls(host, user, port, str(PurePosixPath(directory)))
        except (ValueError, UnicodeError):
            raise SyncError(tr("SSH 目录格式应为 ssh://用户@主机:端口/绝对目录（用户和端口可省略）；不能包含密码、查询参数或 ..")) from None


class KnownHostRequired:
    def missing_host_key(self, client, hostname, key):
        raise SyncError(tr("SSH 主机尚未信任。请先用系统 ssh 连接该主机，核对指纹并写入 ~/.ssh/known_hosts 后重试"))


class SFTPStorage:
    def __init__(self, url: str):
        self.target = SSHTarget.parse(url)
        self.directory = RemotePath(self, PurePosixPath(self.target.directory))
        self.sftp = None

    @contextmanager
    def connected(self):
        if self.sftp is not None:
            yield
            return
        paramiko = load_paramiko()
        client = paramiko.SSHClient()
        try:
            config = {}
            config_path = Path.home() / ".ssh/config"
            if config_path.exists():
                with config_path.open(encoding="utf-8") as stream:
                    config = paramiko.SSHConfig.from_file(stream).lookup(self.target.host)
            if any(config.get(key) not in (None, "none") for key in ("proxycommand", "proxyjump", "hostkeyalias")):
                raise SyncError(tr("暂不支持 SSH 配置中的 ProxyCommand、ProxyJump 或 HostKeyAlias，请使用可直接连接的主机"))
            hostname = config.get("hostname", self.target.host)
            username = self.target.user or config.get("user", getpass.getuser())
            port = self.target.port or int(config.get("port", 22))
            if not 1 <= port <= 65535:
                raise ValueError()
            known_hosts = config.get("userknownhostsfile")
            if known_hosts:
                # OpenSSH allows whitespace-separated quoted paths.
                import shlex
                host_files = shlex.split(known_hosts, posix=True)
            else:
                host_files = [str(Path.home() / ".ssh/known_hosts")]
            for filename in host_files:
                path = Path(filename).expanduser()
                if path.is_file():
                    client.load_system_host_keys(str(path))
            client.set_missing_host_key_policy(KnownHostRequired())
            identities_only = config.get("identitiesonly", "no").lower() == "yes"
            keys = [str(Path(p).expanduser()) for p in config.get("identityfile", []) if p.lower() != "none"]
            client.connect(hostname, port=port, username=username, key_filename=keys or None,
                           allow_agent=not identities_only, look_for_keys=not identities_only,
                           timeout=SSH_TIMEOUT, banner_timeout=SSH_TIMEOUT,
                           auth_timeout=SSH_TIMEOUT, channel_timeout=SSH_TIMEOUT)
            client.get_transport().set_keepalive(10)
            self.sftp = client.open_sftp()
            self.sftp.get_channel().settimeout(SSH_TIMEOUT)
            yield
        except SyncError:
            raise
        except paramiko.BadHostKeyException:
            raise SyncError(tr("SSH 主机指纹与 known_hosts 不一致，请核对服务器身份后再连接")) from None
        except (paramiko.AuthenticationException, paramiko.PasswordRequiredException):
            raise SyncError(tr("SSH 密钥认证失败。请检查用户名、IdentityFile 或 ssh-agent；加密私钥需先加载到 agent")) from None
        except (socket.timeout, TimeoutError):
            raise SyncError(tr("SSH/SFTP 操作超时，请检查网络；后续定时同步会重试")) from None
        except paramiko.SSHException:
            raise SyncError(tr("SSH/SFTP 连接或密钥认证失败，请检查主机、端口、用户名、密钥及服务器 SFTP 服务")) from None
        except (ValueError, UnicodeError):
            raise SyncError(tr("SSH 配置格式无效，请检查 ~/.ssh/config 和 known_hosts")) from None
        except OSError as error:
            raise SyncError(tr("SSH/SFTP 文件或连接访问失败（系统错误 {code}），请检查远端目录、权限和网络",
                               code=error.errno)) from None
        except EOFError:
            raise SyncError(tr("SSH/SFTP 连接已断开，下次操作将重新连接")) from None
        finally:
            try:
                if self.sftp is not None:
                    self.sftp.close()
            finally:
                self.sftp = None
                client.close()


@dataclass(frozen=True)
class RemotePath:
    storage: SFTPStorage
    path: PurePosixPath

    def __str__(self):
        return str(self.path)

    def __truediv__(self, name):
        return RemotePath(self.storage, self.path / name)

    @property
    def name(self):
        return self.path.name

    @property
    def stem(self):
        return self.path.stem

    @property
    def suffix(self):
        return self.path.suffix

    @property
    def parent(self):
        return RemotePath(self.storage, self.path.parent)

    def is_dir(self):
        try:
            return stat.S_ISDIR(self.storage.sftp.stat(str(self)).st_mode)
        except FileNotFoundError:
            return False

    def is_symlink(self):
        try:
            return stat.S_ISLNK(self.storage.sftp.lstat(str(self)).st_mode)
        except FileNotFoundError:
            return False

    def iterdir(self):
        for name in self.storage.sftp.listdir(str(self)):
            if name in (".", "..") or "/" in name or "\\" in name:
                continue
            yield self / name

    def open(self, mode):
        return self.storage.sftp.open(str(self), mode)

    def mkdir(self, mode=0o700):
        try:
            self.storage.sftp.mkdir(str(self), mode)
        except OSError as error:
            # SFTP v3 servers often return generic FAILURE for an existing directory.
            try:
                self.storage.sftp.lstat(str(self))
            except FileNotFoundError:
                raise error
            raise FileExistsError(errno.EEXIST, "remote path exists") from None

    def rmdir(self):
        self.storage.sftp.rmdir(str(self))

    def unlink(self, missing_ok=False):
        try:
            self.storage.sftp.remove(str(self))
        except FileNotFoundError:
            if not missing_ok:
                raise

    def write_text(self, text, encoding="utf-8"):
        with self.open("wx") as stream:
            self.storage.sftp.chmod(str(self), 0o600)
            stream.write(text.encode(encoding))

    def atomic_write(self, content: bytes, expected: bytes | None):
        if current_bytes(self) != expected:
            raise SyncError(tr("文件已被其他程序修改，请重新操作"))
        temporary = self.parent / f".codex-sync-{uuid.uuid4().hex}.tmp"
        created = False
        try:
            with temporary.open("wx") as stream:
                created = True
                self.storage.sftp.chmod(str(temporary), 0o600)
                stream.write(content)
                stream.flush()
            if current_bytes(self) != expected:
                raise SyncError(tr("写入前检测到文件变化，请重新操作"))
            try:
                self.storage.sftp.posix_rename(str(temporary), str(self))
            except OSError:
                raise SyncError(tr("SFTP 原子替换失败，服务器需支持 posix-rename@openssh.com；请检查权限与网络后重试")) from None
        finally:
            if created:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
