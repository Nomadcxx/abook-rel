"""Headless uploader checks with generated audio and loopback or injected transports.

Run from this folder: python3 -m unittest discover -p 'test_*.py'
Set ABOOK_NYUU to a Nyuu 0.4.2 executable to include the local NNTP fixture check.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import desktop  # noqa: E402
import media  # noqa: E402
import uploader  # noqa: E402
import usenet  # noqa: E402

HAVE_MEDIA_TOOLS = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "7z", "par2"))
NYUU = os.environ.get("ABOOK_NYUU", "")
SECRET_USER = "synthetic-user-4417"
SECRET_PASS = "synthetic-pass-9921"


def tone(path: Path, seconds: float = 2, rate: int = 44100, tags: dict | None = None,
         bitrate: str | None = None, chapters: int = 0) -> Path:
    codec = ["-c:a", "aac", "-b:a", bitrate or "48k"] if path.suffix in (".m4b", ".m4a") else ["-c:a", "libmp3lame", "-b:a", bitrate or "64k"]
    meta = [arg for k, v in (tags or {}).items() for arg in ("-metadata", f"{k}={v}")]
    fmt = ["-f", "mp4"] if path.suffix in (".m4b", ".m4a") else []
    extra_in = []
    chap_file = None
    if chapters > 0:
        chap_file = path.with_suffix(".ffmeta")
        step = max(1, int((seconds * 1000) // chapters))
        lines = [";FFMETADATA1"]
        for i in range(chapters):
            lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={i * step}", f"END={(i + 1) * step}", f"title=Chapter {i + 1}"]
        chap_file.write_text("\n".join(lines) + "\n")
        extra_in = ["-i", str(chap_file), "-map_metadata", "1"]
    try:
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}:sample_rate={rate}",
                        *extra_in, *codec, *meta, *fmt, str(path)], check=True)
    finally:
        if chap_file and chap_file.exists():
            chap_file.unlink()
    return path


# Media -------------------------------------------------------------------

@unittest.skipUnless(HAVE_MEDIA_TOOLS, "needs ffmpeg, ffprobe, 7z and par2")
class MediaTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, os.name == "nt")  # a stopped stand-in can hold its folder on Windows

    def test_accented_tags_and_file_names_survive(self):
        with tempfile.TemporaryDirectory() as folder:
            book = tone(Path(folder) / "José – Träume.m4b", 2, tags={"album": "Träume – Où?", "artist": "José Ángel", "composer": "Łukasz Čapek"})
            tags = media.probe(book).tags
        self.assertEqual((tags["album"], tags["artist"], tags["composer"]), ("Träume – Où?", "José Ángel", "Łukasz Čapek"))

    def test_clean_m4b_with_chapters_and_clean_publisher(self):
        book = tone(self.dir / "book.m4b", 4, chapters=3, tags={
            "album": "Synthetic Book", "artist": "Ada Writer", "composer": "Sam Reader",
            "date": "2021", "copyright": "©2021 Ada Writer (P)2024 Tantor Media",
        })
        audio = media.inspect([book])
        self.assertEqual(audio.format, "M4B")
        self.assertEqual(len(audio.tracks), 1)
        self.assertGreater(audio.duration, 3.5)
        self.assertEqual(audio.chapters, 3)
        tags = media.book_tags(audio)
        self.assertEqual((tags["title"], tags["author"], tags["narrator"], tags["year"]), ("Synthetic Book", "Ada Writer", "Sam Reader", "2021"))
        self.assertEqual(tags.get("audiobookCopyright"), "2024")
        self.assertNotIn("publisher", tags, "copyright string must not pollute publisher")
        rel = audio.release_fields()
        self.assertEqual(rel["fileCount"], "1")
        self.assertEqual(rel["chapters"], "3")

    def test_multi_part_m4b_and_multi_disc_mp3_are_accepted(self):
        p2 = tone(self.dir / "Part 2.m4b", 2, chapters=2, tags={"album": "Big Book (Part 2)"})
        p1 = tone(self.dir / "Part 1.m4b", 2, chapters=2, tags={"album": "Big Book (Part 1)"})
        audio = media.inspect([p2, p1])
        self.assertEqual(audio.format, "M4B")
        self.assertEqual([t.path.name for t in audio.tracks], ["Part 1.m4b", "Part 2.m4b"])
        self.assertEqual(audio.chapters, 4)
        self.assertEqual(media.book_tags(audio)["title"], "Big Book")

        d1 = tone(self.dir / "01.mp3", 1, tags={"album": "Series Book (Disc 1)", "disc": "1/2", "track": "1/1"})
        d2 = tone(self.dir / "02.mp3", 1, tags={"album": "Series Book (Disc 2)", "disc": "2/2", "track": "1/1"})
        mp3_set = media.inspect([d2, d1])
        self.assertEqual([t.path.name for t in mp3_set.tracks], ["01.mp3", "02.mp3"])

    def test_mp3_set_uses_track_numbers_over_filenames(self):
        names = {"b.mp3": 1, "a.mp3": 2, "c.mp3": 3}
        files = [tone(self.dir / n, 1, tags={"track": f"{t}/3", "album": "Set"}) for n, t in names.items()]
        audio = media.inspect(files)
        self.assertEqual([t.path.name for t in audio.tracks], ["b.mp3", "a.mp3", "c.mp3"])

    def test_mp3_set_without_tags_uses_natural_order_and_weighted_bitrate(self):
        files = [
            tone(self.dir / "Track 10.mp3", 4, bitrate="128k"),
            tone(self.dir / "Track 2.mp3", 4, bitrate="128k"),
            tone(self.dir / "Track 1.mp3", 1, bitrate="32k"),
        ]
        audio = media.inspect(files)
        self.assertEqual([t.path.name for t in audio.tracks], ["Track 1.mp3", "Track 2.mp3", "Track 10.mp3"])
        reported = int(audio.release_fields()["bitrate"].split()[0])
        self.assertGreater(reported, 90, "short low-bitrate intro track must not dominate reported bitrate")

    def test_rejects_mixed_broken_and_inconsistent_input(self):
        m4b = tone(self.dir / "a.m4b", 1, tags={"album": "Book A"})
        other_book = tone(self.dir / "e.m4b", 1, tags={"album": "Book B"})
        mp3 = tone(self.dir / "b.mp3", 1)
        broken = self.dir / "c.mp3"
        broken.write_bytes(b"not audio" * 100)
        other_rate = tone(self.dir / "d.mp3", 1, rate=22050)
        for files in ([m4b, mp3], [mp3, broken], [mp3, other_rate], [mp3, mp3], [m4b, other_book], []):
            with self.subTest(files=[f.name for f in files]), self.assertRaises(media.MediaError):
                media.inspect(files)

    def test_read_only_audio_is_packed_and_stays_read_only(self):
        book = tone(self.dir / "book.m4b", 2)
        book.chmod(0o444)
        self.addCleanup(book.chmod, 0o644)
        media.package(media.inspect([book]), self.dir, media.new_identifier(), media.new_password())
        self.assertFalse((self.dir / "stage").exists())
        self.assertFalse(book.stat().st_mode & 0o222)

    def test_package_parity_and_password_stays_off_argv(self):
        book = tone(self.dir / ("Book; Part 1.m4b" if os.name == "nt" else "Book: Part 1.m4b"), 2)  # no colons in Windows names
        audio = media.inspect([book])
        identifier, password = media.new_identifier(), media.new_password()
        seen = []
        real = subprocess.run

        def record(argv, **kwargs):
            seen.append((list(argv), dict(kwargs.get("env") or {})))
            return real(argv, **kwargs)

        with mock.patch("media.subprocess.run", side_effect=record):
            built = media.package(audio, self.dir, identifier, password)
        self.assertFalse(any(password in " ".join(argv) or password in json.dumps(env) for argv, env in seen))
        kinds = sorted({f["kind"] for f in built.files})
        self.assertEqual(kinds, ["archive", "par2-index", "recovery"])
        self.assertTrue(all(identifier in f["name"] for f in built.files))
        self.assertEqual(built.inputs[0]["sha256"], media.sha256(book))
        out = self.dir / "extract"
        first = sorted((self.dir / "release").glob("*.7z.001"))[0]
        subprocess.run(["7z", "x", "-y", f"-o{out}", str(first)], input=password + "\n", text=True, capture_output=True, check=True)
        extracted = list(out.rglob("*.m4b"))
        self.assertEqual(len(extracted), 1)
        self.assertEqual(media.sha256(extracted[0]), media.sha256(book))
        self.assertNotIn(":", extracted[0].name)


# Coverage ------------------------------------------------------------------

def manifest(parts=(3, 3, 2, 2, 2, 1)) -> dict:
    names = ["rel.7z.001", "rel.7z.002", "rel.7z.003", "rel.vol00+01.par2", "rel.vol01+02.par2", "rel.par2"]
    kinds = ["archive", "archive", "archive", "recovery", "recovery", "par2-index"]
    files = [{"name": n, "kind": k, "parts": p, "size": p * 1000} for n, k, p in zip(names, kinds, parts)]
    return {"group": "alt.binaries.test", "files": files, "messageIds": usenet.expected_message_ids(files, "pfx")}


def nzb_xml(m: dict, *, skip: set[tuple[str, int]] = frozenset(), only: set[str] | None = None, group="alt.binaries.test",
            foreign: tuple[str, int] | None = None) -> bytes:
    files = []
    for f in m["files"]:
        if only is not None and f["name"] not in only:
            continue
        segs = []
        for p in range(1, f["parts"] + 1):
            if (f["name"], p) in skip:
                continue
            msgid = "evil@example" if foreign == (f["name"], p) else m["messageIds"][f["name"]][str(p)]
            segs.append(f'<segment bytes="1000" number="{p}">{msgid}</segment>')
        files.append(f'<file poster="x" date="1" subject="rel [1/6] - &quot;{f["name"]}&quot; yEnc (1/{f["parts"]})">'
                     f'<groups><group>{group}</group></groups><segments>{"".join(segs)}</segments></file>')
    return ('<?xml version="1.0" encoding="utf-8"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">' + "".join(files) + "</nzb>").encode()


class CoverageTest(unittest.TestCase):
    def check(self, *nzbs, m=None):
        m = m or manifest()
        return usenet.check_coverage(m, [usenet.parse_nzb(n) for n in nzbs])

    def test_143_of_144_missing_only_base_par2_is_ready(self):
        m = manifest()
        result = self.check(nzb_xml(m, skip={("rel.par2", 1)}), m=m)
        self.assertTrue(result.ready, result.summary())
        self.assertEqual(result.missing, {"rel.par2": [1]})

    def test_143_of_144_missing_an_archive_segment_waits(self):
        m = manifest()
        result = self.check(nzb_xml(m, skip={("rel.7z.002", 2)}), m=m)
        self.assertFalse(result.ready)
        self.assertEqual(result.missing, {"rel.7z.002": [2]})
        self.assertIn("rel.7z.002 missing parts 2", result.summary())

    def test_missing_recovery_volume_waits(self):
        m = manifest()
        self.assertFalse(self.check(nzb_xml(m, skip={("rel.vol01+02.par2", 1)}), m=m).ready)

    def test_wrong_group_and_foreign_ids_are_rejected(self):
        m = manifest()
        self.assertTrue(self.check(nzb_xml(m, group="alt.binaries.other"), m=m).problems)
        foreign = self.check(nzb_xml(m, foreign=("rel.7z.001", 1)), m=m)
        self.assertFalse(foreign.ready)
        self.assertIn("foreign", foreign.summary())

    def test_release_split_over_collections(self):
        m = manifest()
        half = {"rel.7z.001", "rel.7z.002", "rel.par2"}
        rest = {f["name"] for f in m["files"]} - half
        self.assertTrue(self.check(nzb_xml(m, only=half), nzb_xml(m, only=rest), m=m).ready)

    def test_without_message_ids_segments_still_count(self):
        m = manifest()
        bare = {**m, "messageIds": {}}
        self.assertTrue(self.check(nzb_xml(m), m=bare).ready)

    def test_nzb_parser_accepts_the_standard_doctype(self):
        m = manifest()
        body = nzb_xml(m).replace(b"<nzb ", b'<!DOCTYPE nzb PUBLIC "-//newzBin//DTD NZB 1.1//EN" "http://www.newzbin.com/DTD/nzb/nzb-1.1.dtd">\n<nzb ', 1)
        self.assertTrue(self.check(body, m=m).ready)

    def test_nzb_parser_accepts_binsearch_https_namespace(self):
        m = manifest()
        body = nzb_xml(m).replace(b"http://www.newzbin.com/DTD/2003/nzb", b"https://www.newzbin.com/DTD/2003/nzb")
        self.assertIn(b"https://www.newzbin.com", body)
        self.assertTrue(self.check(body, m=m).ready)

    def test_nzb_parser_refuses_entities_and_size(self):
        with self.assertRaises(usenet.UsenetError):
            usenet.parse_nzb(b'<?xml version="1.0"?><!DOCTYPE nzb [<!ENTITY a "aaaa">]><nzb>&a;</nzb>')
        with self.assertRaises(usenet.UsenetError):
            usenet.parse_nzb(b"<nzb>" + b" " * (usenet.MAX_NZB_BYTES + 1))

    def test_backoff_is_bounded_and_honors_retry_after(self):
        delays = [usenet.next_check_delay(a) for a in range(20)]
        self.assertTrue(all(60 <= d <= 4320 for d in delays))
        self.assertGreaterEqual(usenet.next_check_delay(0, retry_after=900), 900)


class NzbIndexTest(unittest.TestCase):
    def test_search_filters_exact_token_and_group_and_fetches_nzbs(self):
        m = manifest()
        calls = []

        def fetch(url, limit):
            calls.append(url)
            if "/search?" in url:
                return json.dumps({"error": False, "data": {"content": [
                    {"id": "11111111-1111-1111-1111-111111111111", "name": "rel token123 [1/6]", "groups": ["alt.binaries.test"]},
                    {"id": "22222222-2222-2222-2222-222222222222", "name": "token123", "groups": ["alt.binaries.other"]},
                    {"id": "33333333-3333-3333-3333-333333333333", "name": "different", "groups": ["alt.binaries.test"]},
                ]}}).encode()
            return nzb_xml(m)

        index = usenet.NzbIndex("api-key", fetch=fetch)
        found = index.find("token123", "alt.binaries.test")
        self.assertEqual(len(found), 1)
        self.assertTrue(usenet.check_coverage(m, found).ready)
        self.assertIn("key=api-key", calls[0])
        self.assertIn("groups=alt.binaries.test", calls[0])
        self.assertTrue(calls[1].startswith("https://api.nzbindex.com/api/download/11111111-1111-1111-1111-111111111111.nzb?"))

    def test_rate_limit_carries_retry_after(self):
        def fetch(url, limit):
            raise usenet.RateLimited(120)

        with self.assertRaises(usenet.RateLimited) as caught:
            usenet.NzbIndex("k", fetch=fetch).search("x", "g")
        self.assertEqual(caught.exception.retry_after, 120)

    def test_default_group_and_binsearch_url(self):
        self.assertEqual(uploader.DEFAULT_GROUP, "alt.binaries.mp3.abooks")
        self.assertEqual(usenet.binsearch_url("abc123", uploader.DEFAULT_GROUP),
                         "https://www.binsearch.info/search?q=abc123&group=alt.binaries.mp3.abooks")
        self.assertEqual(usenet.nzbking_url("abc123", uploader.DEFAULT_GROUP),
                         "https://www.nzbking.com/search/?q=%22abc123%22&gr=alt.binaries.mp3.abooks")


class FakeNzbKing:
    """NZBKing's pages as fetched on 2026-12-26, cut down to what the client reads."""

    def __init__(self, listed=True, status=0):
        self.listed, self.status, self.signed_in, self.calls = listed, status, False, []

    def __call__(self, url, limit, data=None, headers=None):
        path = url.removeprefix(usenet.NZBKING_URL)
        self.calls.append(path.split("?")[0])
        if path == "/signin.html":
            return b'''<form method="post" action="/signin/" class="modal-form">
                <input type="hidden" name="csrfmiddlewaretoken" value="csrf1"></form>'''
        if path == "/signin/":
            self.form = dict(urllib.parse.parse_qsl(data.decode()))
            self.signed_in = self.status in (0, 1)
            return json.dumps({"status": self.status}).encode()
        if path.startswith("/nzb:"):
            return nzb_xml(manifest())
        row = """<div class='search-result'><div class='search-select'>%s</div>
            <div class='search-subject'>%s - &quot;rel.7z.001&quot; yEnc <br> parts: 6/6</div></div>"""
        box = lambda i: f'<input type="checkbox" name="nzb" value="{i * 24}">' if self.signed_in else ""
        rows = row % (box("a"), "token123") + row % (box("b"), "different") if self.listed else ""
        account = "" if self.signed_in else '<a href="/signin.html" id="signin">Sign in</a>'
        return f'{account}<input id="qSimple" />{rows}'.encode()


