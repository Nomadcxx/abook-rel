"""Simulated backend for reviewing the desktop screens.

It runs the real job state machine from uploader.py. Only the outside world is
simulated: audio inspection, packaging, Nyuu, the index and the forum. Nothing
leaves this computer and the data lives in a temporary directory.
"""

from __future__ import annotations

import collections
import tempfile
import time
import tkinter as tk
from pathlib import Path

import uploader
import usenet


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


class SimulatedForum:
    base = "https://abook.link"

    def __init__(self, options):
        self.options, self.receipts = options, {}

    def request(self, method, path, *, query=None, body=None, headers=None):
        time.sleep(0.3)
        if path == "/capabilities":
            return uploader.ForumResponse(200, {"accountId": "41", "scopes": ["catalogue:read", "releases:publish"],
                                                "boards": [{"slug": "fantasy", "name": "Fantasy"}, {"slug": "science-fiction", "name": "Science Fiction"}]})
        if path == "/books":
            q = query or {}
            term = (q.get("title") or q.get("author") or q.get("series") or "").lower()
            items = [{
                "id": "88213",
                "url": "https://abook.link/d/88213-ada-writer-the-glass-meridian-2019",
                "subject": "Ada Writer - Meridian 02 - The Glass Meridian (2019)",
                "board": {"slug": "fantasy", "name": "Fantasy", "child": None},
                "metadataSource": "structured",
                "book": {"title": "The Glass Meridian", "author": "Ada Writer", "narrator": "Sam Reader", "format": "M4B", "year": "2019"},
            }]
            matched = [i for i in items if not term or term in i["subject"].lower()]
            return uploader.ForumResponse(200, {"items": matched, "nextBefore": None})
        if path == "/releases/validate":
            r = body["release"]
            series = f" - {r['series']} {r.get('seriesNumber', '')}".rstrip() if r.get("series") else ""
            board_names = {"fantasy": "Fantasy", "science-fiction": "Science Fiction"}
            destination = ({"type": "reply", "discussionId": body["destination"]["discussionId"], "subject": "Ada Writer - The Glass Meridian (2019)"}
                           if "discussionId" in body["destination"] else {
                               "type": "thread", "boardSlug": body["destination"]["boardSlug"],
                               "boardName": board_names.get(body["destination"]["boardSlug"], body["destination"]["boardSlug"]),
                           })
            year = r.get("audiobookCopyright") or r.get("year")
            suffix = f" ({year})" if year else ""
            return uploader.ForumResponse(200, {"valid": True, "subject": f"{r['author']}{series} - {r['title']}{suffix}", "destination": destination})
        if path == "/releases":
            if self.options["reject"]:
                self.options["reject"] = False
                return uploader.ForumResponse(403, {"error": {"code": "destination_disabled", "message": "Release publishing is not enabled for this board."}})
            key = headers["Idempotency-Key"]
            fresh = key not in self.receipts
            self.receipts.setdefault(key, {"discussionId": "123456", "postId": "654321", "postNumber": 1, "url": "https://abook.link/d/123456",
                                           "moderation": "pending_approval" if self.options["moderation"] else "published"})
            return uploader.ForumResponse(201 if fresh else 200, self.receipts[key])
        return uploader.ForumResponse(404, {})

    def ok(self, response, action):
        return uploader.Forum.ok(self, response, action)


class SimulatedIndex:
    name = "Binsearch (simulated)"

    def __init__(self, app):
        self.app, self.checks = app, 0

    def find(self, identifier, group):
        time.sleep(1)
        if self.app.options["outage"]:
            raise usenet.UsenetError("connection refused")
        self.checks += 1
        if self.checks < 2:
            return []
        job = next(j for j in self.app.store.latest(1000) if self.app.vault.get(f"job:{j['id']}:search") == identifier)
        return [usenet.parse_nzb(Path(job["data"]["originalNzb"]).read_bytes())]


class SimulatedProcess:
    def __init__(self):
        self.lines = collections.deque(maxlen=200)
        self.stopped = False

    def stop(self):
        self.stopped = True


