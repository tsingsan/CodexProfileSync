# Codex Profile Sync

English · [简体中文](README.zh-CN.md)

Codex Profile Sync is a tray app for switching between Codex accounts and syncing refreshed login credentials across your own devices. It supports a local folder, a mounted SMB share, or an SSH server with SFTP as the profile directory.

## Download

Download the package for your device from [GitHub Releases](https://github.com/tsingsan/CodexProfileSync/releases/latest).

- **Windows x64** — `CodexProfileSync-windows-x64.exe`
- **macOS Apple Silicon** — `CodexProfileSync-macos-arm64.zip`
- **macOS Intel** — `CodexProfileSync-macos-x64.zip`

On macOS, extract the ZIP and move the app to Applications before enabling start at sign-in. The Windows executable is unsigned, and the macOS apps are not Apple notarized. Each download has a SHA-256 checksum.

## Quick start

1. Open Codex Profile Sync. In **Settings**, choose an existing writable profile directory and the local Codex root. The root defaults to `CODEX_HOME`, or `~/.codex` if unset. Keep the directories separate.
2. Select **+ Add profile** and import the complete `auth.json` for each account you want to use.
3. Fully quit Codex, select a profile, and click **Switch account**. Then reopen Codex. You can also switch from the tray menu.

The app follows your system language and falls back to English. To switch between English and Simplified Chinese, open **Settings → Language**. Saving applies the change immediately.

The app syncs at startup and every five minutes. It matches profiles by account ID and copies the newest credentials based on `last_refresh`. **Sync now** runs the same check on demand.

The sync status tells you whether it updated local `auth.json` or only files in the sync directory. If Codex still reports an expired login after the local file is up to date, fully quit and reopen Codex to reload the current account.

Select **Refresh quotas** to see each profile’s 5-hour and weekly remaining percentages and local reset times. Quota checks use the official Codex executable without refreshing credentials.

If local projects are missing after an account switch, fully quit Codex and use **Restore local projects**. The app backs up the local project state before updating it.

## Command line

Use the same settings and profiles as the desktop app. Configure the profile sync directory in **Settings** first.

```sh
codex-profile-sync list
codex-profile-sync list --quota
codex-profile-sync switch "Work"
```

`list` shows the available profile filenames. An asterisk marks a profile matching the active account. `switch` accepts the profile name or exact filename shown by `list`. Fully quit Codex before switching, then reopen it.

`list --quota` and **Refresh quotas** look for the official Codex executable on `PATH` and in standard desktop installation locations. You can set `CODEX_CLI_PATH` to the full path for a custom installation. `list --quota` reads the remaining percentage and local reset time for each profile's 5-hour and weekly limits through the [Codex App Server](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt). If a token is rejected, update the Codex sign-in and sync the profile. A failed quota request leaves the other profiles visible and returns a nonzero exit status.

On Windows, download `codex-profile-sync-windows-x64.exe` and run it from PowerShell, for example `.\codex-profile-sync-windows-x64.exe list`. The macOS ZIP includes `codex-profile-sync`, which you can run as `./codex-profile-sync list` from the extracted folder. From source, run `python cli.py list` after installing dependencies.

## Update

Select **Check for updates** in the desktop app, or run `codex-profile-sync update` in the terminal. The updater downloads the matching package from GitHub Releases, verifies its SHA-256 checksum, and installs it in place. Run `codex-profile-sync update --check` to check the version without downloading. Update the desktop app and command-line executable separately. Automatic installation requires a packaged build in a folder writable by your user.

## Credential storage

Profile JSON files contain plaintext login credentials, including access and refresh tokens. Keep the profile directory, Codex root, and local backups outside the source repository. Restrict access to any SMB or SSH storage you use.

For SFTP, use an address such as `ssh://user@host:22/home/user/CodexProfiles`. Verify the SSH host fingerprint and add it to your system's `known_hosts` before connecting. See the [Chinese guide](README.zh-CN.md#ssh-远端目录) for SSH aliases and troubleshooting.

### Reconnect a Mac to an SMB share

After upgrading, connect to the original share in Finder and save its mounted folder once in **Profile sync directory**. When Finder later reconnects the same server, share, and SMB user under a different path such as `/Volumes/home-1`, the app finds it automatically. Click **Sync now** or wait for the next scheduled sync. Keep **Codex root** pointed at the folder Codex actually uses on this Mac.

For a NAS that routinely disconnects idle mounts, use its SFTP address as the profile sync directory if the server supports it. The app opens a connection for each operation, so Finder does not need to keep a share mounted.

## Build from source

Use Python 3.12 and run these commands in a virtual environment on the target platform:

```sh
python -m pip install -r requirements.txt pyinstaller==6.19.0
python -m unittest discover -s tests -v
python build.py
```

Windows produces `dist/CodexProfileSync.exe` and `dist/codex-profile-sync.exe`. macOS produces `dist/CodexProfileSync.app` and `dist/codex-profile-sync`. To run the desktop app directly from source after installing the dependencies, use `python app.py`.

On Intel Macs, rebuild `cryptography` with static OpenSSL after installing the dependencies and before running `build.py`. This avoids a conflict with the OpenSSL shared libraries bundled with Python. [Cryptography build instructions](https://cryptography.io/en/latest/installation/#building-cryptography-on-macos)

```sh
brew install openssl@3 rust
OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_STATIC=1 \
  python -m pip install --no-cache-dir --no-binary cryptography --force-reinstall --no-deps cryptography
```

[Desktop builds](https://github.com/tsingsan/CodexProfileSync/actions/workflows/build.yml) runs the tests and packages all three targets on pushes to `main` and on manual runs. On a version tag such as `v0.1.0`, it publishes the packages and checksums to GitHub Releases after every build passes. Tests use synthetic credentials.

Set `VERSION` in `version.py` to match the release tag before publishing. The two executables use this version to check for updates.
