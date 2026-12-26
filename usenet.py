"""Posting with Nyuu and release discovery through NZB indexes.

Readiness is decided by exact coverage: every archive volume and every recovery
volume must have all of its expected segments, in the configured group, with
the manifest's Message-IDs when the manifest has them. The standalone PAR2
index file may arrive later.
"""

from __future__ import annotations

import collections
import functools
import html
import json
import os
import random
import re
import signal
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

MAX_NZB_BYTES = 8 * 1024 * 1024
MAX_COLLECTIONS = 5
MAX_SEARCH_BYTES = 2 * 1024 * 1024
HTTP_TIMEOUT = 30
NZBINDEX_API = "https://api.nzbindex.com/api"
BINSEARCH_URL = "https://www.binsearch.info"
NZBKING_URL = "https://www.nzbking.com"
_NZBKING_ROW_RE = re.compile(r"<div class='search-result'>")
_NZBKING_SUBJECT_RE = re.compile(r"<div class='search-subject'>(.*?)<br", re.DOTALL)
_NZBKING_ID_RE = re.compile(r'<input\b(?=[^>]*\bname=["\']nzb["\'])[^>]*\bvalue=["\']([0-9a-f]{24})["\']')
_NZBKING_FORM_RE = re.compile(r'<form\b[^>]*action="/signin/".*?</form>', re.DOTALL)
_CSRF_RE = re.compile(r'name="csrfmiddlewaretoken" value="([^"]+)"')
_BINSEARCH_TOKEN_RE = re.compile(r"^[A-Za-z0-9_=-]{8,128}$")
_ROW_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_CHECKBOX_RE = re.compile(r'<input\b[^>]*type=["\']checkbox["\'][^>]*name=["\']([^"\']+)["\']|'
                          r'<input\b[^>]*name=["\']([^"\']+)["\'][^>]*type=["\']checkbox["\']', re.IGNORECASE)