class NzbKingTest(unittest.TestCase):
    def test_signs_in_once_and_fetches_only_the_matching_nzb(self):
        site = FakeNzbKing()
        king = usenet.NzbKing("me", "secret", fetch=site)
        found = king.find("token123", "alt.binaries.test")
        self.assertTrue(usenet.check_coverage(manifest(), found).ready)
        self.assertEqual(site.calls, ["/search/", "/signin.html", "/signin/", "/search/", f"/nzb:{'a' * 24}/"])
        self.assertEqual((site.form["user"], site.form["current-password"], site.form["csrfmiddlewaretoken"]), ("me", "secret", "csrf1"))
        site.calls.clear()
        king.find("token123", "alt.binaries.test")
        self.assertEqual(site.calls, ["/search/", f"/nzb:{'a' * 24}/"])

    def test_unlisted_release_needs_no_sign_in(self):
        site = FakeNzbKing(listed=False)
        self.assertEqual(usenet.NzbKing("me", "secret", fetch=site).find("token123", "alt.binaries.test"), [])
        self.assertEqual(site.calls, ["/search/"])

    def test_refused_login_is_not_retried(self):
        site = FakeNzbKing(status=2)
        king = usenet.NzbKing("me", "wrong", fetch=site)
        for _ in range(2):
            with self.assertRaisesRegex(usenet.UsenetError, "refused the login"):
                king.find("token123", "alt.binaries.test")
        self.assertEqual(site.calls.count("/signin/"), 1)

    def test_unreadable_page_raises_usenet_error(self):
        king = usenet.NzbKing("me", "secret", fetch=lambda url, limit, data=None, headers=None: b"Just a moment...")
        with self.assertRaises(usenet.UsenetError):
            king.search("token123", "alt.binaries.test")


