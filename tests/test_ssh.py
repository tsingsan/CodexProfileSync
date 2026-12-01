"""Real loopback SSH/SFTP integration, with disposable keys and synthetic auth only."""
import errno
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import patch

import paramiko

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import DirectoryLock, Store, SyncError, atomic_write
from ssh_storage import SSHTarget
from test_core import auth


class PublicKeyServer(paramiko.ServerInterface):
    def __init__(self, public_key):
        self.public_key = public_key

    def check_auth_publickey(self, username, key):
        return (paramiko.AUTH_SUCCESSFUL if username == "test" and key == self.public_key
                else paramiko.AUTH_FAILED)

    def get_allowed_auths(self, username):
        return "publickey"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


class SandboxSFTP(paramiko.SFTPServerInterface):
    def __init__(self, server, root, options):
        super().__init__(server)
        self.root, self.options = root, options

    def local(self, path):
        parts = PurePosixPath(path).parts
        if ".." in parts:
            raise PermissionError(errno.EACCES, "outside sandbox")
        return self.root.joinpath(*parts[1:])

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(self.local(path).stat())
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def lstat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(self.local(path).lstat())
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def list_folder(self, path):
        try:
            entries = []
            for item in self.local(path).iterdir():
                attrs = paramiko.SFTPAttributes.from_stat(item.lstat())
                attrs.filename = item.name
                entries.append(attrs)
            return entries
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def open(self, path, flags, attr):
        try:
            fd = os.open(self.local(path), flags | getattr(os, "O_BINARY", 0), 0o600)
            mode = "wb" if flags & os.O_WRONLY else "rb"
            stream = os.fdopen(fd, mode)
            handle = paramiko.SFTPHandle(flags)
            handle.readfile = handle.writefile = stream
            return handle
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def chattr(self, path, attr):
        try:
            paramiko.SFTPServer.set_file_attr(str(self.local(path)), attr)
            return paramiko.SFTP_OK
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def mkdir(self, path, attr):
        try:
            self.local(path).mkdir(mode=attr.st_mode or 0o700)
            return paramiko.SFTP_OK
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def rmdir(self, path):
        try:
            self.local(path).rmdir()
            return paramiko.SFTP_OK
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def remove(self, path):
        try:
            self.local(path).unlink()
            return paramiko.SFTP_OK
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def posix_rename(self, oldpath, newpath):
        if self.options.get("rename_unsupported"):
            return paramiko.SFTP_OP_UNSUPPORTED
        try:
            os.replace(self.local(oldpath), self.local(newpath))
            return paramiko.SFTP_OK
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)


class SSHTargetTests(unittest.TestCase):
    def test_target_forms(self):
        self.assertEqual(SSHTarget.parse("ssh://user@host:2222/数据/profiles"),
                         SSHTarget("host", "user", 2222, "/数据/profiles"))
        self.assertEqual(SSHTarget.parse("sftp://[::1]/a%20b").directory, "/a b")
        self.assertIsNone(SSHTarget.parse("ssh://alias/profiles").user)

    def test_invalid_urls(self):
        for url in ("ssh://host", "ssh:///profiles", "ssh://u:password@host/profiles",
                    "ssh://host:0/a", "ssh://host:65536/a", "ssh://host:bad/a",
                    "ssh://host/a?x=y", "ssh://host/a#x", "ssh://host/a/../b",
                    "ssh://host/a/%2e%2e/b", "ssh://host/a%00b", "ssh://host/a%5Cb",
                    "ssh://host/\na", "ssh://host//profiles", "smb://host/a"):
            with self.subTest(url=url), self.assertRaises(SyncError):
                SSHTarget.parse(url)


class SFTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host_key = paramiko.RSAKey.generate(2048)
        cls.user_key = paramiko.RSAKey.generate(2048)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Paramiko expands "~" anywhere in IdentityFile. Resolve Windows 8.3
        # aliases such as RUNNER~1 before writing the temporary SSH config.
        self.base = Path(self.temp.name).resolve()
        self.server_root = self.base / "server"
        self.profiles = self.server_root / "profiles"
        self.profiles.mkdir(parents=True)
        self.root = self.base / "codex"
        self.root.mkdir()
        self.local = self.root / "auth.json"
        self.profile = self.profiles / "工作账号.json"
        self.old = auth(stamp="2026-11-08T09:00:00Z")
        self.new = auth(token="new-test-token")
        self.options = {}
        self.transports = []
        self.stopped = threading.Event()
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(10)
        self.listener.settimeout(0.1)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        ssh = self.base / ".ssh"
        ssh.mkdir()
        keyfile = ssh / "test-key"
        self.user_key.write_private_key_file(str(keyfile))
        (ssh / "config").write_text(
            f'Host sync-test\n HostName 127.0.0.1\n User test\n Port {self.port}\n'
            f' IdentityFile "{keyfile.as_posix()}"\n IdentitiesOnly yes\n', encoding="utf-8")
        self.known_hosts = ssh / "known_hosts"
        self.known_hosts.write_text(
            f"[127.0.0.1]:{self.port} {self.host_key.get_name()} {self.host_key.get_base64()}\n")
        self.home = patch("ssh_storage.Path.home", return_value=self.base)
        self.home.start()
        self.addCleanup(self.home.stop)
        # Paramiko resolves the local FQDN while expanding SSH config tokens,
        # even when the test only connects to a numeric loopback address.
        local_fqdn = patch("paramiko.config.socket.getfqdn", return_value="runner.example")
        local_fqdn.start()
        self.addCleanup(local_fqdn.stop)
        self.store = Store("ssh://sync-test/profiles", str(self.root))

    def serve(self):
        while not self.stopped.is_set():
            try:
                sock, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            transport = paramiko.Transport(sock)
            self.transports.append(transport)
            transport.add_server_key(self.host_key)
            transport.set_subsystem_handler("sftp", paramiko.SFTPServer, SandboxSFTP,
                                            root=self.server_root, options=self.options)
            try:
                transport.start_server(server=PublicKeyServer(self.user_key))
            except (paramiko.SSHException, EOFError, OSError):
                transport.close()

    def stop_server(self):
        self.stopped.set()
        self.listener.close()
        for transport in self.transports:
            transport.close()
        self.thread.join(timeout=5)

    def assert_unlocked(self):
        for path in (self.profiles, self.root):
            self.assertFalse((path / ".codex-profile-sync.lock").exists())
        self.assertEqual(list(self.profiles.glob(".codex-sync-*.tmp")), [])
        self.assertIsNone(self.store.remote.sftp)

    def test_add_scan_and_switch_over_ssh_alias(self):
        self.store.add("工作账号", self.new)
        self.assertEqual(self.profile.read_bytes(), self.new)
        snapshot = self.store.snapshot()
        self.assertEqual(snapshot["profiles"][0]["filename"], self.profile.name)
        self.store.switch(self.profile.name)
        self.assertEqual(self.local.read_bytes(), self.new)
        self.assert_unlocked()

    def test_upload_then_download_and_reconnect(self):
        self.local.write_bytes(self.new)
        self.profile.write_bytes(self.old)
        self.store.sync()
        self.assertEqual(self.profile.read_bytes(), self.new)
        newer = auth(stamp="2026-11-08T11:00:00Z", token="remote-new")
        self.profile.write_bytes(newer)
        self.store.sync()
        self.assertEqual(self.local.read_bytes(), newer)
        self.assert_unlocked()

    def test_switch_saves_outgoing_account(self):
        self.local.write_bytes(self.new)
        self.profile.write_bytes(self.old)
        other = self.profiles / "Other.json"
        other.write_bytes(auth("b"))
        self.store.switch(other.name)
        self.assertEqual(self.profile.read_bytes(), self.new)
        self.assertEqual(self.local.read_bytes(), other.read_bytes())
        self.assert_unlocked()

    def test_conflict_prevents_switch_and_releases_locks(self):
        self.local.write_bytes(self.new)
        conflicting = auth(token="different-test-token")
        self.profile.write_bytes(conflicting)
        (self.profiles / "Other.json").write_bytes(auth("b"))
        with self.assertRaisesRegex(SyncError, "时间相同"):
            self.store.switch("Other.json")
        self.assertEqual(self.local.read_bytes(), self.new)
        self.assertEqual(self.profile.read_bytes(), conflicting)
        self.assert_unlocked()

    def test_add_collision_is_case_insensitive(self):
        self.store.add("Work", self.new)
        with self.assertRaisesRegex(SyncError, "同名"):
            self.store.add("work", self.old)
        self.assertEqual((self.profiles / "Work.json").read_bytes(), self.new)
        self.assert_unlocked()

    def test_unsupported_atomic_rename_preserves_existing_file(self):
        self.options["rename_unsupported"] = True
        self.local.write_bytes(self.new)
        self.profile.write_bytes(self.old)
        with self.assertRaisesRegex(SyncError, "原子替换失败"):
            self.store.sync()
        self.assertEqual(self.profile.read_bytes(), self.old)
        self.assertEqual(self.local.read_bytes(), self.new)
        self.assert_unlocked()

    def test_concurrent_change_before_remote_commit_is_preserved(self):
        self.profile.write_bytes(self.old)
        original = paramiko.SFTPFile.flush
        changed = auth(token="concurrent-writer")

        def change_during_write(stream):
            result = original(stream)
            self.profile.write_bytes(changed)
            return result

        with self.store.connected():
            with patch.object(paramiko.SFTPFile, "flush", change_during_write):
                with self.assertRaisesRegex(SyncError, "文件变化"):
                    atomic_write(self.store.directory / self.profile.name, self.new, self.old)
        self.assertEqual(self.profile.read_bytes(), changed)
        self.assert_unlocked()

    def test_unknown_host_rejected_before_credentials_change(self):
        self.known_hosts.unlink()
        self.local.write_bytes(self.new)
        with self.assertRaisesRegex(SyncError, "尚未信任"):
            self.store.sync()
        self.assertEqual(self.local.read_bytes(), self.new)
        self.assert_unlocked()

    def test_changed_host_key_rejected(self):
        self.known_hosts.write_text(
            f"[127.0.0.1]:{self.port} {self.user_key.get_name()} {self.user_key.get_base64()}\n")
        with self.assertRaisesRegex(SyncError, "指纹.*不一致"):
            self.store.snapshot()
        self.assert_unlocked()

    def test_wrong_username_rejected(self):
        self.store = Store("ssh://wrong@sync-test/profiles", str(self.root))
        with self.assertRaisesRegex(SyncError, "认证失败"):
            self.store.snapshot()
        self.assert_unlocked()

    def test_existing_remote_lock_is_not_stolen(self):
        lock = self.profiles / ".codex-profile-sync.lock"
        lock.mkdir()
        with patch("core.time.monotonic", side_effect=[0, 4]):
            with self.assertRaisesRegex(SyncError, "其他同步程序"):
                self.store.sync()
        self.assertTrue(lock.is_dir())
        self.assertFalse((self.root / ".codex-profile-sync.lock").exists())
        self.assertIsNone(self.store.remote.sftp)

    def test_missing_directory_does_not_change_local(self):
        self.profiles.rmdir()
        self.local.write_bytes(self.new)
        with self.assertRaisesRegex(SyncError, "SSH 远端同步目录不存在") as caught:
            self.store.sync()
        self.assertIn("/profiles", str(caught.exception))
        self.assertIn("SSH 已连接", str(caught.exception))
        self.assertEqual(self.local.read_bytes(), self.new)

    def test_missing_local_root_is_identified_with_ssh_store(self):
        self.root.rmdir()
        with self.assertRaisesRegex(SyncError, "本机 Codex 根目录不存在") as caught:
            self.store.check_directories()
        self.assertIn(str(self.root), str(caught.exception))
        self.assertNotIn("SSH 已连接", str(caught.exception))
        self.assert_unlocked()

    def test_remote_directory_permission_is_identified(self):
        self.local.write_bytes(self.new)
        with patch.object(paramiko.SFTPClient, "stat", side_effect=PermissionError(13, "denied")):
            with self.assertRaisesRegex(SyncError, "SSH 远端同步目录没有访问权限") as caught:
                self.store.sync()
        self.assertIn("/profiles", str(caught.exception))
        self.assertEqual(self.local.read_bytes(), self.new)
        self.assert_unlocked()

    def test_network_timeout_closes_session_and_preserves_local(self):
        self.local.write_bytes(self.old)
        self.profile.write_bytes(self.new)
        with patch.object(paramiko.SFTPClient, "listdir", side_effect=socket.timeout):
            with self.assertRaisesRegex(SyncError, "超时"):
                self.store.sync()
        self.assertEqual(self.local.read_bytes(), self.old)
        self.assert_unlocked()
        self.store.sync()
        self.assertEqual(self.local.read_bytes(), self.new)

    def test_symlink_profile_is_rejected(self):
        self.profile.write_bytes(self.new)
        self.local.write_bytes(self.old)
        original = paramiko.SFTPClient.lstat

        def symlink_stat(sftp, path):
            result = original(sftp, path)
            if path.endswith(self.profile.name):
                result.st_mode = 0o120777
            return result

        with patch.object(paramiko.SFTPClient, "lstat", symlink_stat):
            snapshot = self.store.snapshot()
            self.assertEqual(snapshot["invalid"], [self.profile.stem])
            self.assertIn("符号链接", snapshot["invalid_details"][0]["reason"])
            with self.assertRaisesRegex(SyncError, "符号链接"):
                self.store.switch(self.profile.name)
        self.assertEqual(self.local.read_bytes(), self.old)
        self.assert_unlocked()


if __name__ == "__main__":
    unittest.main()
