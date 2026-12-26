#!/usr/bin/env python3
"""abook release uploader: headless job runner.

    uploader.py setup
    uploader.py check-dupes --title "Book" [--author "Author"] [--series "Series"]
    uploader.py prepare --title "Book" --file book.m4b | prepare-folder PARENT
    uploader.py start JOB_ID | resume JOB_ID | status JOB_ID | run-queue
    uploader.py check-nzb JOB_ID PATH [--from-index]

Each job moves through draft, prepared, uploading, ready, publishing and
published or pending_approval. With publish_after=index it waits in
waiting_index between uploading and ready; otherwise the index check carries on
after publishing. Every phase is saved before the external operation it guards,
so a closed or crashed app resumes without a second Usenet upload or a second
forum post.
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import getpass
import json
import os
import re
import shutil
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import media
import usenet

APP = "abook-uploader"
NYUU_VERSION = "0.4.2"
# A packaged build carries FFprobe, 7-Zip, par2 and Nyuu in a folder next to its executable.
BUNDLED_TOOLS = Path(sys.executable).parent / "tools" if getattr(sys, "frozen", False) else None
FORUM_URL = "https://abook.link"
DEFAULT_GROUP = "alt.binaries.mp3.abooks"
DEFAULT_CONNECTIONS = usenet.DEFAULT_CONNECTIONS
OLD_WRONG_GROUP = "alt.binaries.audiobooks"
KEY_PREFIX = "abook_"  # DeveloperAccess::TOKEN_PREFIX on the forum
KEY_HELP = "Create one on the forum under your avatar > Settings > Security > API keys, as a full key rather than read-only."
INDEX_GIVE_UP_DAYS = 14
INDEX_ALERT_HOURS = 6
FRESH_NOTE = "Freshly uploaded: indexers can take up to 2 hours to list new posts."
INDEX_ALERT = (f"No index has listed this release {INDEX_ALERT_HOURS} hours after the upload. Search an index such as NZBKing "
               "for it and import its NZB; if it isn't listed, upload the book again as a reply to the thread.")
STATES = ("draft", "prepared", "uploading", "upload_uncertain", "waiting_index", "ready", "publishing",
          "published", "pending_approval", "paused", "error")
DONE_STATES = ("published", "pending_approval")
PARKED_NOTE = "Parked, not public yet. Open the forum post and move the thread to a release board when it's ready."
# States whose next_check_at schedules work the runner does on its own.
CHECK_STATES = ("waiting_index", "publishing", *DONE_STATES)
SECRET_SETTINGS = ("forum_key", "usenet_password", "nzbindex_key", "nzbking_password")
# 7-Zip's banner: "7-Zip 24.09" (Windows), "7-Zip (a) 24.09" (7za), "7-Zip (z) 22.01" (Debian's 7zz), "7-Zip [64] 16.02" (p7zip).
SEVEN_ZIP_BANNER = r"7-Zip (?:[(\[][^)\]]*[)\]] )?(\d+\.\d+)"
EDITION_FIELDS = ("author", "narrator", "series", "seriesNumber", "year", "audiobookCopyright",
                  "publisher", "abridged", "tags", "description", "coverUrl", "audibleAsin")
_STOPWORDS = frozenset({"the", "a", "an", "of", "and", "or", "in", "on", "to", "for", "with", "by", "from",
                        "book", "novel", "vol", "volume", "unabridged", "abridged", "audiobook"})
_PREFIX_NUM_RE = re.compile(r"^\s*(?:(?:book|vol\.?|volume)\s*)?\d+(?:\.\d+)?\s*(?:-|\.|_)\s+", re.IGNORECASE)
_TRAILING_TAG_RE = re.compile(r"\s*(?:\[[^\]]*\]|\((?:\d{4}|unabridged|abridged|m4b|mp3|audiobook|narrated[^)]*|read by[^)]*)\))\s*$",
                              re.IGNORECASE)
_NAME_SUFFIX_RE = re.compile(r"\b(?:jr|sr|ii|iii|iv|phd|md)\.?$", re.IGNORECASE)


class UploaderError(Exception):
    """A problem the uploader can act on. The message never contains a secret."""


def now() -> float:
    return time.time()


def iso(ts: float | None) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else "-"


def data_dir() -> Path:
    if override := os.environ.get("ABOOK_UPLOADER_HOME"):
        return Path(override)
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / APP
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / APP


# Credential vault ----------------------------------------------------------

class Vault:
    """Secrets in the OS credential store: Windows Credential Manager or Linux Secret Service."""

    def __init__(self, backend=None):
        if backend is None:
            import keyring
            backend = keyring.get_keyring()
        self.backend = backend

    @staticmethod
    def secure(backend) -> bool:
        if hasattr(backend, "backends"):  # keyring's chainer: secure when any chained store is
            return any(Vault.secure(b) for b in backend.backends)
        name = f"{type(backend).__module__}.{type(backend).__name__}".lower()
        priority = getattr(backend, "priority", 1)
        insecure = any(word in name for word in ("fail", "null", "plaintext", "keyrings.alt"))
        return not insecure and not (isinstance(priority, (int, float)) and priority <= 0)

    def check(self) -> None:
        if not self.secure(self.backend):
            raise UploaderError("No secure credential store is available. Install and unlock Secret Service "
                                "(for example GNOME Keyring or KWallet) or use Windows Credential Manager.")

    def get(self, name: str) -> str | None:
        return self.backend.get_password(APP, name)

    def set(self, name: str, value: str) -> None:
        self.backend.set_password(APP, name, value)

    def delete(self, name: str) -> None:
        with contextlib.suppress(Exception):
            self.backend.delete_password(APP, name)

    def require(self, name: str, label: str) -> str:
        value = self.get(name)
        if not value:
            raise UploaderError(f"The {label} is missing. Run setup again.")
        return value


# Forum client --------------------------------------------------------------

@dataclass
class ForumResponse:
    status: int
    body: dict
    retry_after: int | None = None

    @property
    def code(self) -> str:
        return str((self.body.get("error") or {}).get("code", ""))


class Forum:
    """abook developer API over HTTPS with normal certificate validation."""

    def __init__(self, base: str, key: str, opener=None):
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme != "https" and parsed.hostname not in ("localhost", "127.0.0.1"):
            raise UploaderError("The forum address must use https.")
        self.base = base.rstrip("/")
        self.key = key
        self.opener = opener or (lambda req: urllib.request.urlopen(req, timeout=60, context=ssl.create_default_context()))

    def request(self, method: str, path: str, *, query: dict | None = None, body: dict | None = None, headers: dict | None = None) -> ForumResponse:
        url = f"{self.base}/api/abook/v1{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.key}", "Accept": "application/json",
            **({"Content-Type": "application/json"} if data is not None else {}), **(headers or {}),
        })
        try:
            with self.opener(req) as response:
                return ForumResponse(response.status, json.loads(response.read(1 << 20) or b"{}"))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read(1 << 20) or b"{}")
            except ValueError:
                payload = {}
            retry = exc.headers.get("Retry-After", "") if exc.headers else ""
            return ForumResponse(exc.code, payload if isinstance(payload, dict) else {}, int(retry) if retry.isdigit() else None)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise ConnectionError("The forum is unreachable.") from exc

    def ok(self, response: ForumResponse, action: str) -> dict:
        if response.status in (200, 201):
            return response.body
        error = response.body.get("error") or {}
        message = error.get("message") or f"HTTP {response.status}"
        fields = error.get("fields") or {}
        detail = "; ".join(f"{k}: {v}" for k, v in fields.items()) if isinstance(fields, dict) else ""
        raise UploaderError(f"{action} failed: {message}" + (f" ({detail})" if detail else ""))


# Job store -----------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    reason TEXT,
    title TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    next_check_at REAL
);
CREATE TABLE IF NOT EXISTS events (job_id TEXT NOT NULL, at REAL NOT NULL, state TEXT NOT NULL, note TEXT);
"""


