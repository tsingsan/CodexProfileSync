"""Terminal interface for Codex Profile Sync."""
from __future__ import annotations

import argparse
import locale
import sys

from core import Store, SyncError, operation_error
from i18n import resolve_language, set_language, tr
from settings import Settings
from ssh_storage import check_ssh_dependency
from updater import available_update, install_update, update_log
from version import VERSION


def list_profiles(store, with_quota):
    profiles, invalid = store.scan()
    local, issue = store.local_auth()
    if issue:
        print(issue, file=sys.stderr)
    for entry in invalid:
        print(tr("跳过 {name}：{reason}", name=repr(entry["name"]), reason=entry["reason"]), file=sys.stderr)
    if not profiles:
        print(tr("没有可用的 Profile"))
        return 0
    executable, quota_error = None, ""
    if with_quota:
        from quota import FIVE_HOURS, ONE_WEEK, codex_executable, format_window, read_quota
        try:
            executable = codex_executable()
        except SyncError as error:
            quota_error = str(error)
            print(quota_error, file=sys.stderr)
    failed = bool(quota_error)
    for path, auth in profiles:
        mark = "*" if local and local.account_id == auth.account_id else " "
        label = f"{mark} {path.name!r}"
        if executable:
            try:
                windows = read_quota(executable, auth)
                label += "  " + tr("5 小时剩余 {short} · 1 周剩余 {weekly}",
                                    short=format_window(windows.get(FIVE_HOURS)),
                                    weekly=format_window(windows.get(ONE_WEEK)))
            except SyncError as error:
                label += "  " + tr("额度查询失败：{error}", error=error)
                failed = True
        print(label, flush=True)
    return int(failed)


def switch_profile(store, name):
    profiles, _ = store.scan()
    matches = [path.name for path, _ in profiles if path.name == name]
    if not matches:
        matches = [path.name for path, _ in profiles if path.stem == name]
    if not matches:
        raise SyncError(tr("未找到可用的 Profile {name}，请先运行 list", name=repr(name)))
    if len(matches) != 1:
        raise SyncError(tr("有多个同名 Profile，请使用 list 显示的完整文件名"))
    print(store.switch(matches[0]))
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv == ["--check-ssh-dependency"]:
        return check_ssh_dependency()
    parser = argparse.ArgumentParser(prog="codex-profile-sync", description="Manage Codex profiles.")
    parser.add_argument("--version", action="version", version=VERSION)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="List profiles. * marks the active account.")
    listing.add_argument("--quota", action="store_true", help="Show remaining 5-hour and weekly quota.")
    switch = commands.add_parser("switch", help="Switch to a profile after quitting Codex.")
    switch.add_argument("profile", help="Profile name or exact filename from list.")
    update = commands.add_parser("update", help="Check GitHub and install an available update.")
    update.add_argument("--check", action="store_true", help="Check the version without downloading.")
    args = parser.parse_args(argv)

    system_language = locale.getlocale()[0] or "en"
    set_language(resolve_language("system", system_language))
    try:
        settings = Settings.load()
        set_language(resolve_language(settings.language, system_language))
        if args.command == "update":
            tag = available_update()
            if tag is None:
                print(tr("已是最新版本（{version}）", version=VERSION))
                return 0
            print(tr("发现新版本 {tag}（当前 {version}）", tag=tag, version=VERSION), flush=True)
            if not args.check:
                if install_update(tag, "cli"):
                    print(tr("下载已验证，程序退出后安装。若未完成，请查看 {path}", path=update_log()))
                else:
                    print(tr("更新已安装"))
            return 0
        if not settings.sync_dir:
            raise SyncError(tr("请先在 Codex Profile Sync 的设置中选择 Profile 同步目录"))
        store = Store(settings.sync_dir, settings.codex_root, settings.sync_smb_id)
        if args.command == "list":
            return list_profiles(store, args.quota)
        return switch_profile(store, args.profile)
    except (SyncError, OSError) as error:
        print(operation_error(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