class BinsearchTest(unittest.TestCase):
    def test_search_filters_exact_token_and_group_and_fetches_nzb(self):
        m = manifest()
        calls = []
        search_html = """<!DOCTYPE html><html><title>Binsearch</title><body>
        <form action="/nzb" method="GET"><table>
        <tr><td>1.</td><td><input type="checkbox" class="mx-2" name="YzRkNGY5MTgtN2VkYy0zOGRj"/></td>
            <td><a href="/details/YzRkNGY5MTgtN2VkYy0zOGRj">token123 [01/06] - &quot;rel.7z.001&quot;</a>
            <a href="/search?group=alt.binaries.test">alt.binaries.test</a></td></tr>
        <tr><td>2.</td><td><input type="checkbox" name="wronggroup123456"/></td>
            <td><a href="/details/wronggroup123456">token123 [01/06]</a>
            <a href="/search?group=alt.binaries.other">alt.binaries.other</a></td></tr>
        <tr><td>3.</td><td><input type="checkbox" name="unrelated123456"/></td>
            <td><a href="/details/unrelated123456">somethingelse [01/06]</a>
            <a href="/search?group=alt.binaries.test">alt.binaries.test</a></td></tr>
        </table></form></body></html>""".encode()

        def fetch(url, limit):
            calls.append(url)
            if "/search?" in url:
                return search_html
            return nzb_xml(m).replace(b"http://www.newzbin.com/DTD/2003/nzb", b"https://www.newzbin.com/DTD/2003/nzb")

        bs = usenet.Binsearch(fetch=fetch)
        found = bs.find("token123", "alt.binaries.test")
        self.assertEqual(len(found), 1)
        self.assertTrue(usenet.check_coverage(m, found).ready)
        self.assertEqual(calls[0], "https://www.binsearch.info/search?q=token123&group=alt.binaries.test")
        self.assertEqual(calls[1], "https://www.binsearch.info/nzb?q=token123&YzRkNGY5MTgtN2VkYy0zOGRj=on")

    def test_unreadable_page_raises_usenet_error(self):
        bs = usenet.Binsearch(fetch=lambda url, limit: b"<html><body>Just a moment...</body></html>")
        with self.assertRaises(usenet.UsenetError):
            bs.search("token123", "alt.binaries.test")


# Workflow ----------------------------------------------------------------

FAKE_NYUU = textwrap.dedent(r'''
    #!/usr/bin/env python3
    import json, os, sys, time, math
    log = os.environ["FAKE_NYUU_LOG"]
    args = sys.argv[1:]
    if args and args[0] == "--help":
        with open(log, "a") as fh:
            fh.write(json.dumps({"argv": sys.argv, "env": dict(os.environ)}) + "\n")
        print("Nyuu v0.4.2")
        sys.exit(0)
    config = json.load(open(args[args.index("--config") + 1]))
    with open(log, "a") as fh:
        fh.write(json.dumps({"argv": sys.argv, "env": dict(os.environ), "from": config.get("from"), "groups": config.get("groups")}) + "\n")
    files = args[args.index("--") + 1:]
    mode = os.environ.get("FAKE_NYUU_MODE", "ok")
    print("Posting with user " + config["user"] + " and " + config["password"], flush=True)
    if mode == "hang":
        time.sleep(60)
    if mode == "crash":
        sys.exit(3)
    width = len(str(len(files)))
    out = ['<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">']
    for i, path in enumerate(files, 1):
        name = os.path.basename(path)
        parts = max(1, math.ceil(os.path.getsize(path) / (700 * 1024)))
        pw = len(str(parts))
        segs = "".join('<segment bytes="1" number="%d">%s</segment>' % (p, config["message-id"].replace("{0filenum}", str(i).zfill(width)).replace("{0part}", str(p).zfill(pw))) for p in range(1, parts + 1))
        out.append('<file poster="x" date="1" subject="%s [%d/%d] - &quot;%s&quot; yEnc (1/%d)"><groups><group>%s</group></groups><segments>%s</segments></file>' % ("id", i, len(files), name, parts, config["groups"], segs))
    out.append("</nzb>")
    open(config["out"], "w").write("".join(out))
''').lstrip()


class MemoryKeyring:
    priority = 1

    def __init__(self):
        self.values = {}

    def get_password(self, service, name):
        return self.values.get((service, name))

    def set_password(self, service, name, value):
        self.values[(service, name)] = value

    def delete_password(self, service, name):
        self.values.pop((service, name), None)


class FakeForum:
    """Loopback stand-in for the developer API. It keeps receipts by idempotency key like the server."""

    base = "https://forum.invalid"

    def __init__(self):
        self.account = "41"
        self.calls = []
        self.receipts = {}
        self.drop_next_publish = False
        self.reject_next_publish = None
        self.key_status = 200
        self.duplicates = []
        self.catalogue: list[dict] = []
        self.suggestions = [{"title": "Synthetic Book", "author": "Ada Writer", "narrator": "Sam Reader",
                             "year": "2020", "publisher": "Tantor Audio", "abridged": "No", "tags": "Sci-Fi",
                             "coverUrl": "https://covers.invalid/1.jpg", "audibleAsin": "B000000001", "source": "test"}]
        self.moderation = "published"
        self.parking = []
        self.scopes = ["catalogue:read", "releases:publish"]

    def request(self, method, path, *, query=None, body=None, headers=None):
        self.calls.append({"method": method, "path": path, "query": query, "body": json.loads(json.dumps(body)) if body else None, "headers": headers or {}})
        if self.key_status != 200:
            return uploader.ForumResponse(self.key_status, {"error": {"code": "invalid_key", "message": "bad key"}})
        if path == "/capabilities":
            return uploader.ForumResponse(200, {"accountId": self.account, "scopes": self.scopes,
                                                "boards": [{"slug": "fiction", "name": "Fiction"}, {"slug": "horror", "name": "Horror"}, *self.parking]})
        if path == "/books":
            q = query or {}
            items = list(self.catalogue)
            for field in ("title", "author", "series"):
                if needle := (q.get(field) or "").lower():
                    items = [i for i in items if needle in i.get("subject", "").lower()]
            return uploader.ForumResponse(200, {"items": items, "nextBefore": None})
        if path == "/metadata/search":
            return uploader.ForumResponse(200, {"suggestions": self.suggestions, "duplicates": self.duplicates})
        if path == "/releases/validate":
            return uploader.ForumResponse(200, {"valid": True, "subject": f"{body['release']['author']} - {body['release']['title']}", "destination": body["destination"]})
        if path == "/releases":
            key = headers["Idempotency-Key"]
            if self.reject_next_publish:
                rejection, self.reject_next_publish = self.reject_next_publish, None
                if isinstance(rejection, tuple) and len(rejection) == 3:
                    status, code, fields = rejection
                elif isinstance(rejection, tuple):
                    status, code, fields = rejection[0], rejection[1], None
                else:
                    status, code, fields = rejection, "destination_disabled", None
                err = {"code": code, "message": "Refused."}
                if fields:
                    err["fields"] = fields
                return uploader.ForumResponse(status, {"error": err})
            fresh = key not in self.receipts
            if fresh:
                self.receipts[key] = {"discussionId": str(100 + len(self.receipts)), "postId": "9", "postNumber": 1,
                                      "url": "https://forum.invalid/d/100", "moderation": self.moderation}
            if self.drop_next_publish:
                self.drop_next_publish = False
                raise ConnectionError("lost response")
            return uploader.ForumResponse(201 if fresh else 200, self.receipts[key])
        return uploader.ForumResponse(404, {})

    def ok(self, response, action):
        return uploader.Forum.ok(self, response, action)


class FakeIndex:
    name = "Fake index"

    def __init__(self, name: str = "Fake index"):
        self.name = name
        self.nzbs = []
        self.calls = 0
        self.error = None

    def find(self, identifier, group):
        self.calls += 1
        if self.error:
            raise self.error
        return [usenet.parse_nzb(n) for n in self.nzbs]