class SimulatedUploader(uploader.Uploader):
    def __init__(self):
        self.options = {"uncertain": False, "outage": False, "reject": False, "moderation": False}
        store = uploader.Store(Path(tempfile.mkdtemp(prefix="abook-prototype-")))
        for key, value in {"forum_url": "https://abook.link", "usenet_host": "news.example.invalid", "usenet_port": "563",
                           "usenet_user": "example", "group": uploader.DEFAULT_GROUP, "board": "fantasy"}.items():
            store.set_setting(key, value)
        vault = uploader.Vault(MemoryKeyring())
        vault.set("usenet_password", "example")
        super().__init__(store, vault)
        self.simulated_forum, self.simulated_index = SimulatedForum(self.options), SimulatedIndex(self)

    def forum(self):
        return self.simulated_forum

    def indexes(self):
        return [self.simulated_index]

    def preflight(self):
        time.sleep(0.3)
        return {"tools": {"ffprobe": "7.1", "7z": "26.06", "par2": "1.5.0", "nyuu": "0.4.2"}, "account": "41",
                "boards": [{"slug": "fantasy", "name": "Fantasy"}, {"slug": "science-fiction", "name": "Science Fiction"}]}

    def test_setup(self):
        time.sleep(1)
        return {"greeting": "200 news.example.invalid ready (simulated)", **self.preflight()}

    def review(self, title, files, author=""):
        time.sleep(1.2)
        mp3 = [f for f in files if str(f).lower().endswith(".mp3")]
        return {
            "account": "41",
            "boards": self.preflight()["boards"],
            "files": [str(f) for f in files],
            "audio": {"format": "MP3" if mp3 else "M4B", "duration": 36120.0, "size": 497_000_000, "tracks": len(files)},
            "measured": {"format": "MP3" if mp3 else "M4B", "duration": "10h 02m", "fileCount": str(len(files)), "fileSize": "474.0 MiB", "chapters": "24"},
            "fields": {"title": title, "author": author or "Ada Writer", "narrator": "Sam Reader"},
            "suggestions": [
                {"title": title, "author": "Ada Writer", "narrator": "Sam Reader", "series": "Meridian", "seriesNumber": "2",
                 "year": "2024", "publisher": "Tantor Audio", "abridged": "No", "tags": "Fantasy, Mystery",
                 "coverUrl": "https://covers.openlibrary.org/b/id/1-L.jpg", "source": "Audible"},
                {"title": title, "author": "Ada Writer", "narrator": "Lee Other", "year": "2019", "abridged": "No", "source": "Open Library"},
            ],
            "duplicates": [{
                "id": "88213",
                "title": f"Ada Writer - {title} (2019)",
                "url": "https://abook.link/d/88213",
                "board": "Fantasy",
                "narrator": "Sam Reader",
                "format": "M4B",
                "year": "2019",
                "score": 0.92,
            }],
        }

    def create_job(self, review, fields, discussion=None, board=None):
        job = super().create_job(review, fields, discussion, board)
        self.simulated_index.checks = 0
        return job

    def _package(self, job):
        time.sleep(2)
        identifier = self._secret(job, "search")
        files = [{"name": f"{identifier}.7z.{i:03d}", "kind": "archive", "parts": 3, "size": 2_000_000} for i in (1, 2)]
        files += [{"name": f"{identifier}.vol0+1.par2", "kind": "recovery", "parts": 1, "size": 100_000},
                  {"name": f"{identifier}.par2", "kind": "par2-index", "parts": 1, "size": 10_000}]
        job["data"]["manifest"] = {"group": job["data"]["group"], "inputs": [], "files": files,
                                   "messageIds": usenet.expected_message_ids(files, job["data"]["msgidPrefix"]),
                                   "forumRequest": {"destination": job["data"]["destination"], "release": job["data"]["release"], "protected": {}}}
        return self.store.save(job, "prepared", "release files built and verified")

    def _upload(self, job):
        job = self.store.save(job, "uploading", "posting to Usenet")
        self.current = process = SimulatedProcess()
        manifest = job["data"]["manifest"]
        total = sum(f["parts"] for f in manifest["files"])
        for done in range(1, total + 1):
            if process.stopped or (self.options["uncertain"] and done == total - 1):
                break
            time.sleep(0.6)
            process.lines.append(f"Posted {done}/{total} articles ({done * 100 // total}%)")
        job["data"]["log"] = list(process.lines)
        self.current = None
        if process.stopped or self.options["uncertain"]:
            self.options["uncertain"] = False
            return self.store.save(job, "upload_uncertain", "Nyuu stopped before confirming every article; reconcile before uploading again")
        _, _, nzb_path = self._paths(job)
        nzb_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        segments = "".join(
            f'<file subject="x - &quot;{f["name"]}&quot; yEnc"><groups><group>{manifest["group"]}</group></groups><segments>'
            + "".join(f'<segment number="{p}">{m}</segment>' for p, m in manifest["messageIds"][f["name"]].items()) + "</segments></file>"
            for f in manifest["files"])
        nzb_path.write_text(f'<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">{segments}</nzb>')
        job = self._uploaded(job, nzb_path)
        if job["state"] == "waiting_index":  # shorter waits than the real five minutes
            job = self.store.save(job, "waiting_index", job["reason"], time.time() + 20)
        return job

    def _not_indexed(self, job, reason, next_check_at, pause=False):
        return super()._not_indexed(job, reason, next_check_at and min(next_check_at, time.time() + 20), pause)

    def _publish(self, job):
        job = super()._publish(job)
        if uploader.index_pending(job) and job["next_check_at"]:
            job = self.store.save(job, None, job["reason"], time.time() + 20)
        return job


def add_menu(root: tk.Tk, backend: SimulatedUploader) -> None:
    """Switches that steer the simulated outside world toward each state."""
    menu = tk.Menu(root)
    simulate = tk.Menu(menu, tearoff=False)
    for key, label in (("uncertain", "Next upload stops before confirmation"), ("outage", "Index is unreachable"),
                       ("reject", "Forum rejects the next post"), ("moderation", "Forum requires approval")):
        var = tk.BooleanVar(value=backend.options[key])
        simulate.add_checkbutton(label=label, variable=var, command=lambda k=key, v=var: backend.options.__setitem__(k, v.get()))
    menu.add_cascade(label="Simulate", menu=simulate)
    root.configure(menu=menu)