class Store:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            root.chmod(0o700)
        # The desktop app reads jobs on the Tk thread while the worker thread writes them.
        self.db = sqlite3.connect(root / "jobs.sqlite", isolation_level=None, check_same_thread=False)
        if os.name != "nt":
            (root / "jobs.sqlite").chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.db.executescript(SCHEMA)
        # Setup in 0.1.x saved the old group, so an update moves those installs to the right one.
        self.db.execute("UPDATE settings SET value = ? WHERE key = 'group' AND value = ?", (DEFAULT_GROUP, OLD_WRONG_GROUP))

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def execute(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, params).fetchall()

    def setting(self, key: str, default: str | None = None) -> str | None:
        row = next(iter(self.execute("SELECT value FROM settings WHERE key = ?", (key,))), None)
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def create(self, title: str, data: dict) -> str:
        job_id = uuid.uuid4().hex[:12]
        t = now()
        self.execute("INSERT INTO jobs (id, state, title, data, created_at, updated_at) VALUES (?, 'draft', ?, ?, ?, ?)",
                     (job_id, title, json.dumps(data), t, t))
        self.event(job_id, "draft", "created")
        return job_id

    def get(self, job_id: str) -> dict:
        row = next(iter(self.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))), None)
        if row is None:
            raise UploaderError(f"No job {job_id}.")
        return {**dict(row), "data": json.loads(row["data"])}

    def save(self, job: dict, state: str | None = None, reason: str | None = None, next_check_at: float | None = None) -> dict:
        """Durably record the job before the next external step."""
        assert state is None or state in STATES
        job["state"] = state or job["state"]
        job["reason"] = reason
        job["next_check_at"] = next_check_at
        self.execute("UPDATE jobs SET state = ?, reason = ?, data = ?, updated_at = ?, next_check_at = ? WHERE id = ?",
                     (job["state"], reason, json.dumps(job["data"]), now(), next_check_at, job["id"]))
        if state:
            self.event(job["id"], state, reason)
        return job

    def event(self, job_id: str, state: str, note: str | None) -> None:
        self.execute("INSERT INTO events (job_id, at, state, note) VALUES (?, ?, ?, ?)", (job_id, now(), state, note))

    def latest(self, limit: int = 30) -> list[dict]:
        """The newest jobs first."""
        return [{**dict(r), "data": json.loads(r["data"])} for r in self.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,))]

    def due(self, states: tuple[str, ...], at: float) -> list[dict]:
        """Jobs in states, and jobs whose scheduled check is due at at, oldest first."""
        marks = lambda values: ",".join("?" * len(values))
        rows = self.execute(f"SELECT * FROM jobs WHERE state IN ({marks(states)}) OR (state IN ({marks(CHECK_STATES)}) "
                            "AND next_check_at IS NOT NULL AND next_check_at <= ?) ORDER BY created_at", (*states, *CHECK_STATES, at))
        return [{**dict(r), "data": json.loads(r["data"])} for r in rows]

    def delete(self, job_id: str) -> None:
        self.execute("DELETE FROM events WHERE job_id = ?", (job_id,))
        self.execute("DELETE FROM jobs WHERE id = ?", (job_id,))

    def job_dir(self, job_id: str) -> Path:
        path = self.root / "jobs" / job_id
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path