class WorkflowBase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, os.name == "nt")  # a stopped stand-in can hold its folder on Windows
        self.book = tone(self.dir / "book.m4b", 3, tags={"album": "Synthetic Book", "artist": "Ada Writer", "composer": "Sam Reader"})
        nyuu = self.dir / ("nyuu.py" if os.name == "nt" else "nyuu")
        nyuu.write_text(FAKE_NYUU)
        nyuu.chmod(0o755)
        if os.name == "nt":  # Windows runs no script by its first line
            nyuu = self.dir / "nyuu.cmd"
            nyuu.write_text(f'@"{sys.executable}" "%~dp0nyuu.py" %*\n')
        self.log = self.dir / "nyuu.log"
        os.environ["FAKE_NYUU_LOG"] = str(self.log)
        os.environ.pop("FAKE_NYUU_MODE", None)
        self.store = uploader.Store(self.dir / "home")
        self.addCleanup(self.store.close)
        # Most checks here follow the index-first flow; PublishOnUploadTest covers the default.
        for key, value in {"forum_url": "https://forum.invalid", "usenet_host": "news.invalid", "usenet_port": "563", "usenet_user": SECRET_USER,
                           "group": "alt.binaries.test", "board": "fiction", "tool_nyuu": str(nyuu), "publish_after": "index"}.items():
            self.store.set_setting(key, value)
        self.vault = uploader.Vault(MemoryKeyring())
        self.vault.set("usenet_password", SECRET_PASS)
        self.vault.set("forum_key", "abook_synthetic")
        self.forum, self.index = FakeForum(), FakeIndex()
        self.app = uploader.Uploader(self.store, self.vault, forum=self.forum, index=self.index)

    def publishes(self):
        return [c for c in self.forum.calls if c["path"] == "/releases"]

    def nyuu_runs(self):
        if not self.log.exists():
            return []
        return [r for r in map(json.loads, self.log.read_text().splitlines()) if "--config" in r["argv"]]

    def prepared(self, **kwargs):
        return self.app.prepare("Synthetic Book", [self.book], **kwargs)

    def index_original(self, job):
        self.index.nzbs = [Path(self.store.get(job["id"])["data"]["originalNzb"]).read_bytes()]


