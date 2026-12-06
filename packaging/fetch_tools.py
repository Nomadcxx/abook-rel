"""Download the pinned upstream files in tools.json and lay them out for a packaged build.

    fetch_tools.py linux|windows DEST   tools/ and licenses/ for that platform
    fetch_tools.py sources DEST         the corresponding source archives for a release

Every download is checked against its SHA-256 before use. .7z archives are read with
the 7z on PATH, which GitHub's Windows runners have.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / "downloads"


def filename(entry: dict) -> str:
    return entry.get("name") or entry["url"].rsplit("/", 1)[-1]


def download(entry: dict) -> Path:
    path = CACHE / filename(entry)
    if not path.exists() or sha256(path) != entry["sha256"]:
        CACHE.mkdir(exist_ok=True)
        partial = path.with_suffix(path.suffix + ".part")
        with urllib.request.urlopen(entry["url"], timeout=120) as response, partial.open("wb") as out:
            shutil.copyfileobj(response, out)
        if (digest := sha256(partial)) != entry["sha256"]:
            partial.unlink()
            sys.exit(f"{entry['url']}: SHA-256 {digest} does not match tools.json")
        partial.replace(path)
    return path


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def member(archive: Path, name: str) -> bytes:
    if not name:
        return archive.read_bytes()
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as z:
            return z.read(name)
    if archive.suffix == ".7z":
        return subprocess.run(["7z", "e", "-so", str(archive), name], capture_output=True, check=True).stdout
    with tarfile.open(archive) as t:
        handle = t.extractfile(name)
        if handle is None:
            sys.exit(f"{archive.name}: {name} is not a file")
        return handle.read()


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] not in ("linux", "windows", "sources"):
        sys.exit(__doc__)
    target, dest = sys.argv[1], Path(sys.argv[2])
    entries = json.loads((HERE / "tools.json").read_text())["entries"]
    for entry in entries:
        if target == "sources":
            if entry.get("source"):
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copy2(download(entry), dest / filename(entry))
        elif entry.get("platform") in (target, "all"):
            archive = download(entry)
            for name, place in entry.get("files", {}).items():
                out = dest / place
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(member(archive, name))
                if place.startswith("tools/"):
                    out.chmod(0o755)
                print(f"{place} <- {archive.name}{'/' + name if name else ''}")


if __name__ == "__main__":
    main()