@contextlib.contextmanager
def runner_lock(root: Path):
    """Only one job runner at a time, across processes."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = open(root / "runner.lock", "a+")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise UploaderError("Another uploader is already running a job.") from None
    try:
        yield
    finally:
        handle.close()


# Duplicate matching helpers ------------------------------------------------

def _fold(text: str) -> str:
    # Collapse spaced initials like "J. R. R." into "jrr" before punctuation folding.
    collapsed = re.sub(r"\b(?:[A-Za-z]\.\s*){2,}", lambda m: re.sub(r"[^A-Za-z]", "", m.group(0)) + " ", text)
    return re.sub(r"[^a-z0-9]+", " ", collapsed.casefold()).strip()


def _tokens(text: str) -> list[str]:
    words = [w for w in _fold(text).split() if w and w not in _STOPWORDS and len(w) > 1]
    return list(dict.fromkeys(words))


def clean_title_queries(title: str) -> tuple[str, str]:
    """Strip folder noise/subtitles to get (cleaned_title, core_title) for high-recall catalogue searches."""
    s = title.strip()
    s = _PREFIX_NUM_RE.sub("", s).strip()
    while True:
        updated = _TRAILING_TAG_RE.sub("", s).strip()
        if updated == s:
            break
        s = updated
    cleaned = re.sub(r"\s+", " ", s).strip(" -_")
    core = cleaned
    for sep in (":", " - "):
        if sep in core:
            left = core.split(sep, 1)[0].strip()
            if len(left) >= 5 or len(_tokens(left)) >= 2:
                core = left
                break
    core_no_article = re.sub(r"^(?:the|a|an)\s+", "", core, flags=re.IGNORECASE).strip()
    if len(core_no_article) >= 4:
        core = core_no_article
    return cleaned or title.strip(), core or cleaned or title.strip()


def author_surname(author: str) -> str:
    """Extract the primary author's surname for broad catalogue recall."""
    raw = author.strip()
    if not raw:
        return ""
    if "," in raw:
        first, _rest = raw.split(",", 1)
        parts = first.strip().split()
        # "Sanderson, Brandon" -> "Sanderson"; "Brandon Sanderson, Co-Author" -> "Sanderson"
        primary = first.strip() if len(parts) == 1 else first.strip()
    else:
        primary = re.split(r"\s+(?:&|and)\s+", raw, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    primary = _NAME_SUFFIX_RE.sub("", primary).strip(" ,.")
    words = [w.strip(".") for w in primary.split() if w.strip(".")]
    return words[-1] if words else ""


def _title_similarity(query_title: str, candidate_title: str, candidate_subject: str) -> float:
    nq = _fold(query_title)
    nc = _fold(candidate_title)
    ns = _fold(candidate_subject)
    if not nq:
        return 0.0
    if nq == nc:
        return 1.0
    best = difflib.SequenceMatcher(None, nq, nc).ratio() if nc else 0.0
    if len(nq) >= 4 and (nq in nc or nq in ns):
        best = max(best, 0.9)
    elif nc and len(nc) >= 4 and nc in nq:
        best = max(best, 0.85)
    qt = _tokens(query_title)
    ct = _tokens(candidate_title)
    st = _tokens(candidate_subject)
    if qt:
        for pool in (ct, st):
            if not pool:
                continue
            common = len(set(qt) & set(pool))
            if common:
                recall = common / len(set(qt))
                jaccard = common / len(set(qt) | set(pool))
                best = max(best, 0.65 * recall + 0.35 * jaccard)
    return best


def _author_similarity(query_author: str, candidate_author: str, candidate_subject: str) -> float:
    if not query_author.strip():
        return 1.0
    surname = _fold(author_surname(query_author))
    ca = _fold(candidate_author)
    cs = _fold(candidate_subject)
    if surname and len(surname) >= 3 and (surname in ca.split() or surname in cs.split()):
        return 1.0
    qa = _fold(query_author)
    if not qa:
        return 1.0
    if ca:
        if qa == ca or qa in ca or ca in qa:
            return 0.95
        qt, ct = set(_tokens(qa)), set(_tokens(ca))
        if qt and ct and (qt & ct):
            return max(difflib.SequenceMatcher(None, qa, ca).ratio(), len(qt & ct) / min(len(qt), len(ct)))
        return difflib.SequenceMatcher(None, qa, ca).ratio()
    return 0.7 if surname and surname in cs else 0.0


def parse_connections(raw: str | int | None) -> int:
    if raw is None or str(raw).strip() == "":
        return DEFAULT_CONNECTIONS
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise UploaderError(f"Connections must be a whole number between 1 and {usenet.MAX_CONNECTIONS}.") from None
    if not 1 <= value <= usenet.MAX_CONNECTIONS:
        raise UploaderError(f"Connections must be a whole number between 1 and {usenet.MAX_CONNECTIONS}.")
    return value


def _append_fresh_note(release: dict) -> dict:
    updated = dict(release)
    existing = (updated.get("notes") or "").strip()
    if FRESH_NOTE not in existing:
        updated["notes"] = f"{existing}\n\n{FRESH_NOTE}" if existing else FRESH_NOTE
    return updated


# The workflow --------------------------------------------------------------

class Uploader:
    """Shared by the headless CLI and the desktop app."""

    def __init__(self, store: Store, vault: Vault, forum: Forum | None = None, index=None, out=print):
        self.store, self.vault, self.out = store, vault, out
        self._forum, self._index = forum, index
        self._indexes: list | None = None
        self.current: usenet.NyuuProcess | None = None
        self.active_job: str | None = None  # the job run_queue is advancing

    # configuration

    def forum(self) -> Forum:
        if self._forum is None:
            base = self.store.setting("forum_url")
            if not base:
                raise UploaderError("Run setup first.")
            self._forum = Forum(base, self.vault.require("forum_key", "forum API key"))
        return self._forum

    def indexes(self) -> list:
        """Ordered index clients used for background verification and reconciliation."""
        if self._index is not None:
            return [self._index] if self._index else []
        if self._indexes is None:
            key = self.vault.get("nzbindex_key")
            king = self._nzbking()
            self._indexes = ([king] if king else []) + ([usenet.NzbIndex(key)] if key else []) + [usenet.Binsearch()]
        return self._indexes

    def _nzbking(self) -> usenet.NzbKing | None:
        username, password = self.store.setting("nzbking_user"), self.vault.get("nzbking_password")
        return usenet.NzbKing(username, password) if username and password else None

    def index(self):
        clients = self.indexes()
        return clients[0] if clients else None

    def server(self) -> usenet.Server:
        s = self.store.setting
        return usenet.Server(host=s("usenet_host") or "", port=int(s("usenet_port") or 563), ssl=s("usenet_ssl", "1") == "1",
                             user=s("usenet_user") or "", password=self.vault.require("usenet_password", "Usenet password"),
                             connections=parse_connections(s("usenet_connections")))

    def tool(self, name: str) -> str:
        """The path set in Setup, else the bundled copy, else the name for a PATH lookup."""
        if setting := self.store.setting(f"tool_{name}"):
            return setting
        if BUNDLED_TOOLS and (bundled := BUNDLED_TOOLS / (f"{name}.exe" if os.name == "nt" else name)).is_file():
            return str(bundled)
        return name

    def check_tools(self) -> dict[str, str | None]:
        return {
            "ffprobe": media.tool_version([self.tool("ffprobe"), "-version"], r"ffprobe version (\S+)"),
            "7z": media.tool_version([self.tool("7z")], SEVEN_ZIP_BANNER),
            "par2": media.tool_version([self.tool("par2"), "--version"], r"version (\S+)"),
            "nyuu": media.tool_version([self.tool("nyuu"), "--help"], r"Nyuu v(\S+)"),
        }

    def preflight(self) -> dict:
        """Everything a durable job needs, checked before anything is queued."""
        self.vault.check()
        tools = self.check_tools()
        missing = [name for name, version in tools.items() if not version]
        if missing:
            raise UploaderError("Missing tools: " + ", ".join(missing) + ".")
        if tools["nyuu"] != NYUU_VERSION:
            raise UploaderError(f"Nyuu {NYUU_VERSION} is required; found {tools['nyuu']}.")
        probe = self.store.root / ".write-test"
        usenet.write_private(probe, "ok")
        probe.unlink()
        caps = self.forum().ok(self.forum().request("GET", "/capabilities"), "Checking the forum account")
        if "releases:publish" not in caps.get("scopes", []):
            raise UploaderError("This forum key cannot publish releases yet. Publishing needs the Uploader group, which a moderator "
                                "or admin adds from your profile; the API keys section of your Security page on the forum shows what your account can do. "
                                "A full key starts publishing once you are in the group; a read-only key never does.")
        board = self.store.setting("board")
        if board not in [b["slug"] for b in caps.get("boards", [])]:
            raise UploaderError("The configured forum board is not open to this account for publishing.")
        if not self.store.setting("group"):
            raise UploaderError("Choose a newsgroup in setup.")
        return {"tools": tools, "account": caps["accountId"], "boards": caps["boards"]}

    def configure(self, values: dict[str, str], secrets: dict[str, str]) -> None:
        """Save settings and, when given, secrets. Blank secrets keep the stored value."""
        self.vault.check()
        if secrets.get("forum_key") and not secrets["forum_key"].startswith(KEY_PREFIX):
            raise UploaderError(f"That is not a developer key; those start with {KEY_PREFIX}. {KEY_HELP}")
        if "usenet_connections" in values:
            values = {**values, "usenet_connections": str(parse_connections(values["usenet_connections"]))}
        for key, value in values.items():
            self.store.set_setting(key, value)
        for key, value in secrets.items():
            if key in SECRET_SETTINGS and value:
                self.vault.set(key, value)
        self._forum = self._indexes = None
        if self._index is not None:
            self._index = None

    def test_setup(self) -> dict:
        """Check the Usenet server greeting, then the forum account and tools."""
        greeting = usenet.check_nntp(self.server())
        caps = self.forum().ok(self.forum().request("GET", "/capabilities"), "Checking the forum account")
        result = {"greeting": greeting, "boards": caps.get("boards", []), "account": caps.get("accountId"), "tools": self.check_tools()}
        if self.store.setting("board") in [b["slug"] for b in result["boards"]]:
            result.update(self.preflight())
        if self.store.setting("nzbking_user"):
            king = self._nzbking()
            if not king:
                raise UploaderError("Enter the NZBKing password, or clear the username.")
            try:
                king.sign_in()
            except usenet.UsenetError as exc:
                if king.rejected:
                    raise UploaderError("NZBKing refused the login. Check the username and password.") from None
                result["warning"] = f"NZBKing sign-in not checked: {exc}"
        if self.store.setting("group") == OLD_WRONG_GROUP:
            result["warning"] = f"abook.link uses {DEFAULT_GROUP}, not {OLD_WRONG_GROUP}."
        return result

    def preview(self, review: dict, fields: dict, discussion: str | None = None, board: str | None = None) -> dict:
        """Dry-run the forum post with placeholder protected values. Nothing is saved."""
        destination = {"discussionId": discussion} if discussion else {"boardSlug": board or self.store.setting("board")}
        release = {k: v for k, v in fields.items() if isinstance(v, str) and v}
        release["compressedWith"] = "7-Zip"
        if (self.store.setting("publish_after") or "upload") == "upload":
            release = _append_fresh_note(release)
        return self.forum().ok(self.forum().request("POST", "/releases/validate", body={
            "destination": destination, "release": {**release, "searchString": media.new_identifier(),
                                                    "password": media.new_password()}}), "Checking the forum post")

    def binsearch_url(self, job_id: str) -> str:
        """Direct Binsearch search URL for an existing job's upload token and group."""
        job = self.store.get(job_id)
        return usenet.binsearch_url(self._secret(job, "search"), job["data"]["group"])

    def nzbking_url(self, job_id: str) -> str:
        """NZBKing search URL for an existing job's upload token and group."""
        job = self.store.get(job_id)
        return usenet.nzbking_url(self._secret(job, "search"), job["data"]["group"])

    # duplicate checking

    def find_duplicates(self, title: str, author: str = "", series: str = "", *,
                        seed: list[dict] | None = None, limit: int = 8) -> list[dict]:
        """High-recall local duplicate check using /api/abook/v1/books plus any /metadata/search seed hits."""
        forum = self.forum()
        base_url = getattr(forum, "base", FORUM_URL).rstrip("/")
        cleaned, core = clean_title_queries(title)
        surname = author_surname(author)

        merged: dict[str, dict] = {}
        for d in seed or ():
            if not isinstance(d, dict) or not d.get("id"):
                continue
            did = str(d["id"])
            slug = str(d.get("slug") or did)
            board = d.get("board")
            board_name = board.get("name", "") if isinstance(board, dict) else str(board or "")
            merged[did] = {
                "id": did,
                "title": str(d.get("title") or ""),
                "url": str(d.get("url") or f"{base_url}/d/{slug}"),
                "board": board_name,
                "parked": isinstance(board, dict) and bool(board.get("parking")),
                "narrator": str(d.get("narrator") or ""),
                "format": str(d.get("format") or ""),
                "year": str(d.get("year") or ""),
                "score": 0.92,
            }

        queries: list[dict[str, str]] = []
        if len(core) >= 3:
            queries.append({"title": core[:120], "limit": "50"})
        if len(surname) >= 3:
            queries.append({"author": surname[:120], "limit": "50"})
        if series.strip() and len(series.strip()) >= 3:
            queries.append({"series": series.strip()[:120], "limit": "50"})

        candidates: dict[str, dict] = {}
        for query in queries:
            resp = forum.request("GET", "/books", query=query)
            if resp.status != 200:
                continue
            for item in resp.body.get("items") or []:
                if isinstance(item, dict) and item.get("id"):
                    candidates[str(item["id"])] = item

        for did, item in candidates.items():
            book = item.get("book") if isinstance(item.get("book"), dict) else {}
            subject = str(item.get("subject") or "")
            cand_title = str(book.get("title") or subject)
            cand_author = str(book.get("author") or "")
            t_sim = max(_title_similarity(cleaned, cand_title, subject), _title_similarity(core, cand_title, subject))
            a_sim = _author_similarity(author, cand_author, subject)
            if author.strip():
                matched = (t_sim >= 0.65 and a_sim >= 0.45) or (t_sim >= 0.88 and not cand_author)
                score = t_sim * 0.72 + a_sim * 0.28
            else:
                matched = t_sim >= 0.72
                score = t_sim
            if not matched and did not in merged:
                continue
            board = item.get("board") if isinstance(item.get("board"), dict) else {}
            prev_score = merged[did]["score"] if did in merged else 0.0
            merged[did] = {
                "id": did,
                "title": subject or (merged[did]["title"] if did in merged else ""),
                "url": str(item.get("url") or (merged[did]["url"] if did in merged else f"{base_url}/d/{did}")),
                "board": str(board.get("name") or (merged[did]["board"] if did in merged else "")),
                "narrator": str(book.get("narrator") or ""),
                "format": str(book.get("format") or ""),
                "year": str(book.get("year") or ""),
                "score": round(max(score, prev_score), 3),
            }

        ranked = sorted(merged.values(), key=lambda d: (-d["score"], -int(d["id"]) if d["id"].isdigit() else 0))
        return ranked[:limit]

    # prepare

    def prepare(self, title: str, files: list[Path], manual: dict | None = None, choose: int | None = None,
                accept_duplicate: bool = False, discussion: str | None = None, board: str | None = None) -> dict:
        review = self.review(title, files, (manual or {}).get("author") or "")
        fields = self.compose_fields(review, manual, choose, accept_duplicate, discussion)
        return self.create_job(review, fields, discussion, board)

    def review(self, title: str, files: list[Path], author: str = "") -> dict:
        """Read the files and look the book up. Nothing is saved; the Review screen shows the result."""
        info = self.preflight()
        audio = media.inspect(files, self.tool("ffprobe"))
        fields = {"title": title.strip()}
        for key, value in media.book_tags(audio).items():
            fields.setdefault(key, value)
        if author:
            fields["author"] = author
        lookup = self.forum().ok(self.forum().request("GET", "/metadata/search", query={"title": fields["title"], "author": fields.get("author", "")}),
                                 "Looking up the book")
        seed_dups = [d for d in lookup.get("duplicates", []) if isinstance(d, dict)]
        duplicates = self.find_duplicates(fields["title"], fields.get("author", ""), fields.get("series", ""), seed=seed_dups)
        return {
            "account": info["account"],
            "boards": info["boards"],
            "files": [str(t.path) for t in audio.tracks],
            "audio": {"format": audio.format, "duration": audio.duration, "size": audio.size, "tracks": len(audio.tracks)},
            "measured": {k: v for k, v in audio.release_fields().items() if v},
            "fields": fields,
            "suggestions": [s for s in lookup.get("suggestions", []) if isinstance(s, dict)],
            "duplicates": duplicates,
        }

    @staticmethod
    def conflicts(fields: dict, chosen: dict) -> list[str]:
        out = []
        for key in ("author", "narrator"):
            mine, theirs = fields.get(key, ""), str(chosen.get(key) or "")
            if mine and theirs and _fold(mine) != _fold(theirs) and _fold(mine) not in _fold(theirs):
                out.append(key)
        return out

    def compose_fields(self, review: dict, manual: dict | None = None, choose: int | None = None,
                       accept_duplicate: bool = False, discussion: str | None = None) -> dict:
        """Merge file tags, the chosen edition and manual values. Raises when the uploader must decide.

        In manual, None keeps the tag/edition value while "" explicitly clears it.
        """
        fields = dict(review["fields"])
        suggestions, duplicates = review["suggestions"], review["duplicates"]
        if duplicates and not accept_duplicate and not discussion:
            listing = "; ".join(f"{d.get('title')} (discussion {d.get('id')})" for d in duplicates[:6])
            raise UploaderError(f"Likely duplicates exist: {listing}. Use --discussion ID to add a reply, or --accept-duplicate.")
        if len(suggestions) > 1 and choose is None:
            listing = "; ".join(f"[{i}] {s.get('title')} by {s.get('author')} ({s.get('source', '')})" for i, s in enumerate(suggestions[:8]))
            raise UploaderError(f"Several editions match: {listing}. Choose one with --choose N, or --choose -1 for none.")
        if choose is not None:
            chosen = suggestions[choose] if 0 <= choose < len(suggestions) else {}
        else:
            chosen = suggestions[0] if suggestions else {}
        if choose is None and (conflicts := self.conflicts(fields, chosen)):
            raise UploaderError("File tags conflict with the lookup for: " + ", ".join(conflicts) + ". Choose an edition or enter the values.")
        for key in EDITION_FIELDS:
            if not fields.get(key) and chosen.get(key):
                fields[key] = str(chosen[key])
        for key, value in (manual or {}).items():
            if value is None:
                continue
            if value == "":
                fields.pop(key, None)
            else:
                fields[key] = value
        fields.update(review["measured"])  # measured properties always win
        if not fields.get("author"):
            raise UploaderError("Enter the author with --author.")
        return fields

    def create_job(self, review: dict, fields: dict, discussion: str | None = None, board: str | None = None) -> dict:
        """Check the exact forum post with a dry run, then save the job with fresh protected values."""
        identifier, password = media.new_identifier(), media.new_password()
        destination = {"discussionId": discussion} if discussion else {"boardSlug": board or self.store.setting("board")}
        publish_after = self.store.setting("publish_after") or "upload"
        release = {k: v for k, v in fields.items() if isinstance(v, str) and v}
        release["compressedWith"] = "7-Zip"
        validated_release = _append_fresh_note(release) if publish_after == "upload" else release
        dry = self.forum().ok(self.forum().request("POST", "/releases/validate", body={
            "destination": destination, "release": {**validated_release, "searchString": identifier, "password": password}}), "Checking the forum post")

        job_id = self.store.create(fields["title"], {})
        self.vault.set(f"job:{job_id}:search", identifier)
        self.vault.set(f"job:{job_id}:password", password)
        job = self.store.get(job_id)
        job["data"] = {
            "account": review["account"],
            "files": review["files"],
            "audio": review["audio"],
            "release": release,
            "destination": destination,
            "subject": dry["subject"],
            "group": self.store.setting("group"),
            "msgidPrefix": media.new_identifier()[:16],
            "forumKey": str(uuid.uuid4()),
            "publishAfter": publish_after,
            "upload": 0,
            "attempt": 0,
        }
        return self.store.save(job, "draft", "awaiting confirmation")

    # start and resume

    def start(self, job_id: str) -> dict:
        with runner_lock(self.store.root):
            job = self.store.get(job_id)
            if job["state"] not in ("draft", "prepared"):
                raise UploaderError(f"Job {job_id} is {job['state']}; use resume.")
            return self._advance(job)

    def resume(self, job_id: str, *, wait: bool = False, recheck: bool = False) -> dict:
        with runner_lock(self.store.root):
            job = self.store.get(job_id)
            if recheck and (job["state"] in ("waiting_index", "paused", "upload_uncertain") or index_pending(job)):
                job["data"]["recheck"] = True  # ask every index now, whatever its interval
            if recheck and job["state"] in ("waiting_index", "paused"):
                job = self.store.save(job, "waiting_index", "manual recheck", now())
            elif recheck and index_pending(job):
                job = self.store.save(job, job["state"], "manual recheck", now())
            elif recheck and job["state"] == "upload_uncertain":
                job = self._reconcile(job)
            job = self._advance(job)
            while wait and job["state"] in CHECK_STATES and job["next_check_at"]:
                usenet.wait_until(job["next_check_at"])
                job = self._advance(self.store.get(job_id))
            return job

    def due_jobs(self, start: bool = False) -> list[dict]:
        """Jobs the runner can advance now on its own, oldest first. With start, queued jobs that have not uploaded yet too."""
        states = ("ready", "uploading", *(("draft", "prepared") if start else ()))
        # An upload left in "uploading" is due once its process has gone, to be reconciled from its NZB.
        return [j for j in self.store.due(states, now())
                if j["state"] != "uploading" or (self.current is None and not usenet.process_alive(j["data"].get("pid")))]

    def run_queue(self, start: bool = False) -> list[str]:
        """Advance every job with work due, oldest first, one at a time. With start, queued jobs are built, uploaded and
        published in turn. A job that fails keeps its state with the problem as its status and the queue moves on.
        Returns the problems."""
        problems, seen = [], set()
        with runner_lock(self.store.root):
            while job := next((j for j in self.due_jobs(start) if j["id"] not in seen), None):
                seen.add(job["id"])
                self.active_job = job["id"]
                try:
                    self._advance(job)
                except (UploaderError, media.MediaError, usenet.UsenetError, ConnectionError) as exc:
                    job = self.store.get(job["id"])
                    self.store.save(job, None, str(exc), job["next_check_at"])
                    problems.append(f"{job['title']}: {exc}")
                finally:
                    self.active_job = None
        return problems

    def discard(self, job_id: str) -> None:
        """Remove a job that has not started uploading, with its protected values and files."""
        with runner_lock(self.store.root):
            job = self.store.get(job_id)
            if job["state"] not in ("draft", "prepared"):
                raise UploaderError("Only a job that has not started uploading can be removed.")
            for name in ("search", "password"):
                self.vault.delete(f"job:{job_id}:{name}")
            shutil.rmtree(self.store.root / "jobs" / job_id, ignore_errors=True)
            self.store.delete(job_id)

    def _advance(self, job: dict) -> dict:
        """Run each step whose phase was durably recorded, stopping at anything that needs the uploader."""
        while True:
            state = job["state"]
            if state == "draft":
                job = self._package(job)
            elif state == "prepared":
                job = self._upload(job)
            elif state == "uploading":
                # A previous run was interrupted after the upload started.
                job = self._interrupted_upload(job)
            elif state == "waiting_index":
                if job["next_check_at"] and job["next_check_at"] > now():
                    return job
                job = self._check_index(job)
                if job["state"] == "waiting_index":
                    return job
            elif state == "ready":
                job = self.store.save(job, "publishing", "sending the forum post")
            elif state == "publishing":
                job = self._publish(job)
                if job["state"] == "publishing":
                    return job
            elif state in DONE_STATES:
                # Published before an index listed it: the index check carries on until it finds the release or gives up.
                if job["next_check_at"] and job["next_check_at"] <= now():
                    job = self._check_index(job)
                if not job["next_check_at"] and job["data"].get("index"):
                    self._remove_release_files(job)
                return job
            else:
                return job

    def _package(self, job: dict) -> dict:
        self.preflight()
        audio = media.inspect([Path(f) for f in job["data"]["files"]], self.tool("ffprobe"))
        built = media.package(audio, self.store.job_dir(job["id"]), self._secret(job, "search"), self._secret(job, "password"),
                              seven_zip=self.tool("7z"), par2=self.tool("par2"))
        job["data"]["manifest"] = {
            "group": job["data"]["group"],
            "inputs": built.inputs,
            "files": built.files,
            "messageIds": usenet.expected_message_ids(built.files, job["data"]["msgidPrefix"]),
            "forumRequest": {"destination": job["data"]["destination"], "release": job["data"]["release"],
                             "protected": {"searchString": f"vault:job:{job['id']}:search", "password": f"vault:job:{job['id']}:password"}},
        }
        return self.store.save(job, "prepared", "release files built and verified")

    def _secret(self, job: dict, name: str) -> str:
        return self.vault.require(f"job:{job['id']}:{name}", f"protected {name} for this job")

    def _paths(self, job: dict) -> tuple[Path, Path, Path]:
        base = self.store.job_dir(job["id"])
        return base / "release", base / "private" / f"upload-{job['data']['upload']}.json", base / "private" / f"original-{job['data']['upload']}.nzb"

    def _upload(self, job: dict) -> dict:
        release_dir, config_path, nzb_path = self._paths(job)
        server = self.server()
        manifest = job["data"]["manifest"]
        poster = (self.store.setting("poster") or "").strip() or media.new_poster()
        config = usenet.nyuu_config(server, group=manifest["group"], identifier=self._secret(job, "search"),
                                    msgid_prefix=job["data"]["msgidPrefix"], nzb_path=nzb_path, poster=poster)
        usenet.write_private(config_path, json.dumps(config))
        job = self.store.save(job, "uploading", "posting to Usenet")
        try:
            self.current = usenet.NyuuProcess(self.tool("nyuu"), config_path, [release_dir / f["name"] for f in manifest["files"]],
                                              [server.password, server.user], release_dir)
            job["data"]["pid"] = self.current.pid
            self.store.save(job)
            code = self.current.wait()
        finally:
            config_path.unlink(missing_ok=True)
        job["data"]["log"] = list(self.current.lines)[-20:]
        self.current = None
        if code == 0 and nzb_path.exists():
            return self._uploaded(job, nzb_path)
        return self.store.save(job, "upload_uncertain", "Nyuu stopped before confirming every article; reconcile before uploading again")

    def _uploaded(self, job: dict, nzb_path: Path) -> dict:
        nzb = usenet.parse_nzb(nzb_path.read_bytes())
        coverage = usenet.check_coverage(job["data"]["manifest"], [nzb])
        if not coverage.ready:
            return self.store.save(job, "upload_uncertain", "The upload NZB does not cover the release: " + coverage.summary())
        job["data"]["originalNzb"] = str(nzb_path)
        job["data"]["uploadedAt"] = now()
        job["data"]["attempt"] = 0
        if job["data"].get("publishAfter") == "upload":
            return self._publish_unindexed(job, "uploaded; publishing before the index lists it")
        return self.store.save(job, "waiting_index", "uploaded; waiting for the index", now() + 300)

    def _publish_unindexed(self, job: dict, reason: str) -> dict:
        """A confirmed upload is published before any index lists it. The post tells readers so, and the index check
        carries on after publishing. Weaker than index-first: it can't catch a provider that accepted the articles and
        never propagated them, which is what the background check and INDEX_ALERT are for."""
        req_release = job["data"]["manifest"]["forumRequest"]["release"]
        job["data"]["manifest"]["forumRequest"]["release"] = _append_fresh_note(req_release)
        job["data"]["indexStatus"] = "pending"
        return self.store.save(job, "ready", reason)

    def _remove_release_files(self, job: dict) -> None:
        """The release volumes, once the job is published and indexed. The manifest and NZBs stay."""
        shutil.rmtree(self.store.root / "jobs" / job["id"] / "release", ignore_errors=True)

    def _interrupted_upload(self, job: dict) -> dict:
        _, config_path, nzb_path = self._paths(job)
        if usenet.process_alive(job["data"].get("pid")):
            raise UploaderError("The previous upload process is still running.")
        config_path.unlink(missing_ok=True)
        if nzb_path.exists():
            with contextlib.suppress(usenet.UsenetError):
                job = self._uploaded(job, nzb_path)
                if job["state"] != "upload_uncertain":
                    return job
        return self.store.save(job, "upload_uncertain", "The upload was interrupted. Check the index or import an NZB before uploading again")

    def retry_upload(self, job_id: str) -> dict:
        """An explicit decision after a confirmed failure: a new upload with a new release identifier."""
        with runner_lock(self.store.root):
            job = self.store.get(job_id)
            if job["state"] != "upload_uncertain":
                raise UploaderError("Only a job with an uncertain upload can be uploaded again.")
            job["data"]["upload"] += 1
            job["data"]["msgidPrefix"] = media.new_identifier()[:16]
            job["data"]["forumKey"] = str(uuid.uuid4())
            self.vault.set(f"job:{job['id']}:search", media.new_identifier())
            self.vault.set(f"job:{job['id']}:password", media.new_password())
            job = self.store.save(job, "draft", "new release identifier for a second upload")
            return self._advance(job)

    def _query_indexes(self, job: dict) -> tuple[str | None, usenet.Coverage | None, list[Exception]]:
        """Check configured indexers in order; stop on the first complete match. A background check leaves out an index
        that was asked less than its min_interval ago."""
        data = job["data"]
        recheck, checked = data.pop("recheck", False), data.setdefault("indexChecked", {})
        identifier = self._secret(job, "search")
        group = data["group"]
        best: usenet.Coverage | None = None
        errors: list[Exception] = []
        for idx in self.indexes():
            last = checked.get(idx.name, data.get("uploadedAt", 0))
            if not recheck and now() - last < getattr(idx, "min_interval", 0):
                continue
            checked[idx.name] = now()
            try:
                found = idx.find(identifier, group)
            except (usenet.RateLimited, usenet.UsenetError) as exc:
                errors.append(exc)
                continue
            coverage = usenet.check_coverage(data["manifest"], found)
            if coverage.ready:
                return idx.name, coverage, errors
            if best is None or (len(coverage.complete) > len(best.complete) and not coverage.problems):
                best = coverage
        return None, best, errors

    def _check_index(self, job: dict) -> dict:
        """Before publishing, a complete find makes the job ready. A published job keeps its state either way."""
        data = job["data"]
        if not self.indexes():
            data["indexStatus"] = "unavailable"
            return self._not_indexed(job, "No index configured: search NZBKing or Binsearch and run check-nzb", now() + 86400)
        winner, coverage, errors = self._query_indexes(job)
        if winner:
            return self._indexed(job, winner, f"found complete on {winner}")
        data["attempt"] += 1
        if coverage is None:
            data["indexStatus"] = "unavailable"
            limited = [e for e in errors if isinstance(e, usenet.RateLimited)]
            if limited:
                wait_for = min((e.retry_after for e in limited if e.retry_after is not None), default=None)
                return self._not_indexed(job, "index rate limited", now() + usenet.next_check_delay(data["attempt"], wait_for))
            detail = "; ".join(str(e) for e in errors) or "index unreachable"
            return self._not_indexed(job, f"index unavailable: {detail}", now() + usenet.next_check_delay(data["attempt"]))
        data["indexStatus"] = "pending"
        if now() - data.get("uploadedAt", now()) > INDEX_GIVE_UP_DAYS * 86400:
            return self._not_indexed(job, "The index has not shown the complete release. Recheck or import an NZB", None, pause=True)
        return self._not_indexed(job, coverage.summary(), now() + usenet.next_check_delay(data["attempt"]), pause=bool(coverage.problems))

    def _not_indexed(self, job: dict, reason: str, next_check_at: float | None, pause: bool = False) -> dict:
        """Before publishing, wait for the next check, or pause when the uploader must look. A published job keeps its
        state, and its checks stop INDEX_GIVE_UP_DAYS after the upload."""
        if job["state"] in DONE_STATES:
            if now() - job["data"].get("uploadedAt", now()) > INDEX_GIVE_UP_DAYS * 86400:
                next_check_at = None
            return self.store.save(job, job["state"], reason, next_check_at)
        return self.store.save(job, "paused" if pause else "waiting_index", reason, next_check_at)

    def _indexed(self, job: dict, source: str, reason: str) -> dict:
        """The release is confirmed on an index: ready to publish, or, once published, done."""
        job["data"]["index"] = source
        job["data"]["indexStatus"] = "ready"
        return self.store.save(job, job["state"] if job["state"] in DONE_STATES else "ready", reason)

    def _reconcile(self, job: dict) -> dict:
        """Look for an uncertain upload on the index by its exact Message-IDs instead of posting again."""
        if not self.indexes():
            return self.store.save(job, "upload_uncertain", "No index configured: import an NZB from an index search with check-nzb")
        winner, coverage, errors = self._query_indexes(job)
        if winner:
            job["data"]["uploadedAt"] = now()
            return self._indexed(job, winner, f"{winner} shows the complete upload")
        if coverage is None:
            detail = "; ".join(str(e) for e in errors) or "index unreachable"
            return self.store.save(job, "upload_uncertain", f"index unavailable: {detail}")
        return self.store.save(job, "upload_uncertain", "The index does not show the whole upload: " + coverage.summary())

    def check_nzb(self, job_id: str, path: Path, from_index: bool) -> dict:
        """Verify an NZB from another index. Coverage is checked; the origin is the uploader's word."""
        with runner_lock(self.store.root):
            job = self.store.get(job_id)
            if job["state"] not in ("waiting_index", "paused", "upload_uncertain") and not index_pending(job):
                raise UploaderError(f"Job {job_id} is {job['state']}.")
            data = path.read_bytes() if path.stat().st_size <= usenet.MAX_NZB_BYTES else b""
            coverage = usenet.check_coverage(job["data"]["manifest"], [usenet.parse_nzb(data)])
            if not coverage.ready:
                return self.store.save(job, job["state"], "Imported NZB: " + coverage.summary(), job["next_check_at"])
            if job["state"] == "upload_uncertain":
                job["data"]["uploadedAt"] = now()
            if from_index:
                return self._advance(self._indexed(job, "manual", "an independently indexed NZB covers the release"))
            if job["state"] == "upload_uncertain" and job["data"].get("publishAfter") == "upload":
                return self._advance(self._publish_unindexed(job, "an NZB covers the upload"))
            # Recoverable, but readers still need a working search.
            reason = "The NZB covers the release, but only an index search shows readers can find it"
            if job["state"] in DONE_STATES:
                return self.store.save(job, job["state"], reason, job["next_check_at"])
            return self.store.save(job, "waiting_index", reason, now() + 3600)

    def _publish(self, job: dict) -> dict:
        data = job["data"]
        forum = self.forum()
        try:
            caps = forum.request("GET", "/capabilities")
            if caps.status == 401:
                return self.store.save(job, "publishing", "The forum key was rejected. Run setup with a current key for the same account, then resume")
            if caps.status == 200 and caps.body.get("accountId") != data["account"]:
                return self.store.save(job, "error", "The forum key belongs to a different account than this job")
            request = data["manifest"]["forumRequest"]
            if caps.status == 200:
                data["parked"] = any(b.get("parking") and b["slug"] == request["destination"].get("boardSlug") for b in caps.body.get("boards", []))
            body = {"destination": request["destination"],
                    "release": {**request["release"], "searchString": self._secret(job, "search"), "password": self._secret(job, "password")}}
        except ConnectionError:
            return self.store.save(job, "publishing", "The forum is unreachable; the same request will be retried", now() + 300)
        try:
            response = forum.request("POST", "/releases", body=body, headers={"Idempotency-Key": data["forumKey"]})
        except ConnectionError:
            data["outcomeUnknown"] = True  # the post may have been made even though no answer came back
            return self.store.save(job, "publishing", "The forum is unreachable; the same request will be retried", now() + 300)
        if response.status in (200, 201):
            data["receipt"] = response.body
            data.pop("outcomeUnknown", None)
            state = "pending_approval" if response.body.get("moderation") == "pending_approval" else "published"
            # Published before an index listed it: keep checking the index in the background.
            return self.store.save(job, state, response.body.get("url"), None if data.get("index") else now() + 300)
        if response.status >= 500:
            data["outcomeUnknown"] = True
        if response.status == 429 or response.status >= 500:
            return self.store.save(job, "publishing", "The forum is busy; the same request will be retried", now() + (response.retry_after or 300))
        if response.status == 401:
            return self.store.save(job, "publishing", "The forum key was rejected. Run setup with a current key for the same account, then resume")
        error = response.body.get("error") or {}
        message = error.get("message") or f"HTTP {response.status}"
        fields = error.get("fields") or {}
        detail = "; ".join(f"{k}: {v}" for k, v in fields.items()) if isinstance(fields, dict) else ""
        if detail:
            message = f"{message} ({detail})"
        code = response.code or ""
        # After an attempt with no answer, only checks the server makes after its receipt lookup prove nothing was posted.
        if data.get("outcomeUnknown") and not (code.startswith("destination_") or code == "forum_validation"):
            if code in ("access_unavailable", "insufficient_scope"):
                return self.store.save(job, "publishing", f"The forum refused this account for now ({message}). An earlier attempt may "
                                       "already be published, so the same request will be retried, never a new one", now() + 3600)
            return self.store.save(job, "error", f"The forum refused the retry ({message}). An earlier attempt may already be published: "
                                   "check the forum before changing anything")
        data["rejected"] = {"status": response.status, "code": response.code}
        return self.store.save(job, "error", f"The forum did not publish the release: {message}")

    def retarget(self, job_id: str, board: str | None, discussion: str | None) -> dict:
        """After a definite rejection, reuse the Usenet release with a new forum destination and operation ID."""
        with runner_lock(self.store.root):
            job = self.store.get(job_id)
            if job["state"] != "error" or "rejected" not in job["data"]:
                raise UploaderError("Only a job whose forum post was rejected can change destination.")
            destination = {"discussionId": discussion} if discussion else {"boardSlug": board}
            request = job["data"]["manifest"]["forumRequest"]
            self.forum().ok(self.forum().request("POST", "/releases/validate", body={"destination": destination, "release": {
                **request["release"], "searchString": self._secret(job, "search"), "password": self._secret(job, "password")}}), "Checking the new destination")
            request["destination"] = destination
            job["data"]["forumKey"] = str(uuid.uuid4())
            del job["data"]["rejected"]
            job = self.store.save(job, "publishing", "retrying with a new destination")
            return self._advance(job)

    def cancel(self) -> None:
        if self.current is not None:
            self.current.stop()


def index_pending(job: dict) -> bool:
    """Published before an index confirmed it, so an index check or NZB import can still confirm it."""
    return job["state"] in DONE_STATES and not job["data"].get("index")


def index_overdue(job: dict) -> bool:
    """Published before an index listed it, and still not listed INDEX_ALERT_HOURS after the upload."""
    return index_pending(job) and now() - job["data"].get("uploadedAt", now()) > INDEX_ALERT_HOURS * 3600


# Command line --------------------------------------------------------------

NEXT_ACTION = {
    "draft": "start JOB_ID, or run-queue for every queued job, to build and upload the release",
    "prepared": "start JOB_ID to upload",
    "uploading": "resume JOB_ID after the previous run has stopped",
    "upload_uncertain": "resume JOB_ID --recheck to look on the index, check-nzb JOB_ID PATH --from-index, or retry-upload JOB_ID to post again",
    "waiting_index": "resume JOB_ID --wait, resume JOB_ID --recheck, or check-nzb JOB_ID PATH --from-index",
    "paused": "resume JOB_ID --recheck or check-nzb JOB_ID PATH --from-index",
    "ready": "resume JOB_ID to publish",
    "publishing": "resume JOB_ID to retry the same forum request",
    "error": "see the reason; retarget JOB_ID --board SLUG after a rejected post",
}


def describe(job: dict) -> str:
    data = job["data"]
    lines = [f"Job {job['id']}: {job['state']}", f"  Title: {job['title']}"]
    if data.get("subject"):
        lines.append(f"  Subject: {data['subject']}")
    if job.get("reason"):
        lines.append(f"  Status: {job['reason']}")
    if job.get("next_check_at") and job["state"] in CHECK_STATES:
        lines.append(f"  Next check: {iso(job['next_check_at'])}")
    if receipt := data.get("receipt"):
        lines.append(f"  Forum post: {receipt.get('url')} ({receipt.get('moderation')})")
        if data.get("parked"):
            lines.append(f"  Note: {PARKED_NOTE}")
    if index_overdue(job):
        lines.append(f"  Attention: {INDEX_ALERT}")
    if index_pending(job):
        action = "resume JOB_ID --recheck, or check-nzb JOB_ID PATH --from-index" + ("" if job.get("next_check_at") else "; checks have stopped")
    else:
        action = NEXT_ACTION.get(job["state"])
    if action:
        lines.append("  Next: " + action.replace("JOB_ID", job["id"]))
    return "\n".join(lines)


def list_line(job: dict) -> str:
    mark = "!" if job["state"] in ("upload_uncertain", "paused", "error") or index_overdue(job) else " "
    return f"{mark} {job['id']}  {job['state']:<16} {iso(job['updated_at'])}  {job['title']}"


def setup(store: Store, vault: Vault) -> None:
    vault.check()
    ask = lambda label, key, default="": input(f"{label} [{store.setting(key, default) or ''}]: ").strip() or store.setting(key, default) or ""
    values = {
        "forum_url": ask("Forum address", "forum_url", FORUM_URL),
        "usenet_host": ask("Usenet server", "usenet_host"),
        "usenet_port": ask("Usenet TLS port", "usenet_port", "563"),
        "usenet_user": ask("Usenet username", "usenet_user"),
        "usenet_connections": ask("Posting connections (Nyuu adds 1-4 check connections)", "usenet_connections", str(DEFAULT_CONNECTIONS)),
        "group": ask("Newsgroup", "group", DEFAULT_GROUP),
        "poster": input(f"Poster header (leave blank for random per upload) [{store.setting('poster', '') or ''}]: ").strip(),
        "nzbking_user": ask("NZBKing username (optional)", "nzbking_user"),
        "publish_after": ask("Publish after the upload or after the index lists it (upload/index)", "publish_after", "upload"),
    }
    if values["publish_after"] not in ("upload", "index"):
        raise UploaderError("Answer upload or index.")
    for name in ("ffprobe", "7z", "par2", "nyuu"):
        values[f"tool_{name}"] = ask(f"{name} executable", f"tool_{name}", shutil.which(name) or name)
    values["usenet_ssl"] = "1"
    secrets = {key: getpass.getpass(f"{label} (leave blank to keep): ").strip()
               for key, label in (("forum_key", "Forum API key"), ("usenet_password", "Usenet password"),
                                  ("nzbindex_key", "NZBIndex API key (optional; Binsearch works without one)"),
                                  ("nzbking_password", "NZBKing password (optional)"))}
    app = Uploader(store, vault)
    app.configure(values, secrets)
    result = app.test_setup()
    print(f"Usenet server: {result['greeting']}")
    if warning := result.get("warning"):
        print(f"Warning: {warning}")
    boards = result["boards"]
    if not boards:
        raise UploaderError("This account has no forum boards open to API publishing.")
    for i, board in enumerate(boards):
        print(f"  [{i}] {board['name']} ({board['slug']})")
    choice = input("Board number [0]: ").strip() or "0"
    store.set_setting("board", boards[int(choice)]["slug"])
    info = app.preflight()
    print("Tools: " + ", ".join(f"{k} {v}" for k, v in info["tools"].items()))
    print("Setup complete.")


def prepare_folder(app: Uploader, parent: Path, board: str | None = None) -> int:
    """Queue every book in parent. A book that needs a decision is reported and left for prepare."""
    books = media.book_folders(parent)
    if not books:
        raise UploaderError("No subfolder of that folder holds audio files.")
    skipped = 0
    for title, files in books:
        try:
            job = app.prepare(title, files, board=board)
            print(f"{job['id']}  {job['data']['subject']}")
        except (UploaderError, media.MediaError) as exc:
            skipped += 1
            print(f"Skipped {title}: {exc}", file=sys.stderr)
    print(f"Queued {len(books) - skipped} of {len(books)}. Prepare skipped books on their own with prepare, then run run-queue.")
    return 0 if not skipped else 2


def run_queue(app: Uploader, wait: bool) -> int:
    problems = app.run_queue(start=True)
    while wait and (pending := [j["next_check_at"] for j in app.store.latest(1000) if j["state"] in CHECK_STATES and j["next_check_at"]]):
        usenet.wait_until(min(pending))
        problems += app.run_queue()
    for problem in problems:
        print(f"Problem: {problem}", file=sys.stderr)
    jobs = app.store.latest()
    for job in jobs:
        print(list_line(job))
    return 0 if not problems and not any(list_line(j).startswith("!") for j in jobs) else 2


def format_duplicate(dup: dict) -> str:
    bits = [b for b in (dup.get("board"), dup.get("parked") and "parked, not public", dup.get("narrator") and f"Read by {dup['narrator']}", dup.get("format"), dup.get("year")) if b]
    extra = f" [{', '.join(bits)}]" if bits else ""
    return f"#{dup['id']}  {dup['title']}{extra}\n    {dup.get('url', '')}".rstrip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="uploader.py", description="abook release uploader")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup")
    cfg = sub.add_parser("config", help="view or update non-secret settings without rerunning full setup")
    cfg.add_argument("--connections", help=f"posting connections (1-{usenet.MAX_CONNECTIONS}; Nyuu adds 1-4 check connections)")
    cfg.add_argument("--group", help="Usenet newsgroup")
    cfg.add_argument("--board", help="default forum board slug")
    cfg.add_argument("--publish-after", choices=("upload", "index"), dest="publish_after")
    d = sub.add_parser("check-dupes", help="check the forum catalogue for existing releases")
    d.add_argument("--title", required=True)
    d.add_argument("--author", default="")
    d.add_argument("--series", default="")
    d.add_argument("--json", action="store_true", dest="as_json")
    p = sub.add_parser("prepare")
    p.add_argument("--title", required=True)
    p.add_argument("--file", action="append", required=True, type=Path)
    for name in ("author", "narrator", "series", "series-number", "year", "audiobook-copyright",
                 "publisher", "abridged", "tags", "ripper", "proxy-for", "notes", "description", "cover-url", "audible-asin"):
        p.add_argument(f"--{name}")
    p.add_argument("--board", help="board slug to post to instead of the Setup default")
    p.add_argument("--choose", type=int)
    p.add_argument("--accept-duplicate", action="store_true")
    p.add_argument("--discussion")
    pf = sub.add_parser("prepare-folder", help="prepare one job per subfolder, each holding one book's audio")
    pf.add_argument("parent", type=Path)
    pf.add_argument("--board", help="board slug to post to instead of the Setup default")
    sub.add_parser("run-queue", help="build, upload and publish every queued job in turn, and run due index checks").add_argument(
        "--wait", action="store_true", help="then keep running index checks until none is left")
    sub.add_parser("discard", help="remove a job that has not started uploading").add_argument("job")
    for name in ("start", "status"):
        sub.add_parser(name).add_argument("job")
    r = sub.add_parser("resume")
    r.add_argument("job")
    r.add_argument("--wait", action="store_true")
    r.add_argument("--recheck", action="store_true")
    c = sub.add_parser("check-nzb")
    c.add_argument("job")
    c.add_argument("path", type=Path)
    c.add_argument("--from-index", action="store_true", help="the NZB came from a search on an independent index")
    sub.add_parser("retry-upload").add_argument("job")
    t = sub.add_parser("retarget")
    t.add_argument("job")
    group = t.add_mutually_exclusive_group(required=True)
    group.add_argument("--board")
    group.add_argument("--discussion")
    sub.add_parser("list")
    args = parser.parse_args(argv)

    store = Store(data_dir())
    try:
        vault = Vault()
        if args.command == "setup":
            setup(store, vault)
            return 0
        if args.command == "config":
            if args.connections is not None:
                store.set_setting("usenet_connections", str(parse_connections(args.connections)))
            if args.group is not None:
                store.set_setting("group", args.group.strip())
            if args.board is not None:
                store.set_setting("board", args.board.strip())
            if args.publish_after is not None:
                store.set_setting("publish_after", args.publish_after)
            conns = parse_connections(store.setting("usenet_connections"))
            chk = usenet.check_connections(conns)
            print(f"Forum: {store.setting('forum_url', FORUM_URL)}")
            print(f"Board: {store.setting('board', '') or '(not set)'}")
            print(f"Group: {store.setting('group', DEFAULT_GROUP) or DEFAULT_GROUP}")
            print(f"Connections: {conns} posting + {chk} check ({conns + chk} total)")
            print(f"Publish after: {store.setting('publish_after', 'upload') or 'upload'}")
            return 0
        app = Uploader(store, vault)
        if args.command == "check-dupes":
            dupes = app.find_duplicates(args.title, args.author, args.series)
            if args.as_json:
                print(json.dumps(dupes, indent=2))
            elif not dupes:
                print("No existing releases matched.")
            else:
                for dup in dupes:
                    print(format_duplicate(dup))
            return 2 if dupes else 0
        if args.command == "prepare":
            manual = {
                "author": args.author, "narrator": args.narrator, "series": args.series, "seriesNumber": args.series_number,
                "year": args.year, "audiobookCopyright": args.audiobook_copyright, "publisher": args.publisher,
                "abridged": args.abridged, "tags": args.tags, "ripper": args.ripper, "proxyFor": args.proxy_for,
                "notes": args.notes, "description": args.description, "coverUrl": args.cover_url,
                "audibleAsin": args.audible_asin,
            }
            job = app.prepare(args.title, args.file, manual, args.choose, args.accept_duplicate, args.discussion, args.board)
        elif args.command == "prepare-folder":
            return prepare_folder(app, args.parent, args.board)
        elif args.command == "run-queue":
            return run_queue(app, args.wait)
        elif args.command == "discard":
            app.discard(args.job)
            print(f"Removed job {args.job}.")
            return 0
        elif args.command == "start":
            job = app.start(args.job)
        elif args.command == "resume":
            job = app.resume(args.job, wait=args.wait, recheck=args.recheck)
        elif args.command == "check-nzb":
            job = app.check_nzb(args.job, args.path, args.from_index)
        elif args.command == "retry-upload":
            job = app.retry_upload(args.job)
        elif args.command == "retarget":
            job = app.retarget(args.job, args.board, args.discussion)
        elif args.command == "list":
            for job in store.latest():
                print(list_line(job))
            return 0
        else:
            job = store.get(args.job)
        print(describe(job))
        return 0 if job["state"] not in ("error", "upload_uncertain") and not index_overdue(job) else 2
    except (UploaderError, media.MediaError, usenet.UsenetError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped. Run resume to continue.", file=sys.stderr)
        return 130
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