@unittest.skipUnless(HAVE_MEDIA_TOOLS, "needs ffmpeg, ffprobe, 7z and par2")
class WorkflowTest(WorkflowBase):
    def test_full_job_publishes_once_and_keeps_secrets_out_of_the_database_and_argv(self):
        job = self.prepared(choose=0)
        self.assertEqual((job["state"], job["data"]["publishAfter"]), ("draft", "index"))
        job = self.app.start(job["id"])
        self.assertEqual(job["state"], "waiting_index")
        self.assertEqual(len(self.nyuu_runs()), 1)
        self.assertRegex(self.nyuu_runs()[0]["from"], r"^[a-z0-9]{10} <[a-z0-9]{10}@usenet\.invalid>$")
        self.assertEqual(self.app.binsearch_url(job["id"]),
                         f"https://www.binsearch.info/search?q={self.vault.get('job:' + job['id'] + ':search')}&group=alt.binaries.test")
        self.assertEqual(self.app.nzbking_url(job["id"]),
                         f"https://www.nzbking.com/search/?q=%22{self.vault.get('job:' + job['id'] + ':search')}%22&gr=alt.binaries.test")
        self.index_original(job)
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual(job["state"], "published", job["reason"])
        publishes = [c for c in self.forum.calls if c["path"] == "/releases"]
        self.assertEqual(len(publishes), 1)
        release = publishes[0]["body"]["release"]
        search, password = self.vault.get(f"job:{job['id']}:search"), self.vault.get(f"job:{job['id']}:password")
        self.assertEqual((release["searchString"], release["password"]), (search, password))
        self.assertEqual(release["duration"], "0h 00m")
        self.assertEqual(release["narrator"], "Sam Reader")
        self.assertEqual(release["abridged"], "No")
        self.assertEqual(release["tags"], "Sci-Fi")
        self.assertEqual(release["publisher"], "Tantor Audio")
        self.assertEqual(release["coverUrl"], "https://covers.invalid/1.jpg")
        self.assertEqual(release["audibleAsin"], "B000000001")
        # The search identifier is part of the outer file names; the forum request keeps vault references.
        db = (self.dir / "home" / "jobs.sqlite").read_bytes()
        for secret in (password, SECRET_PASS, "abook_synthetic"):
            self.assertNotIn(secret.encode(), db)
        frozen = self.store.get(job["id"])["data"]["manifest"]["forumRequest"]
        self.assertEqual(frozen["protected"], {"searchString": f"vault:job:{job['id']}:search", "password": f"vault:job:{job['id']}:password"})
        self.assertNotIn(search, json.dumps(frozen))
        run = self.nyuu_runs()[0]
        flat = json.dumps(run)
        self.assertNotIn(SECRET_PASS, flat)
        self.assertNotIn(SECRET_USER, json.dumps(run["argv"]))
        self.assertFalse(list((self.dir / "home").rglob("upload-*.json")), "the Nyuu config is removed")
        self.assertTrue(all(SECRET_PASS not in line and SECRET_USER not in line for line in self.store.get(job["id"])["data"]["log"]))
        if os.name != "nt":  # Windows protects the profile folder with access lists instead
            self.assertEqual(oct((self.dir / "home").stat().st_mode & 0o777), "0o700")
            self.assertEqual(oct((self.dir / "home" / "jobs.sqlite").stat().st_mode & 0o777), "0o600")

    def test_cleared_fields_stay_cleared_and_board_override_applies(self):
        self.forum.suggestions = [{
            "title": "Synthetic Book", "author": "Ada Writer", "narrator": "Sam Reader",
            "series": "Wrong Series", "seriesNumber": "9", "year": "1999", "description": "Wrong blurb",
            "abridged": "No", "tags": "Wrong Tag", "source": "test",
        }]
        job = self.prepared(
            choose=0,
            manual={"series": "", "seriesNumber": "", "year": "", "description": "", "tags": "", "proxyFor": "Chev"},
            board="horror",
        )
        release = job["data"]["release"]
        for cleared in ("series", "seriesNumber", "year", "description", "tags"):
            self.assertNotIn(cleared, release)
        self.assertEqual(release["proxyFor"], "Chev")
        self.assertEqual(job["data"]["destination"], {"boardSlug": "horror"})

    def test_default_indexes_use_binsearch_and_fallback_from_nzbindex(self):
        bare = uploader.Uploader(self.store, self.vault, forum=self.forum)
        self.assertEqual([type(i) for i in bare.indexes()], [usenet.Binsearch])
        self.vault.set("nzbindex_key", "nzbi-key")
        bare._indexes = None
        self.assertEqual([type(i) for i in bare.indexes()], [usenet.NzbIndex, usenet.Binsearch])
        bare.configure({"nzbking_user": "me"}, {"nzbking_password": "secret"})
        self.assertEqual([type(i) for i in bare.indexes()], [usenet.NzbKing, usenet.NzbIndex, usenet.Binsearch])
        self.assertEqual(self.vault.get("nzbking_password"), "secret")
        self.assertIsNone(self.store.setting("nzbking_password"))
        bare.configure({"nzbking_user": ""}, {})
        self.assertEqual([type(i) for i in bare.indexes()], [usenet.NzbIndex, usenet.Binsearch])

        job = self.app.start(self.prepared(choose=0)["id"])
        original = Path(self.store.get(job["id"])["data"]["originalNzb"]).read_bytes()
        primary = FakeIndex("NZBIndex")
        primary.error = usenet.UsenetError("down")
        secondary = FakeIndex("Binsearch")
        secondary.nzbs = [original]
        self.app._index = None
        self.app._indexes = [primary, secondary]
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual((job["state"], job["data"]["index"]), ("published", "Binsearch"))
        self.assertEqual((primary.calls, secondary.calls), (1, 1))

    def test_background_checks_ask_nzbking_at_most_every_half_hour(self):
        king, other = FakeIndex("NZBKing"), FakeIndex("Binsearch")
        king.min_interval = usenet.NzbKing.min_interval
        self.app._index, self.app._indexes = None, [king, other]
        job = self.app.start(self.prepared(choose=0)["id"])
        self.assertEqual((job["state"], king.calls, other.calls), ("waiting_index", 0, 0))

        def background(**shift):
            job = self.store.get(shift.pop("id"))
            for name, seconds in shift.items():
                if name == "uploaded":
                    job["data"]["uploadedAt"] -= seconds
                else:
                    job["data"]["indexChecked"]["NZBKing"] -= seconds
            self.store.save(job, job["state"], "", 0)
            self.app.resume(job["id"])
            return king.calls, other.calls

        self.assertEqual(background(id=job["id"]), (0, 1))
        self.assertEqual(background(id=job["id"], uploaded=1800), (1, 2))
        self.assertEqual(background(id=job["id"]), (1, 3))
        self.assertEqual(background(id=job["id"], checked=1800), (2, 4))
        self.app.resume(job["id"], recheck=True)  # Check again asks NZBKing straight away
        self.assertEqual((king.calls, other.calls), (3, 5))
        self.assertEqual(background(id=job["id"]), (3, 6))

    def test_setup_warns_on_old_wrong_group(self):
        self.store.set_setting("group", uploader.OLD_WRONG_GROUP)
        with mock.patch.object(uploader.usenet, "check_nntp", return_value="200 news.invalid ready"):
            result = self.app.test_setup()
        self.assertIn(uploader.DEFAULT_GROUP, result.get("warning", ""))

    def test_setup_stops_on_a_refused_nzbking_login_but_not_on_an_outage(self):
        self.store.set_setting("nzbking_user", "me")
        site = FakeNzbKing(status=2)
        with mock.patch.object(uploader.usenet, "check_nntp", return_value="200 news.invalid ready"), \
                mock.patch.object(self.app, "_nzbking", side_effect=lambda: usenet.NzbKing("me", "secret", fetch=site)):
            with self.assertRaisesRegex(uploader.UploaderError, "refused the login"):
                self.app.test_setup()
            site.status = 3
            self.assertIn("NZBKing sign-in not checked", self.app.test_setup()["warning"])

    def test_reopening_the_store_moves_off_the_old_wrong_group(self):
        self.store.set_setting("group", uploader.OLD_WRONG_GROUP)
        store = uploader.Store(self.dir / "home")
        self.addCleanup(store.close)
        self.assertEqual(store.setting("group"), uploader.DEFAULT_GROUP)

    def test_lost_forum_response_retries_the_same_request(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        self.index_original(job)
        self.forum.drop_next_publish = True
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual(job["state"], "publishing")
        job = self.app.resume(job["id"])
        self.assertEqual(job["state"], "published")
        publishes = [c for c in self.forum.calls if c["path"] == "/releases"]
        self.assertEqual(len(publishes), 2)
        self.assertEqual(publishes[0]["headers"]["Idempotency-Key"], publishes[1]["headers"]["Idempotency-Key"])
        self.assertEqual(publishes[0]["body"], publishes[1]["body"])
        self.assertEqual(len(self.forum.receipts), 1)

    def test_delayed_index_waits_without_extra_checks(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        self.assertGreater(job["next_check_at"], time.time())
        self.app.resume(job["id"])
        self.assertEqual(self.index.calls, 0)
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual((job["state"], self.index.calls), ("waiting_index", 1))
        self.assertIn("missing parts", job["reason"])
        self.assertGreater(job["next_check_at"], time.time() + 59)

    def test_index_outage_with_independent_import(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        self.index.error = usenet.UsenetError("down")
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual(job["state"], "waiting_index")
        self.assertIn("index unavailable", job["reason"])
        original = Path(self.store.get(job["id"])["data"]["originalNzb"])
        imported = self.dir / "binsearch.nzb"
        imported.write_bytes(original.read_bytes())
        job = self.app.check_nzb(job["id"], imported, from_index=True)
        self.assertEqual(job["state"], "published")

    def test_original_nzb_alone_does_not_publish(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        original = Path(self.store.get(job["id"])["data"]["originalNzb"])
        job = self.app.check_nzb(job["id"], original, from_index=False)
        self.assertEqual(job["state"], "waiting_index")
        self.assertFalse([c for c in self.forum.calls if c["path"] == "/releases"])

    def test_interrupted_upload_never_posts_twice(self):
        job = self.prepared(choose=0)
        os.environ["FAKE_NYUU_MODE"] = "crash"
        job = self.app.start(job["id"])
        self.assertEqual(job["state"], "upload_uncertain")
        os.environ["FAKE_NYUU_MODE"] = "ok"
        job = self.app.resume(job["id"])
        self.assertEqual(job["state"], "upload_uncertain")
        self.assertEqual(len(self.nyuu_runs()), 1)
        first_search = self.vault.get(f"job:{job['id']}:search")
        job = self.app.retry_upload(job["id"])
        self.assertEqual(job["state"], "waiting_index")
        self.assertEqual(len(self.nyuu_runs()), 2)
        self.assertNotEqual(self.vault.get(f"job:{job['id']}:search"), first_search)

    def test_uncertain_upload_is_reconciled_from_the_index(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        original = Path(self.store.get(job["id"])["data"]["originalNzb"]).read_bytes()
        job = self.store.save(job, "upload_uncertain", "simulated failed acknowledgement")
        self.index.nzbs = []
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual(job["state"], "upload_uncertain")
        self.index.nzbs = [original]
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual(job["state"], "published")
        self.assertEqual(len(self.nyuu_runs()), 1)

    def test_index_status_distinguishes_pending_unavailable_and_ready(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        self.assertEqual(self.app.resume(job["id"], recheck=True)["data"]["indexStatus"], "pending")
        self.index.error = usenet.RateLimited(900)
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual(job["data"]["indexStatus"], "unavailable")
        self.assertGreaterEqual(job["next_check_at"], time.time() + 899)

    def test_crash_while_uploading_is_reconciled_from_the_nzb(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        # Simulate a crash after Nyuu finished but before the phase was saved.
        job = self.store.save(job, "uploading", "posting to Usenet")
        job = self.app.resume(job["id"])
        self.assertEqual(job["state"], "waiting_index")
        self.assertEqual(len(self.nyuu_runs()), 1)

    def test_crash_after_packaging_and_before_upload_resumes(self):
        job = self.prepared(choose=0)
        with mock.patch.object(self.app, "_upload", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.app.start(job["id"])
        self.assertEqual(self.store.get(job["id"])["state"], "prepared")
        job = self.app.resume(job["id"])
        self.assertEqual(job["state"], "waiting_index")
        self.assertEqual(len(self.nyuu_runs()), 1)

    def test_second_runner_and_cancellation(self):
        job = self.prepared(choose=0)
        with uploader.runner_lock(self.store.root), self.assertRaises(uploader.UploaderError):
            self.app.start(job["id"])
        os.environ["FAKE_NYUU_MODE"] = "hang"
        done = {}
        worker = threading.Thread(target=lambda: done.setdefault("job", self.app.start(job["id"])))
        worker.start()
        for _ in range(200):
            if self.app.current is not None:
                break
            time.sleep(0.05)
        time.sleep(0.3)
        self.app.cancel()
        worker.join(30)
        self.assertEqual(done["job"]["state"], "upload_uncertain")
        os.environ["FAKE_NYUU_MODE"] = "ok"
        self.assertEqual(self.app.resume(job["id"])["state"], "upload_uncertain")
        self.assertEqual(len(self.nyuu_runs()), 1)

    def test_setup_refuses_a_key_that_is_not_a_developer_key(self):
        with self.assertRaises(uploader.UploaderError) as caught:
            self.app.configure({"group": "alt.binaries.other"}, {"forum_key": "x" * 40})  # shaped like a Flarum or invite key
        self.assertIn("abook_", str(caught.exception))
        self.assertIn("API keys", str(caught.exception))
        self.assertEqual(self.vault.get("forum_key"), "abook_synthetic")
        self.assertEqual(self.store.setting("group"), "alt.binaries.test")

    def test_setup_explains_a_key_that_cannot_publish(self):
        self.forum.scopes = ["catalogue:read"]
        with mock.patch.object(uploader.usenet, "check_nntp", return_value="200 news.invalid ready"):
            with self.assertRaises(uploader.UploaderError) as caught:
                self.app.test_setup()
        self.assertIn("Uploader group", str(caught.exception))

    def test_rotated_key_and_rejected_publish(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        self.index_original(job)
        self.forum.key_status = 401
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual(job["state"], "publishing")
        self.assertIn("rejected", job["reason"])
        self.forum.key_status = 200
        self.forum.reject_next_publish = 403
        job = self.app.resume(job["id"])
        self.assertEqual(job["state"], "error")
        first_key = job["data"]["forumKey"]
        job = self.app.retarget(job["id"], "horror", None)
        self.assertEqual(job["state"], "published")
        self.assertNotEqual(job["data"]["forumKey"], first_key)

    def test_refusal_after_a_lost_response_never_publishes_twice(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        self.index_original(job)
        self.forum.drop_next_publish = True  # the post commits but the response is lost
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual(job["state"], "publishing")
        self.forum.reject_next_publish = (403, "access_unavailable")  # e.g. rank dropped meanwhile
        job = self.app.resume(job["id"])
        self.assertEqual(job["state"], "publishing")
        self.assertIsNotNone(job["next_check_at"])
        with self.assertRaisesRegex(uploader.UploaderError, "rejected"):
            self.app.retarget(job["id"], "horror", None)
        job = self.app.resume(job["id"])  # access is back: the same key returns the original receipt
        self.assertEqual(job["state"], "published")
        self.assertEqual(len(self.forum.receipts), 1)
        keys = {c["headers"]["Idempotency-Key"] for c in self.forum.calls if c["path"] == "/releases"}
        self.assertEqual(len(keys), 1)

    def test_conflict_after_a_lost_response_stops_without_a_new_destination(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        self.index_original(job)
        self.forum.drop_next_publish = True
        job = self.app.resume(job["id"], recheck=True)
        self.forum.reject_next_publish = (409, "idempotency_conflict")
        job = self.app.resume(job["id"])
        self.assertEqual(job["state"], "error")
        self.assertNotIn("rejected", job["data"])
        with self.assertRaisesRegex(uploader.UploaderError, "rejected"):
            self.app.retarget(job["id"], "horror", None)

    def test_rejected_publish_reports_validation_fields(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        self.index_original(job)
        self.forum.reject_next_publish = (422, "forum_validation", {"title": "Rejected by forum validation."})
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual(job["state"], "error")
        self.assertIn("title: Rejected by forum validation.", job["reason"])

    def test_a_different_account_cannot_publish_the_job(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        self.index_original(job)
        self.forum.account = "99"
        self.assertEqual(self.app.resume(job["id"], recheck=True)["state"], "error")
        self.assertFalse([c for c in self.forum.calls if c["path"] == "/releases"])

    def test_pending_moderation_is_reported(self):
        self.forum.moderation = "pending_approval"
        job = self.app.start(self.prepared(choose=0)["id"])
        self.index_original(job)
        self.assertEqual(self.app.resume(job["id"], recheck=True)["state"], "pending_approval")

    def test_prepare_stops_for_duplicates_editions_and_conflicts(self):
        self.forum.duplicates = [{"id": "5", "title": "Ada Writer - Synthetic Book"}]
        with self.assertRaisesRegex(uploader.UploaderError, "duplicates"):
            self.prepared()
        self.forum.duplicates = []
        self.forum.suggestions = self.forum.suggestions * 2
        with self.assertRaisesRegex(uploader.UploaderError, "editions"):
            self.prepared()
        self.forum.suggestions = [{"title": "Synthetic Book", "author": "Someone Else"}]
        with self.assertRaisesRegex(uploader.UploaderError, "conflict"):
            self.prepared()
        job = self.prepared(manual={"author": "Ada Writer"}, choose=-1)
        self.assertEqual(job["data"]["release"]["author"], "Ada Writer")
        self.assertEqual(job["data"]["destination"], {"boardSlug": "fiction"})

    def test_insecure_credential_store_is_refused(self):
        class PlaintextKeyring(MemoryKeyring):
            pass

        PlaintextKeyring.__module__ = "keyrings.alt.file"
        with self.assertRaises(uploader.UploaderError):
            uploader.Vault(PlaintextKeyring()).check()
        failing = MemoryKeyring()
        failing.priority = 0
        with self.assertRaises(uploader.UploaderError):
            uploader.Vault(failing).check()

        class Chainer(MemoryKeyring):
            def __init__(self, backends):
                super().__init__()
                self.backends = backends

        with self.assertRaises(uploader.UploaderError):
            uploader.Vault(Chainer([failing, PlaintextKeyring()])).check()
        uploader.Vault(Chainer([failing, MemoryKeyring()])).check()


class DuplicateCheckTest(WorkflowBase):
    def setUp(self):
        super().setUp()
        self.forum.catalogue = [
            {
                "id": "501",
                "url": "https://abook.link/d/501-way-of-kings",
                "subject": "Brandon Sanderson - Stormlight Archive 01 - The Way of Kings (2010)",
                "board": {"slug": "fantasy", "name": "Fantasy", "child": None},
                "book": {"title": "The Way of Kings", "author": "Brandon Sanderson", "narrator": "Michael Kramer", "format": "M4B", "year": "2010"},
            },
            {
                "id": "502",
                "url": "https://abook.link/d/502-mistborn",
                "subject": "Brandon Sanderson - Mistborn 01 - The Final Empire (2006)",
                "board": {"slug": "fantasy", "name": "Fantasy", "child": None},
                "book": {"title": "The Final Empire", "author": "Brandon Sanderson", "narrator": "Michael Kramer", "format": "MP3", "year": "2006"},
            },
            {
                "id": "503",
                "url": "https://abook.link/d/503-fellowship",
                "subject": "J.R.R. Tolkien - The Lord of the Rings 01 - The Fellowship of the Ring (1954)",
                "board": {"slug": "fantasy", "name": "Fantasy", "child": None},
                "book": {"title": "The Fellowship of the Ring", "author": "J.R.R. Tolkien", "narrator": "Rob Inglis", "format": "M4B", "year": "1954"},
            },
        ]

    def test_fuzzy_catalogue_lookup_catches_subtitles_folder_noise_and_initials(self):
        hits = self.app.find_duplicates("01 - The Way of Kings: Book One of the Stormlight Archive [M4B]", "Brandon Sanderson")
        self.assertEqual([h["id"] for h in hits], ["501"])
        self.assertEqual(hits[0]["narrator"], "Michael Kramer")
        self.assertEqual(hits[0]["format"], "M4B")
        self.assertEqual(hits[0]["url"], "https://abook.link/d/501-way-of-kings")

        tolkien = self.app.find_duplicates("Fellowship of the Ring (Unabridged)", "J. R. R. Tolkien")
        self.assertEqual([h["id"] for h in tolkien], ["503"])

        none = self.app.find_duplicates("Completely Different Book", "Brandon Sanderson")
        self.assertEqual(none, [])

    def test_a_parked_duplicate_is_marked(self):
        parked = {"id": 700, "slug": "700-x", "title": "Ada Writer - Parked Book", "board": {"slug": "parking-7", "name": "Book Post Parking", "parking": True}}
        hits = self.app.find_duplicates("Parked Book", "Ada Writer", seed=[parked])
        self.assertTrue(hits[0]["parked"])
        self.assertIn("not public", desktop.duplicate_label(hits[0]))
        listed = self.app.find_duplicates("The Way of Kings", "Brandon Sanderson")
        self.assertNotIn("not public", desktop.duplicate_label(listed[0]))

    def test_cli_check_dupes_returns_exit_code_and_json(self):
        buf = io.StringIO()
        with mock.patch.object(uploader, "data_dir", return_value=self.dir / "home"), \
             mock.patch.object(uploader, "Vault", return_value=self.vault), \
             mock.patch.object(uploader.Uploader, "forum", return_value=self.forum), \
             contextlib.redirect_stdout(buf):
            rc = uploader.main(["check-dupes", "--title", "The Way of Kings: Book 1", "--author", "Brandon Sanderson", "--json"])
        self.assertEqual(rc, 2)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload[0]["id"], "501")

        buf2 = io.StringIO()
        with mock.patch.object(uploader, "data_dir", return_value=self.dir / "home"), \
             mock.patch.object(uploader, "Vault", return_value=self.vault), \
             mock.patch.object(uploader.Uploader, "forum", return_value=self.forum), \
             contextlib.redirect_stdout(buf2):
            rc2 = uploader.main(["check-dupes", "--title", "Brand New Unseen Novel", "--author", "Unknown Author"])
        self.assertEqual(rc2, 0)
        self.assertIn("No existing releases matched", buf2.getvalue())


@unittest.skipUnless(HAVE_MEDIA_TOOLS, "needs ffmpeg, ffprobe, 7z and par2")
class PublishOnUploadTest(WorkflowBase):
    """The default: publish once the upload is confirmed, then keep checking the index."""

    def setUp(self):
        super().setUp()
        self.store.execute("DELETE FROM settings WHERE key = 'publish_after'")

    def release_dir(self, job):
        return self.store.root / "jobs" / job["id"] / "release"

    def test_publishes_on_upload_with_a_note_then_settles_when_indexed(self):
        job = self.app.start(self.prepared(choose=0, manual={"notes": "Includes PDF booklet."})["id"])
        self.assertEqual(job["state"], "published", job["reason"])
        self.assertEqual(self.index.calls, 0)
        published_notes = self.publishes()[0]["body"]["release"]["notes"]
        self.assertIn("Includes PDF booklet.", published_notes)
        self.assertIn(uploader.FRESH_NOTE, published_notes)
        self.assertGreater(job["next_check_at"], time.time())
        self.assertTrue(uploader.index_pending(job))
        self.assertTrue(self.release_dir(job).exists())
        self.assertEqual(self.app.due_jobs(), [])

        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual((job["state"], self.index.calls), ("published", 1))
        self.assertIsNotNone(job["next_check_at"])
        self.index_original(job)
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual(job["state"], "published")
        self.assertEqual((job["data"]["index"], job["next_check_at"]), ("Fake index", None))
        self.assertFalse(self.release_dir(job).exists())
        self.assertTrue(Path(job["data"]["originalNzb"]).exists())
        self.assertEqual(len(self.publishes()), 1)

    def test_index_outage_after_publishing_never_blocks_or_reposts(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        for error in (usenet.UsenetError("down"), usenet.RateLimited(900)):
            self.index.error = error
            job = self.app.resume(job["id"], recheck=True)
            self.assertEqual((job["state"], job["data"]["indexStatus"]), ("published", "unavailable"))
            self.assertGreater(job["next_check_at"], time.time() + 59)
        self.assertEqual(self.app.run_queue(), [])
        self.assertEqual(len(self.publishes()), 1)

    def test_alert_after_the_threshold_and_checks_stop_after_the_give_up_time(self):
        job = self.app.start(self.prepared(choose=0)["id"])
        self.assertFalse(uploader.index_overdue(job))
        job["data"]["uploadedAt"] -= (uploader.INDEX_ALERT_HOURS + 1) * 3600
        job = self.store.save(job, None, job["reason"], job["next_check_at"])
        self.assertTrue(uploader.index_overdue(job))
        self.assertIn("Attention", uploader.describe(job))
        job["data"]["uploadedAt"] -= uploader.INDEX_GIVE_UP_DAYS * 86400
        job = self.store.save(job, None, job["reason"], job["next_check_at"])
        job = self.app.resume(job["id"], recheck=True)
        self.assertEqual((job["state"], job["next_check_at"]), ("published", None))
        self.assertIn("checks have stopped", uploader.describe(job))
        self.assertTrue(self.release_dir(job).exists(), "unconfirmed releases keep their files")
        imported = self.dir / "binsearch.nzb"
        imported.write_bytes(Path(job["data"]["originalNzb"]).read_bytes())
        job = self.app.check_nzb(job["id"], imported, from_index=True)
        self.assertEqual((job["state"], job["data"]["index"]), ("published", "manual"))
        self.assertFalse(self.release_dir(job).exists())

    def test_queue_publishes_each_book_in_turn_and_moves_past_a_failure(self):
        first, second = self.prepared(choose=0), self.prepared(choose=0)
        broken = self.app.prepare("Broken Book", [tone(self.dir / "broken.m4b", 2)], {"author": "Ada Writer"}, choose=0)
        (self.dir / "broken.m4b").unlink()
        self.forum.reject_next_publish = (429, "post_throttled")
        problems = self.app.run_queue(start=True)
        self.assertEqual(len(problems), 1)
        self.assertIn("Broken Book", problems[0])
        jobs = {j["id"]: j for j in self.store.latest()}
        self.assertEqual(jobs[broken["id"]]["state"], "draft")
        self.assertEqual((jobs[first["id"]]["state"], jobs[second["id"]]["state"]), ("publishing", "published"))
        self.assertEqual(len(self.nyuu_runs()), 2)
        with mock.patch.object(uploader, "now", return_value=time.time() + 301):
            self.assertEqual(self.app.run_queue(), [])
        self.assertEqual(self.store.get(first["id"])["state"], "published")
        keys = [c["headers"]["Idempotency-Key"] for c in self.publishes()]
        self.assertEqual((len(keys), len(set(keys))), (3, 2), "the throttled post is retried with its own key")

    def test_a_release_posted_to_parking_says_it_is_not_public(self):
        self.forum.parking = [{"slug": "parking-7", "name": "Book Post Parking", "parking": True}]
        job = self.app.start(self.prepared(choose=0, board="parking-7")["id"])
        self.assertEqual((job["state"], job["data"]["parked"]), ("published", True))
        self.assertEqual(self.publishes()[0]["body"]["destination"], {"boardSlug": "parking-7"})
        self.assertIn(uploader.PARKED_NOTE, uploader.describe(job))
        self.assertTrue(desktop.job_status(job).startswith("Parked, not public yet"))
        self.assertIn("not public", next(iter(desktop.board_choices(self.forum.parking))))

        public = self.app.start(self.prepared(choose=0)["id"])
        self.assertFalse(public["data"]["parked"])
        self.assertNotIn(uploader.PARKED_NOTE, uploader.describe(public))
        self.assertTrue(desktop.job_status(public).startswith("Published"))

    def test_a_parked_post_waiting_for_approval_says_both(self):
        self.forum.parking = [{"slug": "parking-7", "name": "Book Post Parking", "parking": True}]
        self.forum.moderation = "pending_approval"
        job = self.app.start(self.prepared(choose=0, board="parking-7")["id"])
        self.assertEqual(job["state"], "pending_approval")
        self.assertIn("approval", desktop.job_status(job))
        self.assertIn("not public", desktop.job_status(job))

    def test_losing_access_to_a_parking_board_lets_the_job_move_without_a_second_upload(self):
        self.forum.parking = [{"slug": "parking-7", "name": "Book Post Parking", "parking": True}]
        job = self.prepared(choose=0, board="parking-7")
        self.forum.parking = []
        self.forum.reject_next_publish = (403, "destination_forbidden")
        job = self.app.start(job["id"])
        self.assertEqual((job["state"], job["data"]["rejected"]["code"]), ("error", "destination_forbidden"))
        job = self.app.retarget(job["id"], "horror", None)
        self.assertEqual((job["state"], job["data"]["parked"], len(self.nyuu_runs())), ("published", False, 1))

    def test_discard_removes_only_a_job_that_has_not_uploaded(self):
        job = self.prepared(choose=0)
        self.app.discard(job["id"])
        with self.assertRaises(uploader.UploaderError):
            self.store.get(job["id"])
        self.assertIsNone(self.vault.get(f"job:{job['id']}:search"))
        published = self.app.start(self.prepared(choose=0)["id"])
        with self.assertRaisesRegex(uploader.UploaderError, "not started"):
            self.app.discard(published["id"])


class ToolVersionTest(unittest.TestCase):
    def test_seven_zip_banners_of_every_common_build(self):
        banners = {"7-Zip 24.09 (x64) : Copyright (c) 1999-2024 Igor Pavlov": "24.09", "7-Zip (a) 24.09 (x64) : Copyright": "24.09",
                   "7-Zip (z) 22.01 (x64) : Copyright (c) 1999-2022 Igor Pavlov": "22.01", "7-Zip [64] 16.02 : Copyright (c) 1999-2016": "16.02"}
        for banner, version in banners.items():
            with self.subTest(banner=banner):
                self.assertEqual(re.search(uploader.SEVEN_ZIP_BANNER, banner).group(1), version)


class BundledToolTest(unittest.TestCase):
    def test_setup_path_then_bundled_copy_then_path_lookup(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        store = uploader.Store(home / "home")
        self.addCleanup(store.close)
        app = uploader.Uploader(store, uploader.Vault(MemoryKeyring()))
        app.store.set_setting("tool_nyuu", "/opt/nyuu")
        bundled = home / "tools"
        bundled.mkdir()
        for name in ("par2", "nyuu"):
            (bundled / (f"{name}.exe" if os.name == "nt" else name)).write_text("")
        with mock.patch.object(uploader, "BUNDLED_TOOLS", bundled):
            self.assertEqual(app.tool("nyuu"), "/opt/nyuu")
            self.assertEqual(Path(app.tool("par2")).parent, bundled)
            self.assertEqual(app.tool("7z"), "7z")
        self.assertEqual(app.tool("par2"), "par2")


class BookFoldersTest(unittest.TestCase):
    def test_each_subfolder_with_audio_is_one_book(self):
        parent = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, parent)
        for path in ("Book 10/b.mp3", "Book 10/a.mp3", "Book 2/book.m4b", "Book 2/.hidden.mp3", "Notes/readme.txt", "loose.mp3"):
            (parent / path).parent.mkdir(exist_ok=True)
            (parent / path).write_bytes(b"")
        books = media.book_folders(parent)
        self.assertEqual([(title, [f.name for f in files]) for title, files in books],
                         [("Book 2", ["book.m4b"]), ("Book 10", ["a.mp3", "b.mp3"])])


# Real Nyuu against a loopback NNTP server ----------------------------------

class NntpFixture(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *, timeout_once_accept: set[str] | None = None, timeout_once_drop: set[str] | None = None):
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.articles: dict[str, dict[str, str]] = {}
        self.timeout_once_accept = set(timeout_once_accept or ())
        self.timeout_once_drop = set(timeout_once_drop or ())
        self.duplicate_rejects = 0
        self.post_attempts: dict[str, int] = {}
        super().__init__(("127.0.0.1", 0), NntpHandler)


class NntpHandler(socketserver.StreamRequestHandler):
    def send(self, line):
        self.wfile.write(line.encode() + b"\r\n")
        self.wfile.flush()

    def handle(self):
        try:
            self.send("200 fixture ready")
            while line := self.rfile.readline():
                cmd = line.decode("latin1").strip()
                verb = cmd.split(" ", 1)[0].upper()
                if verb == "QUIT":
                    self.send("205 bye")
                    return
                if verb == "AUTHINFO":
                    self.send("381 more" if cmd.upper().startswith("AUTHINFO USER") else "281 ok")
                elif verb == "MODE":
                    self.send("200 reader")
                elif verb == "DATE":
                    self.send("111 20261204000000")
                elif verb == "GROUP":
                    self.send(f"211 0 0 0 {cmd.split(' ', 1)[1]}")
                elif verb == "STAT":
                    msgid = cmd.split(" ", 1)[1].strip("<>")
                    with self.server.lock:
                        present = msgid in self.server.articles
                    self.send(f"223 0 <{msgid}>" if present else "430 no such article")
                elif verb == "POST":
                    self.send("340 send")
                    headers, in_body = {}, False
                    while (data := self.rfile.readline()) not in (b".\r\n", b""):
                        text = data.decode("latin1").rstrip("\r\n")
                        if not in_body and text == "":
                            in_body = True
                        elif not in_body and ":" in text:
                            k, v = text.split(":", 1)
                            headers[k.strip().lower()] = v.strip()
                    msgid = headers.get("message-id", "").strip("<>")
                    stall = False
                    duplicate = False
                    with self.server.lock:
                        self.server.post_attempts[msgid] = self.server.post_attempts.get(msgid, 0) + 1
                        if msgid in self.server.articles:
                            self.server.duplicate_rejects += 1
                            duplicate = True
                        elif msgid in self.server.timeout_once_accept:
                            self.server.timeout_once_accept.remove(msgid)
                            self.server.articles[msgid] = headers
                            stall = True
                        elif msgid in self.server.timeout_once_drop:
                            self.server.timeout_once_drop.remove(msgid)
                            stall = True
                        else:
                            self.server.articles[msgid] = headers
                    if duplicate:
                        self.send("441 435 Duplicate")
                    elif stall:
                        self.server.stop_event.wait(3.0)
                        return
                    else:
                        self.send(f"240 <{msgid}>")
                elif verb == "CAPABILITIES":
                    self.send("101 caps")
                    for cap in ("VERSION 2", "READER", "POST", "AUTHINFO USER", "."):
                        self.send(cap)
                else:
                    self.send("500 unknown")
        except OSError:
            return


class NyuuConfigTest(unittest.TestCase):
    def test_nyuu_config_handles_post_timeouts_via_stat_and_scales_checks(self):
        default_server = usenet.Server("news.invalid", 563, True, SECRET_USER, SECRET_PASS)
        self.assertEqual(default_server.connections, 12)
        cfg = usenet.nyuu_config(
            default_server,
            group="alt.binaries.mp3.abooks", identifier="tok", msgid_prefix="pfx123",
            nzb_path=Path("/tmp/out.nzb"), poster="p <p@p.invalid>",
        )
        self.assertTrue(cfg["keep-message-id"])
        self.assertEqual(cfg["timeout"], "60s")
        self.assertEqual(cfg["on-post-timeout"], ["ignore"])
        self.assertEqual(cfg["connections"], 12)
        self.assertEqual(cfg["check-connections"], 3)
        self.assertEqual(cfg["check-tries"], 3)
        self.assertEqual(cfg["check-post-tries"], 2)
        for posting, expected_check in ((1, 1), (3, 1), (7, 1), (8, 2), (12, 3), (16, 4), (30, 4)):
            self.assertEqual(usenet.check_connections(posting), expected_check)

    def test_parse_connections_and_config_cli(self):
        self.assertEqual(uploader.parse_connections(None), 12)
        self.assertEqual(uploader.parse_connections(""), 12)
        self.assertEqual(uploader.parse_connections("16"), 16)
        for bad in ("0", "-1", "51", "abc"):
            with self.assertRaises(uploader.UploaderError):
                uploader.parse_connections(bad)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        with mock.patch.dict(os.environ, {"ABOOK_UPLOADER_HOME": str(tmp)}):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = uploader.main(["config", "--connections", "16", "--group", "alt.binaries.mp3.abooks"])
            self.assertEqual(rc, 0)
            self.assertIn("16 posting + 4 check (20 total)", buf.getvalue())
            store = uploader.Store(tmp)
            self.addCleanup(store.close)
            self.assertEqual(store.setting("usenet_connections"), "16")


@unittest.skipUnless(NYUU and Path(NYUU).exists(), "set ABOOK_NYUU to a Nyuu 0.4.2 executable")
class NyuuFixtureTest(unittest.TestCase):
    def _run_nyuu(self, server: NntpFixture, sizes=(("tok.7z.001", 1_600_000), ("tok.7z.002", 300_000), ("tok.vol0+1.par2", 50_000)), connections: int = 2, **overrides):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.stop_event.set)
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        files = []
        for name, size in sizes:
            (work / name).write_bytes(os.urandom(size))
            files.append({"name": name, "parts": max(1, -(-size // media.ARTICLE_BYTES)), "kind": "archive", "size": size})
        config = usenet.nyuu_config(usenet.Server("127.0.0.1", server.server_address[1], False, SECRET_USER, SECRET_PASS, connections),
                                    group="alt.binaries.test", identifier="tok", msgid_prefix="pfx123", nzb_path=work / "out.nzb", poster="t <t@t.invalid>")
        config["check-delay"] = "0s"
        config.update(overrides)
        usenet.write_private(work / "c.json", json.dumps(config))
        proc = usenet.NyuuProcess(NYUU, work / "c.json", [work / f["name"] for f in files], [SECRET_PASS], work)
        code = proc.wait(120)
        return code, proc, work, files

    def test_stop_ends_a_stalled_upload(self):
        with socket.create_server(("127.0.0.1", 0)) as silent, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            work = Path(folder)
            (work / "tok.7z.001").write_bytes(b"x" * 1000)
            config = usenet.nyuu_config(usenet.Server("127.0.0.1", silent.getsockname()[1], False, SECRET_USER, SECRET_PASS, 1),
                                        group="alt.binaries.test", identifier="tok", msgid_prefix="p", nzb_path=work / "out.nzb", poster="t <t@t.invalid>")
            usenet.write_private(work / "c.json", json.dumps(config))
            process = usenet.NyuuProcess(NYUU, work / "c.json", [work / "tok.7z.001"], [], work)
            time.sleep(2)
            self.assertTrue(usenet.process_alive(process.pid))
            process.stop()
            process.wait(15)
            self.assertFalse(usenet.process_alive(process.pid))

    def test_deterministic_message_ids_round_trip(self):
        server = NntpFixture()
        code, proc, work, files = self._run_nyuu(server)
        self.assertEqual(code, 0, "\n".join(proc.lines))
        self.assertTrue(any("Finished uploading" in line for line in proc.lines), "Nyuu reports progress through the pipe")
        expected = usenet.expected_message_ids(files, "pfx123")
        self.assertEqual(set(server.articles), {m for parts in expected.values() for m in parts.values()})
        nzb = usenet.parse_nzb((work / "out.nzb").read_bytes())
        self.assertEqual(usenet.message_ids(nzb), expected)
        for name, parts in expected.items():
            for part, msgid in parts.items():
                self.assertIn(f'"{name}"', server.articles[msgid]["subject"])
                self.assertIn(f"({part}/{len(parts)})", server.articles[msgid]["subject"])
        self.assertTrue(usenet.check_coverage({"group": "alt.binaries.test", "files": files, "messageIds": expected}, [nzb]).ready)

    def test_post_timeout_after_accept_uses_stat_instead_of_duplicate_441(self):
        server = NntpFixture(timeout_once_accept={"pfx123-1-1@abook.invalid"})
        code, proc, work, files = self._run_nyuu(server, sizes=(("tok.7z.001", 800_000), ("tok.vol0+1.par2", 50_000)),
                                                 **{"timeout": "1s", "check-recheck-delay": "0s"})
        self.assertEqual(code, 0, "\n".join(proc.lines))
        self.assertEqual(server.duplicate_rejects, 0)
        self.assertEqual(server.post_attempts["pfx123-1-1@abook.invalid"], 1)
        expected = usenet.expected_message_ids(files, "pfx123")
        nzb = usenet.parse_nzb((work / "out.nzb").read_bytes())
        self.assertEqual(usenet.message_ids(nzb), expected)
        self.assertTrue(usenet.check_coverage({"group": "alt.binaries.test", "files": files, "messageIds": expected}, [nzb]).ready)

    def test_post_timeout_before_accept_reposts_via_stat_check(self):
        server = NntpFixture(timeout_once_drop={"pfx123-1-1@abook.invalid"})
        code, proc, work, files = self._run_nyuu(server, sizes=(("tok.7z.001", 800_000), ("tok.vol0+1.par2", 50_000)),
                                                 **{"timeout": "1s", "check-recheck-delay": "0s"})
        self.assertEqual(code, 0, "\n".join(proc.lines))
        self.assertEqual(server.duplicate_rejects, 0)
        self.assertEqual(server.post_attempts["pfx123-1-1@abook.invalid"], 2)
        expected = usenet.expected_message_ids(files, "pfx123")
        nzb = usenet.parse_nzb((work / "out.nzb").read_bytes())
        self.assertEqual(usenet.message_ids(nzb), expected)
        self.assertTrue(usenet.check_coverage({"group": "alt.binaries.test", "files": files, "messageIds": expected}, [nzb]).ready)


    def test_parallel_default_connections_round_trip(self):
        server = NntpFixture()
        code, proc, work, files = self._run_nyuu(server, connections=usenet.DEFAULT_CONNECTIONS)
        self.assertEqual(code, 0, "\n".join(proc.lines))
        expected = usenet.expected_message_ids(files, "pfx123")
        nzb = usenet.parse_nzb((work / "out.nzb").read_bytes())
        self.assertEqual(usenet.message_ids(nzb), expected)
        self.assertTrue(usenet.check_coverage({"group": "alt.binaries.test", "files": files, "messageIds": expected}, [nzb]).ready)


if __name__ == "__main__":
    unittest.main()
