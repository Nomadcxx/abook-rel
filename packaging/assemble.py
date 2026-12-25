"""Finish a packaged build and pack it: assemble.py BUNDLE DIST ARCHIVE_NAME

BUNDLE holds tools/ and licenses/ from fetch_tools.py plus the built FFprobe. DIST is
PyInstaller's output folder. The app's own tool check must find every bundled tool at
the version it expects, or nothing is packed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import uploader  # noqa: E402


def python_license() -> Path:
    base = Path(sys.base_prefix)
    for path in (base / "LICENSE.txt", base / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "LICENSE.txt"):
        if path.is_file():
            return path
    sys.exit(f"Python's LICENSE.txt is not under {base}")


def opens_a_window(exe: Path) -> None:
    """The windowed Windows build has no stdout, so its own window is the proof that it starts."""
    import ctypes
    process = subprocess.Popen([str(exe), "--prototype"])
    try:
        for _ in range(60):
            if process.poll() is not None:
                sys.exit(f"{exe.name} stopped with code {process.returncode}")
            if ctypes.windll.user32.FindWindowW(None, "abook release uploader"):
                print("the packaged app opened its window")
                return
            time.sleep(0.5)
        sys.exit(f"{exe.name} opened no window")
    finally:
        process.kill()
        process.wait()


def main() -> None:
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    bundle, dist, name = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    app = dist / "abook-uploader"
    shutil.copytree(bundle / "tools", app / "tools", dirs_exist_ok=True)
    shutil.copytree(bundle / "licenses", app / "licenses", dirs_exist_ok=True)
    shutil.copy2(HERE / "THIRD-PARTY.txt", app / "licenses" / "THIRD-PARTY.txt")
    shutil.copy2(HERE.parent / "LICENSE", app / "licenses" / "abook-uploader-GPL-3.0.txt")
    shutil.copy2(python_license(), app / "licenses" / "Python-LICENSE.txt")
    if os.name != "nt":
        for tool in (app / "tools").iterdir():
            tool.chmod(0o755)  # artifacts lose the executable bit between jobs

    uploader.BUNDLED_TOOLS = app / "tools"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:  # Windows keeps the open jobs.sqlite locked
        found = uploader.Uploader(uploader.Store(Path(home)), uploader.Vault(backend=object())).check_tools()
    print("bundled tools:", found)
    if not all(found.values()) or found["nyuu"] != uploader.NYUU_VERSION:
        sys.exit("a bundled tool is missing or the wrong version")
    if os.name != "nt":
        subprocess.run([str(app / "abook-uploader"), "--help"], check=True, capture_output=True)
    else:
        opens_a_window(app / "abook-uploader.exe")

    fmt = "zip" if os.name == "nt" else "gztar"
    print(shutil.make_archive(str(dist / name), fmt, root_dir=dist, base_dir="abook-uploader"))


if __name__ == "__main__":
    main()