_DETAILS_RE = re.compile(r'href=["\']/details/[^"\']+["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_GROUP_LINK_RE = re.compile(r'href=["\']/search\?[^"\']*\bgroup=([^"&\'#]+)', re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


class UsenetError(Exception):
    """A posting or index problem the uploader can act on."""


class RateLimited(UsenetError):
    def __init__(self, retry_after: int | None):
        super().__init__("The index asked us to slow down.")
        self.retry_after = retry_after


# NZB parsing ---------------------------------------------------------------

@dataclass
class NzbFile:
    subject: str
    groups: list[str]
    segments: dict[int, str]  # part number -> Message-ID without angle brackets

    @property
    def filename(self) -> str | None:
        match = re.search(r'"([^"/\\]+)"', self.subject)
        return match.group(1) if match else None


def _local(tag: str) -> str:
    """An element name without its namespace: indexes write the newzbin namespace as http or https, or omit it."""
    return tag.rsplit("}", 1)[-1]


def parse_nzb(data: bytes) -> list[NzbFile]:
    """Parse an NZB with bounded size and no DTD or entity expansion."""
    if len(data) > MAX_NZB_BYTES:
        raise UsenetError("The NZB is larger than expected.")
    # NZBs carry a public DOCTYPE. Entity declarations and internal subsets are refused.
    lowered = data.lower()
    if b"<!entity" in lowered or re.search(rb"<!doctype[^>\[]*\[", lowered):
        raise UsenetError("The NZB contains entity declarations.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise UsenetError("The NZB is not valid XML.") from exc
    files = []
    for node in root.iter():
        if _local(node.tag) != "file":
            continue
        groups = [g.text.strip() for g in node.iter() if _local(g.tag) == "group" and g.text]
        segments: dict[int, str] = {}
        for seg in node.iter():
            if _local(seg.tag) != "segment" or not seg.text:
                continue
            try:
                number = int(seg.get("number", "0"))
            except ValueError:
                continue
            msgid = seg.text.strip().strip("<>")
            if number > 0 and msgid:
                segments[number] = msgid
        files.append(NzbFile(subject=node.get("subject", ""), groups=groups, segments=segments))
    return files


# Coverage ----------------------------------------------------------------

@dataclass
class Coverage:
    ready: bool
    complete: list[str] = field(default_factory=list)
    missing: dict[str, list[int]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if self.problems:
            return "; ".join(self.problems)
        if self.ready:
            return "all archive and recovery volumes are complete"
        gaps = [f"{name} missing parts {_ranges(parts)}" for name, parts in sorted(self.missing.items())]
        return "; ".join(gaps) or "nothing found yet"


def _ranges(parts: list[int]) -> str:
    out, start, prev = [], None, None
    for p in sorted(parts):
        if start is None:
            start = prev = p
        elif p == prev + 1:
            prev = p
        else:
            out.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = p
    if start is not None:
        out.append(f"{start}-{prev}" if start != prev else str(start))
    return ",".join(out)


def check_coverage(manifest: dict, nzbs: list[list[NzbFile]]) -> Coverage:
    """Compare one or more NZBs, possibly split collections of one release, with the manifest."""
    expected = {f["name"]: f for f in manifest["files"]}
    group = manifest["group"]
    msgids = manifest.get("messageIds") or {}
    seen: dict[str, dict[int, str]] = collections.defaultdict(dict)
    problems = []
    for nzb in nzbs:
        for entry in nzb:
            name = entry.filename
            if name not in expected:
                problems.append("the NZB contains a file that is not part of this release")
                continue
            if group not in entry.groups:
                problems.append(f"{name} was found outside {group}")
                continue
            parts = expected[name]["parts"]
            for number, msgid in entry.segments.items():
                if number > parts:
                    problems.append(f"{name} has an unexpected segment {number}")
                    continue
                known = msgids.get(name, {}).get(str(number))
                if known is not None and known != msgid:
                    problems.append(f"{name} segment {number} has a foreign Message-ID")
                    continue
                if seen[name].get(number, msgid) != msgid:
                    problems.append(f"{name} segment {number} appears with two Message-IDs")
                    continue
                seen[name][number] = msgid
    if problems:
        return Coverage(ready=False, problems=sorted(set(problems)))

    coverage = Coverage(ready=False)
    for name, info in expected.items():
        missing = [n for n in range(1, info["parts"] + 1) if n not in seen.get(name, {})]
        if missing:
            coverage.missing[name] = missing
        else:
            coverage.complete.append(name)
    required = [n for n, f in expected.items() if f["kind"] in ("archive", "recovery")]
    coverage.ready = all(n not in coverage.missing for n in required)
    return coverage


def message_ids(nzb: list[NzbFile]) -> dict[str, dict[str, str]]:
    return {f.filename: {str(n): m for n, m in f.segments.items()} for f in nzb if f.filename}


# Indexes -----------------------------------------------------------------

def _http_get(url: str, limit: int, accept: str, open_=None, data: bytes | None = None, headers: dict | None = None) -> bytes:
    request = urllib.request.Request(url, data, {"User-Agent": "abook-release-uploader/1", "Accept": accept, **(headers or {})})
    open_ = open_ or functools.partial(urllib.request.urlopen, context=ssl.create_default_context())
    try:
        with open_(request, timeout=HTTP_TIMEOUT) as response:
            data = response.read(limit + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 429 or exc.code == 503:
            retry = exc.headers.get("Retry-After", "")
            raise RateLimited(int(retry) if retry.isdigit() else None) from None
        raise UsenetError(f"The index returned HTTP {exc.code}.") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UsenetError("The index is unreachable.") from exc
    if len(data) > limit:
        raise UsenetError("The index response was larger than expected.")
    return data


def _get(url: str, limit: int) -> bytes:
    return _http_get(url, limit, "application/json")


def _get_html(url: str, limit: int) -> bytes:
    return _http_get(url, limit, "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")


class NzbIndex:
    """Client for the documented NZBIndex API. The key travels as the `key` query parameter."""

    name = "NZBIndex"

    def __init__(self, key: str, base: str = NZBINDEX_API, fetch=_get):
        self.key, self.base, self.fetch = key, base.rstrip("/"), fetch

    def _url(self, path: str, **params) -> str:
        query = urllib.parse.urlencode({**params, "key": self.key}, doseq=True)
        return f"{self.base}{path}?{query}"

    def search(self, identifier: str, group: str) -> list[dict]:
        data = json.loads(self.fetch(self._url("/search", q=identifier, groups=group, max=25, sort="agedesc"), MAX_SEARCH_BYTES))
        if data.get("error"):
            raise UsenetError("The index reported an error.")
        items = (data.get("data") or {}).get("content") or []
        # Exact-token matches in the configured group only.
        return [i for i in items if identifier in str(i.get("name", "")) and group in (i.get("groups") or [])][:MAX_COLLECTIONS]

    def nzb(self, collection_id: str) -> bytes:
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", collection_id):
            raise UsenetError("The index returned an unexpected collection ID.")
        return self.fetch(self._url(f"/download/{collection_id}.nzb"), MAX_NZB_BYTES)

    def find(self, identifier: str, group: str) -> list[list[NzbFile]]:
        return [parse_nzb(self.nzb(item["id"])) for item in self.search(identifier, group)]


def binsearch_url(identifier: str, group: str, base: str = BINSEARCH_URL) -> str:
    """Direct Binsearch search link filtered to the release group."""
    return f"{base.rstrip('/')}/search?" + urllib.parse.urlencode({"q": identifier, "group": group})


def nzbking_url(identifier: str, group: str) -> str:
    """NZBKing search link for an upload token in the release group."""
    return f"{NZBKING_URL}/search/?" + urllib.parse.urlencode({"q": f'"{identifier}"', "gr": group})


class NzbKing:
    """NZBKing client. Searching is public, but NZBs need a free account, so it signs in only once a release is listed."""

    name = "NZBKing"
    min_interval = 1800  # seconds between background checks of one release, counted from its upload

    def __init__(self, username: str, password: str, fetch=None):
        self.username, self.password = username, password
        self.rejected = False  # a refused login is not tried again until Setup changes
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()),
                                             urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        self.fetch = fetch or (lambda url, limit, data=None, headers=None: _http_get(url, limit, "*/*", opener.open, data, headers))

    def sign_in(self) -> None:
        if self.rejected:
            raise UsenetError("NZBKing refused the login. Check it in Setup.")
        page = self.fetch(f"{NZBKING_URL}/signin.html", MAX_SEARCH_BYTES).decode("utf-8", "replace")
        form = _NZBKING_FORM_RE.search(page)
        token = _CSRF_RE.search(form.group(0)) if form else None
        if not token:
            raise UsenetError("NZBKing did not return a readable sign-in page.")
        data = urllib.parse.urlencode({"csrfmiddlewaretoken": html.unescape(token.group(1)), "currenturl": "",
                                       "user": self.username, "current-password": self.password}).encode()
        reply = self.fetch(f"{NZBKING_URL}/signin/", MAX_SEARCH_BYTES, data,
                           {"Origin": NZBKING_URL, "Referer": f"{NZBKING_URL}/signin.html"})
        try:
            status = json.loads(reply)["status"]
        except (ValueError, KeyError, TypeError):
            raise UsenetError("NZBKing did not return a readable sign-in reply.") from None
        if status == 3:
            raise UsenetError("NZBKing could not sign in just now.")
        if status not in (0, 1):
            self.rejected = True
            raise UsenetError("NZBKing refused the login. Check it in Setup.")

    def _rows(self, identifier: str, group: str) -> tuple[list[str], bool]:
        """Result rows naming the identifier, and whether NZBKing saw us as signed in."""
        page = self.fetch(nzbking_url(identifier, group), MAX_SEARCH_BYTES).decode("utf-8", "replace")
        if 'id="qSimple"' not in page:
            raise UsenetError("NZBKing did not return a readable search page.")
        rows = []
        for row in _NZBKING_ROW_RE.split(page)[1:]:
            subject = _NZBKING_SUBJECT_RE.search(row)
            if subject and identifier in html.unescape(_TAG_RE.sub("", subject.group(1))):
                rows.append(row)
        return rows, 'href="/signin.html"' not in page

    def search(self, identifier: str, group: str) -> list[str]:
        rows, signed_in = self._rows(identifier, group)
        if rows and not signed_in:
            self.sign_in()
            rows, signed_in = self._rows(identifier, group)
            if not signed_in:
                raise UsenetError("NZBKing did not keep the sign-in.")
        ids = [match.group(1) for row in rows if (match := _NZBKING_ID_RE.search(row))]
        if rows and not ids:
            raise UsenetError("NZBKing lists the release but offers no NZB.")
        return list(dict.fromkeys(ids))[:MAX_COLLECTIONS]

    def find(self, identifier: str, group: str) -> list[list[NzbFile]]:
        return [parse_nzb(self.fetch(f"{NZBKING_URL}/nzb:{cid}/", MAX_NZB_BYTES)) for cid in self.search(identifier, group)]


class Binsearch:
    """Keyless discovery client for Binsearch's search and NZB download endpoints."""

    name = "Binsearch"

    def __init__(self, base: str = BINSEARCH_URL, fetch=_get_html):
        self.base, self.fetch = base.rstrip("/"), fetch

    def search(self, identifier: str, group: str) -> list[str]:
        raw = self.fetch(binsearch_url(identifier, group, self.base), MAX_SEARCH_BYTES).decode("utf-8", "replace")
        if "binsearch" not in raw.lower() and "<form" not in raw.lower():
            raise UsenetError("Binsearch did not return a readable search page.")
        matches: list[str] = []
        seen: set[str] = set()
        for row in _ROW_RE.findall(raw):
            cb = _CHECKBOX_RE.search(row)
            if not cb:
                continue
            token = (cb.group(1) or cb.group(2) or "").strip()
            if not _BINSEARCH_TOKEN_RE.fullmatch(token) or token in seen:
                continue
            details = _DETAILS_RE.search(row)
            subject = html.unescape(_TAG_RE.sub("", details.group(1))) if details else ""
            groups = [urllib.parse.unquote(html.unescape(g)).strip() for g in _GROUP_LINK_RE.findall(row)]
            if identifier in subject and group in groups:
                seen.add(token)
                matches.append(token)
                if len(matches) >= MAX_COLLECTIONS:
                    break
        return matches

    def nzb(self, identifier: str, collection_id: str) -> bytes:
        if not _BINSEARCH_TOKEN_RE.fullmatch(collection_id):
            raise UsenetError("Binsearch returned an unexpected collection ID.")
        query = urllib.parse.urlencode({"q": identifier, collection_id: "on"})
        return self.fetch(f"{self.base}/nzb?{query}", MAX_NZB_BYTES)

    def find(self, identifier: str, group: str) -> list[list[NzbFile]]:
        return [parse_nzb(self.nzb(identifier, cid)) for cid in self.search(identifier, group)]


def next_check_delay(attempt: int, retry_after: int | None = None) -> int:
    """Back off with jitter from a few minutes to an hourly check, honoring Retry-After."""
    base = min(3600, 180 * (2 ** min(attempt, 5)))
    delay = int(base * random.uniform(0.8, 1.2))
    return max(delay, retry_after or 0, 60)


# Nyuu --------------------------------------------------------------------

DEFAULT_CONNECTIONS = 12
MAX_CONNECTIONS = 50


def check_connections(posting: int) -> int:
    """Scale STAT check connections with posting concurrency so verification keeps pace on high-RTT links."""
    return min(4, max(1, posting // 4))

@dataclass
class Server:
    host: str
    port: int
    ssl: bool
    user: str
    password: str
    connections: int = DEFAULT_CONNECTIONS


def nyuu_config(server: Server, *, group: str, identifier: str, msgid_prefix: str, nzb_path: Path, poster: str) -> dict:
    """Options for Nyuu's --config file. Credentials live only in this private file."""
    return {
        "host": server.host,
        "port": server.port,
        "ssl": server.ssl,
        "user": server.user,
        "password": server.password,
        "connections": server.connections,
        "groups": group,
        "from": poster,
        "subject": identifier + ' [{0filenum}/{files}] - "{filename}" yEnc ({part}/{parts}) {filesize}',
        "message-id": msgid_prefix + "-{0filenum}-{0part}@abook.invalid",
        "keep-message-id": True,
        "timeout": "60s",
        # With deterministic Message-IDs, retrying a timed-out POST triggers 441 435 when the server accepted it.
        # Handing timed-out posts to the STAT checker confirms accepted articles and reposts missing ones.
        "on-post-timeout": ["ignore"],
        "check-connections": check_connections(server.connections),
        "check-tries": 3,
        "check-post-tries": 2,
        "out": str(nzb_path),
        "overwrite": True,
        # Plain log lines: the stderr indicators draw for a terminal and print nothing into a pipe.
        "progress": "log:10s",
        "log-level": 3,
    }


def expected_message_ids(files: list[dict], msgid_prefix: str) -> dict[str, dict[str, str]]:
    """The deterministic Message-IDs the config above produces, for files in posting order."""
    width = max(1, len(str(len(files))))
    out = {}
    for index, info in enumerate(files, 1):
        part_width = max(1, len(str(info["parts"])))
        out[info["name"]] = {str(p): f"{msgid_prefix}-{index:0{width}d}-{p:0{part_width}d}@abook.invalid" for p in range(1, info["parts"] + 1)}
    return out


def write_private(path: Path, data: str) -> None:
    """Write a file readable only by the current user."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(data)
    if os.name != "nt" and (path.stat().st_mode & 0o077):
        raise UsenetError("Could not restrict permissions on the upload settings file.")


class NyuuProcess:
    """One Nyuu run with a bounded, redacted progress buffer."""

    def __init__(self, nyuu: str, config_path: Path, files: list[Path], secrets: list[str], cwd: Path):
        self.secrets = [s for s in secrets if s]
        self.lines: collections.deque[str] = collections.deque(maxlen=200)
        creation = {"start_new_session": True} if os.name != "nt" else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
        self.process = subprocess.Popen(
            [nyuu, "--config", str(config_path), "--", *[str(f) for f in files]],
            cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **creation,
        )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def redact(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "***")
        return text

    def _read(self) -> None:
        assert self.process.stdout is not None
        buffer = b""
        try:
            while chunk := self.process.stdout.read(512):
                buffer += chunk
                *lines, buffer = re.split(rb"[\r\n]", buffer)
                for line in lines:
                    if line.strip():
                        self.lines.append(self.redact(line.decode("utf-8", "replace"))[:300])
            if buffer.strip():
                self.lines.append(self.redact(buffer.decode("utf-8", "replace"))[:300])
        finally:
            self.process.stdout.close()

    @property
    def pid(self) -> int:
        return self.process.pid

    def wait(self, timeout: float | None = None) -> int:
        code = self.process.wait(timeout)
        self.reader.join(5)
        return code

    def stop(self) -> None:
        """Stop the local process. Articles the server already accepted stay posted."""
        if self.process.poll() is not None:
            return
        try:
            if os.name != "nt":
                os.killpg(self.process.pid, signal.SIGTERM)
            else:
                self.process.send_signal(signal.CTRL_BREAK_EVENT)
            self.process.wait(10)
        except (subprocess.TimeoutExpired, ProcessLookupError, OSError):
            self.process.kill()


def process_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        result = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=False,
                                stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        return str(pid) in result.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def check_nntp(server: Server, timeout: int = 15) -> str:
    """Open a connection and read the server greeting, with normal certificate validation."""
    try:
        sock = socket.create_connection((server.host, server.port), timeout=timeout)
        if server.ssl:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=server.host)
        with sock:
            greeting = sock.recv(512).decode("latin1", "replace").strip()
    except ssl.SSLCertVerificationError as exc:
        raise UsenetError("The Usenet server's TLS certificate could not be verified.") from exc
    except OSError as exc:
        raise UsenetError("Could not connect to the Usenet server.") from exc
    if not greeting.startswith(("200", "201")):
        raise UsenetError("The Usenet server did not accept the connection.")
    return greeting.split("\n", 1)[0][:120]


def wait_until(deadline: float) -> None:
    while (left := deadline - time.time()) > 0:
        time.sleep(min(left, 30))
