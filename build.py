"""Run on the target platform. Build dependencies stay in the chosen environment."""
import os
import subprocess
import sys
from pathlib import Path
import PySide6

root = Path(__file__).resolve().parent
base = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--distpath", str(root / "dist"), "--workpath", str(root / "build"),
        "--specpath", str(root / "build"), "--paths", str(root),
        "--collect-submodules", "paramiko", "--copy-metadata", "paramiko"]
desktop = ["--windowed", "--name", "CodexProfileSync"]
cli = ["--console", "--onefile", "--name", "codex-profile-sync"]
environment = dict(os.environ)
if sys.platform == "darwin":
    desktop.extend(["--osx-bundle-identifier", "local.codexprofilesync.app"])
elif sys.platform == "win32":
    desktop.append("--onefile")
    qt_directory = Path(PySide6.__file__).parent
    for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll"):
        runtime = qt_directory / name
        if runtime.exists():
            base.extend(["--add-binary", f"{runtime}{os.pathsep}."])
    # Avoid collecting incompatible ICU/UCRT DLLs from unrelated tools on PATH.
    windows = Path(os.environ.get("WINDIR", "C:/Windows"))
    environment["PATH"] = os.pathsep.join(map(str, (Path(sys.executable).parent, qt_directory,
                                                  windows / "System32", windows)))
else:
    raise SystemExit("请在 Windows 或 macOS 上打包")
for options, entry in ((desktop, "app.py"), (cli, "cli.py")):
    subprocess.run([*base, *options, str(root / entry)], cwd=root, env=environment, check=True)

# Exercise the bundled import, which can fail even when source tests pass.
dist = root / "dist"
executables = (
    (dist / "CodexProfileSync.exe", dist / "codex-profile-sync.exe")
    if sys.platform == "win32"
    else (dist / "CodexProfileSync.app/Contents/MacOS/CodexProfileSync", dist / "codex-profile-sync")
)
for executable in executables:
    print(f"Checking bundled SSH dependencies in {executable.name}", flush=True)
    subprocess.run([str(executable), "--check-ssh-dependency"], cwd=root, check=True, timeout=30)
