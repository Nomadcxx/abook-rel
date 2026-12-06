"""Local audio inspection and release packaging.

Audio bytes are never modified. FFprobe reads properties and tags, 7-Zip builds
encrypted-header volumes and PAR2 adds recovery data. Passwords travel over
stdin only, never in argv or the environment.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import string
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

VOLUME_MIB = 32
RECOVERY_PERCENT = 10
ARTICLE_BYTES = 700 * 1024  # Nyuu's default --article-size of 700K
AUDIO_TYPES = {".m4b": "M4B", ".m4a": "M4B", ".mp3": "MP3"}
TOOL_TIMEOUT = 3600


class MediaError(Exception):
    """A user-correctable problem with the chosen files or local tools."""


@dataclass
class Track:
    path: Path
    size: int
    duration: float
    codec: str
    bitrate: int
    sample_rate: int
    channels: int
    tags: dict[str, str]
    disc: int | None = None
    track: int | None = None


@dataclass
class AudioSet:
    format: str
    tracks: list[Track]
    tags: dict[str, str] = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return sum(t.duration for t in self.tracks)

    @property
    def size(self) -> int:
        return sum(t.size for t in self.tracks)

    def release_fields(self) -> dict[str, str]:
        """Measured properties for the forum post. External metadata never overrides these."""
        first = self.tracks[0]
        hours, rest = divmod(int(round(self.duration)), 3600)
        minutes = rest // 60
        return {
            "format": self.format,
            "duration": f"{hours}h {minutes:02d}m",
            "fileCount": str(len(self.tracks)),
            "fileSize": human_size(self.size),
            "bitrate": f"{round(first.bitrate / 1000)} kbps" if first.bitrate else "",
            "sampleRate": f"{first.sample_rate / 1000:g} kHz" if first.sample_rate else "",
            "channels": {1: "Mono", 2: "Stereo"}.get(first.channels, str(first.channels)),
        }


def book_folders(parent: Path) -> list[tuple[str, list[Path]]]:
    """Each subfolder of parent that holds audio files is one book, titled by the folder name."""
    books = []
    for folder in sorted((p for p in parent.iterdir() if p.is_dir()), key=lambda p: natural_key(p.name)):
        files = [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_TYPES and not f.name.startswith(".")]
        if files:
            books.append((folder.name, sorted(files, key=lambda f: natural_key(f.name))))
    return books


def human_size(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def natural_key(name: str) -> list:
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", name)]


def run(argv: list[str], *, stdin: str | None = None, timeout: int = TOOL_TIMEOUT, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run a tool without a shell. Output is captured and never echoed with secrets.

    Tools never see a console: on Windows a windowed app would otherwise open one for each call.
    """
    feed = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    try:
        return subprocess.run(argv, **feed, capture_output=True, text=True, timeout=timeout, cwd=cwd, check=False,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError as exc:
        raise MediaError(f"{Path(argv[0]).name} is not installed or not on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"{Path(argv[0]).name} did not finish in time.") from exc


def _number(value: str | None) -> int | None:
    match = re.match(r"\s*(\d+)", value or "")
    return int(match.group(1)) if match else None


def probe(path: Path, ffprobe: str = "ffprobe") -> Track:
    result = run([ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "--", str(path)], timeout=120)
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    audio = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    fmt = data.get("format", {})
    try:
        duration = float(fmt.get("duration") or audio[0].get("duration") or 0)
    except (IndexError, ValueError):
        duration = 0
    if result.returncode != 0 or not audio or duration <= 0:
        raise MediaError(f"{path.name} is not a readable audio file.")
    stream = audio[0]
    tags = {k.lower(): str(v).strip() for k, v in {**fmt.get("tags", {}), **stream.get("tags", {})}.items() if str(v).strip()}
    return Track(
        path=path,
        size=path.stat().st_size,
        duration=duration,
        codec=str(stream.get("codec_name", "")),
        bitrate=int(fmt.get("bit_rate") or stream.get("bit_rate") or 0),
        sample_rate=int(stream.get("sample_rate") or 0),
        channels=int(stream.get("channels") or 0),
        tags=tags,
        disc=_number(tags.get("disc")),
        track=_number(tags.get("track")),
    )


def inspect(paths: list[Path], ffprobe: str = "ffprobe") -> AudioSet:
    """Validate one M4B or one MP3 track set and return it in playback order."""
    if not paths:
        raise MediaError("Choose at least one audio file.")
    resolved = []
    for path in paths:
        path = Path(path).expanduser()
        if not path.is_file():
            raise MediaError(f"{path.name} is not a local file.")
        if path.suffix.lower() not in AUDIO_TYPES:
            raise MediaError(f"{path.name} is not an M4B or MP3 file.")
        resolved.append(path.resolve())
    if len(set(resolved)) != len(resolved):
        raise MediaError("The same file was chosen twice.")
    kinds = {AUDIO_TYPES[p.suffix.lower()] for p in resolved}
    if len(kinds) > 1:
        raise MediaError("Choose either one M4B or the MP3 tracks of one book, not a mix.")
    kind = kinds.pop()
    if kind == "M4B" and len(resolved) > 1:
        raise MediaError("Choose a single M4B file.")

    tracks = [probe(p, ffprobe) for p in resolved]
    reference = tracks[0]
    for t in tracks[1:]:
        if (t.codec, t.sample_rate, t.channels) != (reference.codec, reference.sample_rate, reference.channels):
            raise MediaError(f"{t.path.name} has different audio properties from {reference.path.name}.")
        if t.tags.get("album") and reference.tags.get("album") and t.tags["album"] != reference.tags["album"]:
            raise MediaError(f"{t.path.name} belongs to a different album than {reference.path.name}.")

    numbered = [((t.disc or 1), t.track) for t in tracks]
    if len(tracks) > 1 and all(n[1] is not None for n in numbered) and len(set(numbered)) == len(numbered):
        tracks.sort(key=lambda t: ((t.disc or 1), t.track))
    else:
        tracks.sort(key=lambda t: natural_key(t.path.name))
    return AudioSet(format=kind, tracks=tracks, tags=dict(reference.tags))


def book_tags(audio: AudioSet) -> dict[str, str]:
    """Trustworthy tag values mapped to release fields."""
    tags = audio.tags
    title = tags.get("album") or (tags.get("title") if len(audio.tracks) == 1 else "")
    year = re.match(r"((?:18|19|20)\d{2})", tags.get("date", "") or tags.get("year", ""))
    return {k: v for k, v in {
        "title": title or "",
        "author": tags.get("album_artist") or tags.get("artist") or "",
        "narrator": tags.get("composer") or tags.get("narrator") or "",
        "year": year.group(1) if year else "",
        "publisher": tags.get("publisher") or tags.get("copyright") or "",
        "tags": tags.get("genre") or "",
    }.items() if v}


def new_identifier() -> str:
    """Opaque high-entropy search identifier, shared by outer filenames and yEnc subjects."""
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(24))


def new_password() -> str:
    """Independent archive password. Plain characters only, so it fits inside the forum gate."""
    alphabet = string.ascii_letters + string.digits + "-_"
    return "".join(secrets.choice(alphabet) for _ in range(32))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_name(index: int, total: int, source: Path) -> str:
    stem = re.sub(r"[^A-Za-z0-9 ._()-]+", "_", source.stem).strip(" ._") or "track"
    return f"{index:0{max(2, len(str(total)))}d} - {stem[:80]}{source.suffix.lower()}"


@dataclass
class Package:
    files: list[dict]
    inputs: list[dict]


def package(audio: AudioSet, job_dir: Path, identifier: str, password: str, *, seven_zip: str = "7z", par2: str = "par2") -> Package:
    """Stage the audio, build encrypted 7z volumes and PAR2 recovery, and verify both."""
    out = job_dir / "release"
    stage = job_dir / "stage" / identifier
    need = audio.size * 2.4 + 64 * 1024 * 1024
    if shutil.disk_usage(job_dir).free < need:
        raise MediaError(f"Free at least {human_size(int(need))} in {job_dir} for staging, the archive and recovery data.")
    for directory in (out, stage.parent):
        if directory.exists():
            shutil.rmtree(directory)
    out.mkdir(mode=0o700, parents=True)
    stage.mkdir(mode=0o700, parents=True)

    inputs = []
    for index, track in enumerate(audio.tracks, 1):
        target = stage / safe_name(index, len(audio.tracks), track.path)
        try:
            os.link(track.path, target)
        except OSError:
            shutil.copy2(track.path, target)
        inputs.append({"name": target.name, "size": track.size, "sha256": sha256(target)})

    archive = out / f"{identifier}.7z"
    result = run([seven_zip, "a", "-t7z", "-mhe=on", "-mx=0", f"-v{VOLUME_MIB}m", "-p", "-y", "--", str(archive), identifier],
                 stdin=password + "\n", cwd=stage.parent)
    if result.returncode != 0:
        raise MediaError("7-Zip could not create the encrypted archive.")
    # 7z t prompts for the password on stdin only when -p is absent.
    first = sorted(out.glob(f"{identifier}.7z.*"))[0]
    if run([seven_zip, "t", "-y", "--", str(first)], stdin=password + "\n").returncode != 0:
        raise MediaError("The encrypted archive failed its integrity test.")
    volumes = sorted(out.glob(f"{identifier}.7z.*"))
    result = run([par2, "create", "-q", f"-r{RECOVERY_PERCENT}", "-n2", "--", f"{identifier}.par2", *[v.name for v in volumes]], cwd=out)
    if result.returncode != 0:
        raise MediaError("PAR2 could not create recovery data.")
    if run([par2, "verify", "-q", "--", f"{identifier}.par2"], cwd=out).returncode != 0:
        raise MediaError("The recovery data failed verification.")
    shutil.rmtree(stage.parent)

    files = []
    for path in sorted(out.iterdir(), key=lambda p: natural_key(p.name)):
        size = path.stat().st_size
        files.append({
            "name": path.name,
            "size": size,
            "sha256": sha256(path),
            "kind": file_kind(path.name, identifier),
            "parts": max(1, -(-size // ARTICLE_BYTES)),
        })
    return Package(files=files, inputs=inputs)


def file_kind(name: str, identifier: str) -> str:
    if re.fullmatch(re.escape(identifier) + r"\.7z\.\d{3}", name):
        return "archive"
    if name == f"{identifier}.par2":
        return "par2-index"
    if re.fullmatch(re.escape(identifier) + r"\.vol\d+\+\d+\.par2", name):
        return "recovery"
    return "other"


def tool_version(argv: list[str], pattern: str) -> str | None:
    try:
        result = run(argv, timeout=30)
    except MediaError:
        return None
    match = re.search(pattern, (result.stdout or "") + (result.stderr or ""))
    return match.group(1) if match else None
