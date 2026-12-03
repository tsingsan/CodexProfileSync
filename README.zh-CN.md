# Codex Profile Sync

[English](README.md) · 简体中文

Windows / macOS 多账号凭据同步托盘程序。使用 Python 3.12 与 PySide6。

## Windows 使用

从 [GitHub Releases](https://github.com/tsingsan/CodexProfileSync/releases/latest) 下载 `CodexProfileSync-windows-x64.exe`。每个下载包都附有对应的 SHA-256 校验文件，Windows EXE 未签名。

双击 `CodexProfileSync.exe`。首次启动设置两个已存在且可写的目录。

- Profile 同步目录可以是本地文件夹、`\\server\share\CodexProfiles` 这样的 SMB UNC 路径，或 `ssh://user@host:22/absolute/path/CodexProfiles` 这样的 SSH 远端目录。
- Codex 根目录默认读取 `CODEX_HOME`，未设置时使用用户目录下的 `.codex`。程序操作该目录的 `auth.json`。
- 默认勾选登录系统后自动启动，保存设置时生效。之后可在设置中关闭。
- 界面默认跟随系统语言，其他语言使用英文。可在「设置 → 界面语言」选择简体中文或 English，保存后立即切换。

点击「添加 Profile」，输入名称和完整 auth.json 文本，保存为同步目录中的 `名称.json`。同名文件会被拒绝，名称大小写视为相同。添加成功后可选中一行点击「切换到选中账号」，也可双击一行，或通过托盘右键菜单选择 Profile。

关闭窗口会驻留系统托盘。从托盘菜单可打开界面、切换账号、立即同步、设置或退出。开机启动使用 `--tray` 参数，已有配置时隐藏主窗口。系统托盘不可用时显示主窗口，关闭窗口会退出。程序每台设备运行一个实例。

请先把 EXE 放到准备长期使用的位置，再保存开机启动设置。移动 EXE 后，重新保存设置以更新启动路径。

点击「刷新额度」可查看各 Profile 的 5 小时及 1 周剩余百分比和本地重置时间。查询使用官方 Codex 程序，只读取额度，不会刷新登录凭据。

## 命令行

CLI 与桌面应用共用设置和 Profile。首次使用前，请先在桌面应用的「设置」中选择 Profile 同步目录。

```sh
codex-profile-sync list
codex-profile-sync list --quota
codex-profile-sync switch "Work"
```

`list` 列出可用的 Profile 文件名，`*` 表示与本机当前账号匹配。`switch` 接受 Profile 名称或 `list` 显示的完整文件名。切换前请完全退出 Codex，切换后再打开。

`list --quota` 和「刷新额度」会在 `PATH` 和常见桌面安装位置查找官方 Codex 程序。自定义安装可将 `CODEX_CLI_PATH` 设为程序的完整路径。`list --quota` 通过 [Codex App Server](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt) 显示每个 Profile 的 5 小时和 1 周剩余百分比及重置时间。若令牌被拒绝，请在 Codex 中更新登录后同步 Profile。单个 Profile 查询失败时仍会列出其他 Profile，并返回非零退出码。

Windows 下载 `codex-profile-sync-windows-x64.exe` 后，可在 PowerShell 中运行 `.\codex-profile-sync-windows-x64.exe list`。macOS ZIP 内附 `codex-profile-sync`，在解压后的目录运行 `./codex-profile-sync list`。从源码运行时，安装依赖后执行 `python cli.py list`。

## 检查更新

在桌面版点击「检查更新」，或在终端运行 `codex-profile-sync update`。程序会从 GitHub Releases 下载对应安装包，验证 SHA-256 后原地替换。`codex-profile-sync update --check` 只检查版本。桌面版和 CLI 分别更新。自动安装需要使用打包版，且你的账号需要有安装目录的写入权限。

## 同步规则

启动时和每 5 分钟自动同步一次，另有「立即同步」按钮。列表每 30 秒刷新一次，以发现其他设备添加的 Profile。

同步结果会区分「已更新本机 auth.json」「只更新了同步目录」和「本机凭据已与同步目录一致」。本机文件已是最新时，如果 Codex 仍提示登录过期，请完全退出并重新打开 Codex，继续使用当前账号。

1. 读取此设备 Codex 根目录中的 `auth.json`。
2. 用 `tokens.account_id` 查找同步目录中所有匹配的 Profile。
3. 比较顶层 `last_refresh`，使用带时区的 ISO 8601 时间，例如 `2026-11-08T10:00:00Z`。
4. 将最新文件的完整原始内容复制到较旧的本地文件及所有匹配 Profile。
5. 没有匹配 ID、本地文件缺失或本地没有有效 ID 时跳过。自动同步不会选择另一个账号，也不会自动创建 Profile。

切换账号前会先同步当前账号，保存已经刷新的凭据，然后把选中的 Profile 完整复制到 Codex 根目录的 `auth.json`。当前账号以 account_id 判断，同一账号有多个 Profile 时可能同时标记为当前账号。

### 切换后显示「没有项目」

已确认桌面版 26.1103 会按账号保存项目状态：切换后，旧账号的 `local-projects` 会被放进 `.codex-global-state.json` 的 `electron-account-renderer-state-v1.inactive`，新账号可能没有项目列表，即使 `state_5.sqlite` 中的项目仍在。

新版切换流程会把此设备上已有的本机项目元数据补入目标账号快照，保留目标账号已有的项目名称、顺序和账号设置。首次使用新版时，从 Codex 菜单完全退出 Codex（仅关闭窗口可能仍在后台运行），打开同步工具并点击「恢复本机项目」，然后重新启动 Codex。恢复只读写本机，不要求 SSH/SMB 同步目录在线。以后也应先完全退出 Codex，再通过同步工具切换账号；检测到 Codex 或其 app-server 仍运行时会中止切换，避免缓存覆盖。

修复只合并本机项目、顺序、文件夹标签、本机项目迁移映射和本地聊天与项目的关联元数据，不复制账号身份缓存、云端项目、聊天内容、置顶项、远程主机选择或凭据。当前账号已有条目优先。恢复不会修改 `auth.json`，也不会直接修改项目 SQLite 数据库。

每次更改项目状态前，会在 Codex 根目录的 `.codex-profile-sync-backups/` 保存一份完整原始状态文件；不上传到 Profile 同步目录。备份包含桌面应用状态，请按个人数据保管。该格式属于桌面版内部实现，目前仅支持观察到的 v1 格式；无法识别的格式、超过 4 MB 的状态、备份失败或检测到并发修改时会停止并保留原文件。

有效账号需要 `tokens.account_id`。缺少 `last_refresh` 的文件可以导入及选择，但其匹配账号无法自动比较新旧。时间格式错误的文件会被视为无效。最新时间相同且 JSON 内容不同会提示冲突并跳过，同步冲突也会阻止切换以保留当前凭据。可在确认后直接修正目录中的 JSON，再刷新或同步。

## SMB 与文件一致性

Windows 先在资源管理器中连接共享目录并完成身份验证。macOS 先在 Finder 中通过「前往 → 连接服务器」挂载 SMB，然后选择 `/Volumes/共享名称/目录`。程序使用操作系统现有的 SMB 会话，不保存 SMB 密码，不自动挂载共享。网络目录断开时显示错误，后续自动同步会重试。

Mac 升级后，先在 Finder 连接原来的 NAS 共享，并在「Profile 同步目录」保存一次实际的挂载路径。以后重连同一服务器、共享和 SMB 用户时，即使挂载点从 `/Volumes/home` 变为 `/Volumes/home-1`，程序也会自动定位到同一个目录。重连后点「立即同步」，或等下一次自动同步。「Codex 根目录」仍应填写这台 Mac 上 Codex 实际使用的目录。

如果 NAS 经常在闲置后断开 SMB，可以把 Profile 同步目录改成该 NAS 的 SFTP 地址。每次同步会重新建立 SFTP 连接，Finder 无需一直挂载 NAS。

文件读写在单独的后台线程中串行执行，网络等待期间主界面可响应。SMB 请求的超时由操作系统决定，SSH 的连接、认证及单次 SFTP 读写超时为 15 秒。操作未结束时程序会等待，后续定时任务不叠加。

程序在同步目录和本地 Codex 根目录创建 `.codex-profile-sync.lock` 文件夹，协调多台设备上的本程序。凭据写入使用同目录临时文件和原子替换，并在替换前检查文件是否变化。本地/SMB 写入会刷盘；SFTP 会等待写入完成，但不保证远端磁盘 fsync。多文件更新中途失败后，下次运行重新比较最新时间，继续同步。

Codex 或其他工具不会遵守本程序的目录锁，检查与替换之间仍有极短的竞争窗口。建议避免在 Codex 正在登录或刷新凭据的瞬间手动切换账号。SMB 服务端也需要支持同目录原子重命名。

程序异常终止后可能遗留锁。确认使用该目录的所有设备均已停止同步，再删除对应目录中的 `.codex-profile-sync.lock` 文件夹。程序不会按锁的年龄自动抢占它。

Profile 按用户要求保存为明文 JSON，请使用受控的个人目录、SMB 共享权限或 SSH 账号目录权限。界面列表不展示 token，也不写入 token 日志。SSH 模式仅通过加密 SFTP 连接向用户指定的服务器读写凭据，不向其他网络服务上传内容。切换完成代表凭据文件已替换，运行中的 Codex 是否立即采用新账号取决于其自身重新读取凭据的行为。

## SSH 远端目录

在设置的「Profile 同步目录」直接填写以下任一种格式；「浏览」按钮只用于本地或已挂载目录。Codex 根目录始终是此设备上的路径。

```text
ssh://user@server:22/home/user/CodexProfiles
sftp://user@server:2222/home/user/CodexProfiles
ssh://my-server/home/user/CodexProfiles
ssh://user@[2001:db8::1]:22/home/user/CodexProfiles
```

目录须提前创建，使用服务器 SFTP 视角下的绝对路径。支持中文与空格；路径中的 `#`、`?` 等 URL 保留字符需分别编码为 `%23`、`%3F`。不支持相对路径、`..`、URL 内嵌密码或查询参数。

SSH 认证使用默认私钥、ssh-agent（包括 Windows OpenSSH agent），或当前用户 `~/.ssh/config` 中的配置。Windows 的 `~` 通常是 `%USERPROFILE%`。带口令的私钥请先通过系统 `ssh-add` 加载进 agent。程序不保存 SSH 密码，也不弹出密码或口令输入框。

例如在 `~/.ssh/config` 配置：

```sshconfig
Host my-server
    HostName server.example.com
    User my-user
    Port 2222
    IdentityFile ~/.ssh/id_ed25519
```

然后将同步目录设为 `ssh://my-server/home/my-user/CodexProfiles`。URL 中显式填写的用户和端口优先于配置。支持 `Host`、`HostName`、`User`、`Port`、`IdentityFile`、`IdentitiesOnly`、`UserKnownHostsFile`；不会启动系统 ssh，也不支持 `Include`、跳板机（`ProxyJump` / `ProxyCommand`）、`HostKeyAlias` 或所有 OpenSSH 选项。需要跳板机时请改用可直接连接的地址。`IdentitiesOnly yes` 仅使用显式配置的私钥文件，不查询 agent。

首次使用前，先在终端通过 `ssh my-server`（无别名时为 `ssh -p 端口 user@server`）核对服务器指纹，确认后存入 `~/.ssh/known_hosts`。程序拒绝未知或发生变化的主机指纹，不会自动信任主机。

远端需开启 SFTP，并支持 OpenSSH 的 `posix-rename@openssh.com` 原子替换扩展；常见 OpenSSH 服务支持该扩展。不支持时会报告错误，保留旧目标文件。每次操作建立并关闭独立连接，连接失败后下一次操作重新连接。新写入的远端凭据权限设为 `0600`，锁目录为 `0700`，服务器需允许 chmod。网络异常或进程终止后仍可能遗留锁，处理方式与 SMB 相同。

### SSH 已登录，但目录不存在

程序会分别提示「SSH 远端同步目录」或「本机 Codex 根目录」及具体路径。先确认错误对应哪一项；本机 Codex 根目录应填写运行程序的这台电脑上实际存在的目录，不会随远端同步目录自动改变。

SSH Shell 与 SFTP 可能看到不同的根目录。请用系统 `sftp` 连接同一别名，在 `sftp>` 提示符中执行 `ls /` 查看根目录，再用 `cd /目标目录` 和 `pwd` 确认。同步地址里的路径以 SFTP 中成功 `cd` 后的 `pwd` 结果为准。例如 SFTP 中的路径为 `/home/user/CodexProfiles` 时，填写 `ssh://my-server/home/user/CodexProfiles`。不要直接照抄 SSH Shell 中的 `/volume1/...` 路径。Windows 自带 SFTP 的 `ls` 不支持 Shell 的 `-d` 参数。

## macOS 运行与打包

从 [GitHub Releases](https://github.com/tsingsan/CodexProfileSync/releases/latest) 下载对应的 macOS ZIP。Apple 芯片选 `CodexProfileSync-macos-arm64.zip`，Intel 芯片选 `CodexProfileSync-macos-x64.zip`。解压后将 App 移到「应用程序」，再设置登录时自动启动。macOS 包未经 Apple 公证。

如需从源码运行，可在安装 Python 3.12 后执行以下命令。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python app.py
```

在 macOS 上执行以下命令可以从源码生成 `.app`。

Intel Mac 在打包前需要重新安装静态链接 OpenSSL 的 `cryptography`，避免与 Python 自带的 OpenSSL 动态库冲突。 [Cryptography 官方构建说明](https://cryptography.io/en/latest/installation/#building-cryptography-on-macos)

```sh
brew install openssl@3 rust
OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_STATIC=1 \
  .venv/bin/python -m pip install --no-cache-dir --no-binary cryptography --force-reinstall --no-deps cryptography
```

```sh
.venv/bin/python -m pip install pyinstaller==6.19.0
.venv/bin/python build.py
```

输出为 `dist/CodexProfileSync.app` 和 `dist/codex-profile-sync`。将 App 放到稳定位置后运行并设置开机启动。macOS 自启动使用用户的 `~/Library/LaunchAgents/local.codexprofilesync.agent.plist`，下次登录生效。Windows 使用当前用户的注册表 Run 项，无需管理员权限。

Windows 从源码打包同样先创建虚拟环境并安装依赖，再执行 `python build.py`，输出 `dist/CodexProfileSync.exe` 和 `dist/codex-profile-sync.exe`。

[Desktop builds](https://github.com/tsingsan/CodexProfileSync/actions/workflows/build.yml) 会在推送 `main` 时自动测试并构建 Windows x64、Apple Silicon 和 Intel Mac。推送形如 `v0.1.0` 的版本标签后，三个构建全部通过才会发布 Release。

发布前请更新 `version.py` 中的 `VERSION`，使它与版本标签一致。桌面版和 CLI 会用该版本号检查更新。

## 设置与测试

Windows 设置位于 `%APPDATA%/CodexProfileSync/settings.json`，macOS 位于 `~/Library/Application Support/CodexProfileSync/settings.json`。设置保存两个目录、开机启动选项和界面语言。开发和验证时可用 `CODEX_PROFILE_SYNC_CONFIG` 环境变量指定独立配置目录。

请将 Codex 根目录、Profile 同步目录和本机设置保存在源码仓库之外。提交代码时只选取源码、文档和使用虚拟凭据的测试，避免提交任何真实 Profile、`auth.json`、本机设置、项目状态备份或 SSH 私钥。真实凭据也不要贴到 GitHub Issue 或 Pull Request 中。

安装依赖后在源码目录运行以下命令，测试使用独立临时目录和虚拟凭据。

本次 Windows 验证通过 46 项同步、界面及 SSH 测试，SSH 测试使用真实回环 SSH/SFTP 服务、临时密钥和虚拟凭据。覆盖双向同步、别名、导入、切换、同名拒绝、冲突、主机校验、文件变化、锁、符号链接、原子重命名不支持与超时恢复。最终 EXE 已使用独立配置验证启动后通过 SSH 自动同步。中文设置界面已通过离屏渲染检查。真实 SMB 服务端、实际远端 SSH 主机、多台物理设备及 macOS 尚未实测。

2026-11-10 项目恢复修复：完整 59 项测试通过（包含新增 13 项桌面账号状态、恢复界面及进程保护检查）。在当前设备状态的临时副本中验证恢复全部 9 个项目，账号缓存和旧账号快照不变，原始备份一致；未改动运行中的真实 Codex 状态。新版 Windows EXE 已验证可使用独立配置启动，恢复后的真实侧栏仍需退出 Codex、执行恢复后确认。

```sh
python -m unittest discover -s tests -v
```

## 实现参考

- [Qt 托盘 API](https://doc.qt.io/qtforpython-6/PySide6/QtWidgets/QSystemTrayIcon.html)
- [Microsoft 用户登录启动项](https://learn.microsoft.com/windows/win32/setupapi/run-and-runonce-registry-keys)
- [Apple LaunchAgents](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)
- [PyInstaller 各平台打包说明](https://pyinstaller.org/en/stable/usage.html)
- [Paramiko SSH 客户端与主机密钥校验](https://docs.paramiko.org/en/stable/api/client.html)
- [Paramiko SFTP 与原子重命名](https://docs.paramiko.org/en/stable/api/sftp.html)
- [Paramiko SSH agent 支持](https://docs.paramiko.org/en/stable/api/agent.html)
