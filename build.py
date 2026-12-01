"""Run on the target platform. Build dependencies stay in the chosen environment."""
import os
import subprocess
import sys
from pathlib import Path
import PySide6

root = Path(__file__).resolve().parent
command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
           "--name", "CodexProfileSync", "--distpath", str(root / "dist"),
           "--workpath", str(root / "build"), "--specpath", str(root / "build"),
           "--paths", str(root)]
if sys.platform == "darwin":
    command.extend(["--osx-bundle-identifier", "local.codexprofilesync.app"])
elif sys.platform == "win32":
    command.append("--onefile")
    qt_directory = Path(PySide6.__file__).parent
    for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll"):
        runtime = qt_directory / name
        if runtime.exists():
            command.extend(["--add-binary", f"{runtime}{os.pathsep}."])
else:
    raise SystemExit("请在 Windows 或 macOS 上打包")
command.append(str(root / "app.py"))
environment = dict(os.environ)
if sys.platform == "win32":
    # Avoid collecting incompatible ICU/UCRT DLLs from unrelated tools on PATH.
    windows = Path(os.environ.get("WINDIR", "C:/Windows"))
    environment["PATH"] = os.pathsep.join(map(str, (Path(sys.executable).parent, qt_directory,
                                                  windows / "System32", windows)))
subprocess.run(command, cwd=root, env=environment, check=True)
