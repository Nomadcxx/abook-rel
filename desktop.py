#!/usr/bin/env python3
"""abook release uploader: desktop app.

The window drives the same Uploader as the headless CLI on one worker thread.
Results come back through a queue serviced with Tk's after(), so file, network
and process work never blocks the interface.

    python3 desktop.py              the real app
    python3 desktop.py --prototype  the same screens against simulated job states

The upstream Nyuu GUI (marduk191/Nyuu_GUI at 0421660, MIT) was compared for its
file picker and progress display. Native ttk widgets were as small and clearer,
so no upstream source is copied.
"""

from __future__ import annotations

import argparse
import queue
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import media
import uploader
import usenet

STEPS = [
    ("Prepare files", {"draft", "prepared"}),
    ("Upload to Usenet", {"uploading", "upload_uncertain"}),
    ("Wait for the index", {"waiting_index", "paused", "ready"}),
    ("Publish on the forum", {"publishing", "published", "pending_approval"}),
]
DONE_STATES = {"published", "pending_approval"}
ATTENTION = {"upload_uncertain", "paused", "error"}
STATE_TEXT = {
    "draft": "Ready to build the release files",
    "prepared": "Release files built and verified",
    "uploading": "Uploading to Usenet",
    "upload_uncertain": "Upload not confirmed",
    "waiting_index": "Waiting for the index",
    "paused": "Waiting needs your attention",
    "ready": "Found on the index",
    "publishing": "Publishing on the forum",
    "published": "Published",
    "pending_approval": "Published, waiting for moderator approval",
    "error": "Stopped with an error",
}
BUSY_TEXT = {
    "draft": "Building and verifying the release files",
    "upload_uncertain": "Checking the upload",
    "waiting_index": "Checking the index",
    "paused": "Checking the index",
    "error": "Checking the new destination",
}
# Job reasons the uploader records for its log that only restate STATE_TEXT.
ROUTINE_REASONS = {"awaiting confirmation", "release files built and verified", "posting to Usenet", "sending the forum post",
                   "uploaded; waiting for the index", "manual recheck", "retrying with a new destination"}
SETUP_FIELDS = [
    ("forum_url", "Forum address", False), ("forum_key", "Forum API key", True),
    ("usenet_host", "Usenet server", False), ("usenet_port", "TLS port", False), ("usenet_user", "Usenet username", False),
    ("usenet_password", "Usenet password", True), ("usenet_connections", "Connections", False),
    ("group", "Newsgroup", False), ("nzbindex_key", "NZBIndex API key (optional)", True),
    ("tool_ffprobe", "FFprobe", False), ("tool_7z", "7-Zip", False), ("tool_par2", "par2", False), ("tool_nyuu", "Nyuu", False),
]


def duration_text(seconds: float) -> str:
    hours, rest = divmod(int(seconds), 3600)
    return f"{hours} h {rest // 60:02d} min"


def board_choices(boards: list[dict]) -> dict[str, str]:
    return {f"{b['name']} ({b['slug']})": b["slug"] for b in boards}


class Worker:
    """One background thread at a time; callbacks run on the Tk thread."""

    def __init__(self, root: tk.Misc):
        self.root, self.results, self.busy = root, queue.Queue(), False
        root.after(100, self._poll)

    def run(self, fn, *args, done=None, failed=None):
        if self.busy:
            return False
        self.busy = True

        def target():
            try:
                self.results.put((done, fn(*args), None))
            except Exception as exc:  # reported to the user on the Tk thread
                self.results.put((failed, None, exc))

        threading.Thread(target=target, daemon=True).start()
        return True

    def _poll(self):
        try:
            while True:
                callback, value, error = self.results.get_nowait()
                self.busy = False
                if callback:
                    callback(error if error else value)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)


class App(ttk.Frame):
    def __init__(self, root: tk.Tk, app: uploader.Uploader):
        super().__init__(root, padding=12)
        self.root, self.app = root, app
        self.worker = Worker(root)
        self.review_data: dict | None = None
        self.job_id: str | None = None
        self.status_key: tuple | None = None
        root.title("abook release uploader")
        root.minsize(720, 520)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        self.grid(sticky="nsew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        nav = ttk.Frame(self)
        nav.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.nav = {}
        for name in ("Setup", "New release", "Review", "Job"):
            button = ttk.Button(nav, text=name, command=lambda n=name: self.show(n))
            button.pack(side="left", padx=(0, 4))
            self.nav[name] = button
        self.body = ttk.Frame(self)
        self.body.grid(row=1, column=0, sticky="nsew")
        self.body.columnconfigure(0, weight=1)
        self.body.rowconfigure(0, weight=1)

        status = ttk.Frame(self)
        status.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.status_mark = ttk.Label(status, width=2, anchor="center")
        self.status_mark.pack(side="left")
        self.status = ttk.Label(status, text="", anchor="w")
        self.status.pack(side="left", fill="x", expand=True)

        self.screens = {"Setup": self.build_setup(), "New release": self.build_new(), "Review": self.build_review(), "Job": self.build_job()}
        self.root.bind("<Return>", self.on_return)
        self.root.after(1000, self.tick)
        self.start_screen()

    # helpers

    def say(self, text: str, kind: str = "info") -> None:
        """Status line text, with a mark and colour that repeat the meaning of the text."""
        mark, colour = {"info": ("•", ""), "ok": ("✓", "#1a7f37"), "busy": ("…", ""), "error": ("!", "#b42318")}[kind]
        self.status_mark.configure(text=mark, foreground=colour)
        self.status.configure(text=text)

    def fail(self, error: Exception, focus: tk.Widget | None = None) -> None:
        message = str(error) if isinstance(error, (uploader.UploaderError, media.MediaError, usenet.UsenetError, ConnectionError)) \
            else "Something went wrong. Details were not shown because they may include private values."
        self.say(message, "error")
        if focus is not None:
            focus.focus_set()

    def show(self, name: str) -> None:
        for frame in self.screens.values():
            frame.grid_remove()
        self.screens[name].grid(row=0, column=0, sticky="nsew")
        for key, button in self.nav.items():
            button.state(["pressed"] if key == name else ["!pressed"])
        self.current = name
        if name == "Job":
            self.status_key = None
            self.refresh_job()

    def on_return(self, _event):
        action = {"New release": self.read_files, "Review": self.confirm}.get(self.current)
        if action and not isinstance(self.root.focus_get(), tk.Listbox):
            action()

    def start_screen(self) -> None:
        if not self.app.store.setting("forum_url"):
            self.show("Setup")
            self.say("Enter your forum key and Usenet details to begin.")
            return
        unfinished = [j for j in self.app.store.latest() if j["state"] not in DONE_STATES]
        if unfinished:
            self.job_id = unfinished[0]["id"]
            self.show("Job")
            self.say(f"Reopened your current job: {unfinished[0]['title']}")
        else:
            self.show("New release")
            self.say("Enter a title and choose the audio files.")

    def labelled(self, parent, row, text, widget):
        ttk.Label(parent, text=text).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
        widget.grid(row=row, column=1, sticky="ew", pady=2)
        return widget

    # Setup

    def build_setup(self):
        frame = ttk.Frame(self.body)
        frame.columnconfigure(1, weight=1)
        self.setup_vars = {}
        self.setup_entries = {}
        for row, (key, label, secret) in enumerate(SETUP_FIELDS):
            var = tk.StringVar(value="" if secret else (self.app.store.setting(key) or ""))
            entry = ttk.Entry(frame, textvariable=var, show="•" if secret else "")
            self.labelled(frame, row, label + (" (leave blank to keep)" if secret else ""), entry)
            self.setup_vars[key], self.setup_entries[key] = var, entry
        row = len(SETUP_FIELDS)
        self.board_var = tk.StringVar(value=self.app.store.setting("board") or "")
        self.board_box = self.labelled(frame, row, "Forum board", ttk.Combobox(frame, textvariable=self.board_var, state="readonly"))
        self.setup_result = ttk.Label(frame, text="", wraplength=640, justify="left")
        self.setup_result.grid(row=row + 1, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Button(frame, text="Test and save", command=self.save_setup).grid(row=row + 2, column=1, sticky="e")
        return frame

    def save_setup(self):
        values = {k: v.get().strip() for k, v in self.setup_vars.items() if k not in uploader.SECRET_SETTINGS}
        secrets = {k: v.get().strip() for k, v in self.setup_vars.items() if k in uploader.SECRET_SETTINGS}
        for key in ("forum_url", "usenet_host", "usenet_user", "group"):
            if not values[key]:
                self.fail(uploader.UploaderError("Fill in every required field."), self.setup_entries[key])
                return
        if not values["usenet_port"].isdigit():
            self.fail(uploader.UploaderError("The port must be a number."), self.setup_entries["usenet_port"])
            return
        values["usenet_ssl"] = "1"
        boards = getattr(self, "boards", {})
        if self.board_var.get() in boards:
            values["board"] = boards[self.board_var.get()]
        self.say("Testing the connection…", "busy")

        def work():
            self.app.configure(values, secrets)
            return self.app.test_setup()

        self.worker.run(work, done=self.setup_done, failed=self.fail)

    def setup_done(self, result):
        for var, key in ((self.setup_vars[k], k) for k in uploader.SECRET_SETTINGS):
            var.set("")
        self.boards = board_choices(result["boards"])
        self.board_box.configure(values=list(self.boards))
        tools = ", ".join(f"{k} {v or 'missing'}" for k, v in result["tools"].items())
        self.setup_result.configure(text=f"Usenet: {result['greeting']}\nTools: {tools}")
        if not result["boards"]:
            self.say("This forum account has no boards open to publishing. Ask staff to grant access.", "error")
        elif self.app.store.setting("board") not in self.boards.values():
            self.board_box.focus_set()
            self.say("Choose a forum board, then press Test and save again.")
        else:
            self.say("Setup complete.", "ok")
            self.show("New release")

    # New release

    def build_new(self):
        frame = ttk.Frame(self.body)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(1, weight=1)
        self.title_var = tk.StringVar()
        self.title_entry = self.labelled(frame, 0, "Book title", ttk.Entry(frame, textvariable=self.title_var))
        ttk.Label(frame, text="Audio files").grid(row=1, column=0, sticky="nw", pady=2)
        box = ttk.Frame(frame)
        box.grid(row=1, column=1, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.files = tk.Listbox(box, selectmode="extended", height=8)
        self.files.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(box, command=self.files.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.files.configure(yscrollcommand=scroll.set)
        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=1, sticky="ew", pady=6)
        ttk.Button(buttons, text="Add files…", command=self.add_files).pack(side="left")
        ttk.Button(buttons, text="Remove selected", command=lambda: [self.files.delete(i) for i in reversed(self.files.curselection())]).pack(side="left", padx=4)
        ttk.Button(buttons, text="Clear", command=lambda: self.files.delete(0, "end")).pack(side="left")
        ttk.Button(buttons, text="Continue", command=self.read_files).pack(side="right")
        ttk.Label(frame, text="Choose one M4B, or all MP3 tracks of one book.").grid(row=3, column=1, sticky="w")
        return frame

    def add_files(self):
        for name in filedialog.askopenfilenames(title="Choose audio files", filetypes=[("Audiobook", "*.m4b *.m4a *.mp3"), ("All files", "*")]):
            if name not in self.files.get(0, "end"):
                self.files.insert("end", name)

    def read_files(self):
        title = self.title_var.get().strip()
        if not title:
            self.fail(uploader.UploaderError("Enter the book title."), self.title_entry)
            return
        if not self.files.size():
            self.fail(uploader.UploaderError("Add the audio files."), self.files)
            return
        self.say("Reading the files and looking up the book…", "busy")
        self.worker.run(self.app.review, title, [Path(f) for f in self.files.get(0, "end")], done=self.review_done, failed=self.fail)

    # Review

    def build_review(self):
        frame = ttk.Frame(self.body)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(1, weight=1)
        self.summary = ttk.Label(frame, text="")
        self.summary.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        self.editions = ttk.Treeview(frame, columns=("author", "narrator", "year", "source"), height=4, selectmode="browse")
        for column, text, width in (("#0", "Edition", 240), ("author", "Author", 140), ("narrator", "Narrator", 140), ("year", "Year", 60), ("source", "Source", 90)):
            self.editions.heading(column, text=text)
            self.editions.column(column, width=width, stretch=column == "#0")
        self.editions.grid(row=1, column=0, columnspan=2, sticky="nsew")
        self.editions.bind("<<TreeviewSelect>>", lambda _e: self.apply_edition())
        form = ttk.Frame(frame)
        form.grid(row=2, column=0, columnspan=2, sticky="ew", pady=6)
        form.columnconfigure(1, weight=1)
        self.field_vars = {}
        self.field_entries = {}
        for row, (key, label) in enumerate((("author", "Author"), ("narrator", "Narrator"), ("series", "Series"), ("seriesNumber", "Number in series"), ("year", "Year"))):
            var = tk.StringVar()
            self.field_entries[key] = self.labelled(form, row, label, ttk.Entry(form, textvariable=var))
            self.field_vars[key] = var
        self.target_var = tk.StringVar(value="thread")
        target = ttk.Frame(frame)
        target.grid(row=3, column=0, columnspan=2, sticky="ew")
        ttk.Radiobutton(target, text="Start a new release thread", variable=self.target_var, value="thread", command=self.update_preview).pack(anchor="w")
        self.reply_button = ttk.Radiobutton(target, text="Add a reply to an existing release:", variable=self.target_var, value="reply", command=self.update_preview)
        self.reply_button.pack(anchor="w")
        self.duplicate_var = tk.StringVar()
        self.duplicate_box = ttk.Combobox(target, textvariable=self.duplicate_var, state="readonly")
        self.duplicate_box.pack(fill="x", padx=(20, 0))
        self.duplicate_box.bind("<<ComboboxSelected>>", lambda _e: (self.target_var.set("reply"), self.update_preview()))
        self.subject = ttk.Label(frame, text="", wraplength=660, justify="left")
        self.subject.grid(row=4, column=0, columnspan=2, sticky="w", pady=6)
        actions = ttk.Frame(frame)
        actions.grid(row=5, column=0, columnspan=2, sticky="ew")
        ttk.Button(actions, text="Check post", command=self.update_preview).pack(side="left")
        self.confirm_button = ttk.Button(actions, text="Upload and publish", command=self.confirm)
        self.confirm_button.pack(side="right")
        return frame

    def review_done(self, review):
        self.review_data = review
        audio = review["audio"]
        self.summary.configure(text=f"{audio['format']} · {audio['tracks']} file(s) · {duration_text(audio['duration'])} · {media.human_size(audio['size'])}")
        self.editions.delete(*self.editions.get_children())
        self.editions.insert("", "end", iid="none", text="None of these (use file tags and my entries)")
        for i, s in enumerate(review["suggestions"]):
            self.editions.insert("", "end", iid=str(i), text=s.get("title", ""), values=(s.get("author", ""), s.get("narrator", ""), s.get("year", ""), s.get("source", "")))
        choice = "0" if len(review["suggestions"]) == 1 else "none"
        self.editions.selection_set(choice)
        self.duplicates = {f"{d.get('title')} (#{d.get('id')})": d["id"] for d in review["duplicates"]}
        self.duplicate_box.configure(values=list(self.duplicates))
        self.duplicate_var.set("")
        self.target_var.set("thread")
        self.show("Review")
        self.apply_edition()
        notes = []
        if len(review["suggestions"]) > 1:
            notes.append("several editions match, so check the selection")
        if review["duplicates"]:
            notes.append("this book may already be on the forum")
        self.say(("Review: " + "; ".join(notes) + ".") if notes else "Check the details, then upload and publish.", "info")

    def chosen_index(self):
        selected = self.editions.selection()
        return -1 if not selected or selected[0] == "none" else int(selected[0])

    def apply_edition(self):
        if not self.review_data:
            return
        fields = dict(self.review_data["fields"])
        index = self.chosen_index()
        chosen = self.review_data["suggestions"][index] if index >= 0 else {}
        for key, var in self.field_vars.items():
            var.set(fields.get(key) or str(chosen.get(key) or ""))
        conflicts = uploader.Uploader.conflicts(fields, chosen)
        if conflicts:
            self.say("The file tags disagree with this edition for: " + ", ".join(conflicts) + ". The file tags are kept; edit them if needed.")
        self.update_preview()

    def fields(self):
        manual = {k: v.get().strip() for k, v in self.field_vars.items()}
        discussion = self.duplicates.get(self.duplicate_var.get()) if self.target_var.get() == "reply" else None
        if self.target_var.get() == "reply" and not discussion:
            raise uploader.UploaderError("Choose the existing release to reply to.")
        accept = bool(self.review_data["duplicates"]) and not discussion
        return self.app.compose_fields(self.review_data, manual, self.chosen_index(), accept, discussion), discussion

    def update_preview(self):
        if not self.review_data or self.worker.busy:
            return
        try:
            fields, discussion = self.fields()
        except uploader.UploaderError as exc:
            self.fail(exc, self.field_entries["author"] if "author" in str(exc).lower() else self.duplicate_box)
            return
        self.subject.configure(text="Checking the forum post…")
        self.worker.run(self.app.preview, self.review_data, fields, discussion,
                        done=lambda r: self.subject.configure(text=f"Subject: {r['subject']}\nDestination: {self.destination_text(r['destination'])}"),
                        failed=self.fail)

    @staticmethod
    def destination_text(destination: dict) -> str:
        if destination.get("type") == "reply":
            return f"reply to “{destination.get('subject')}”"
        return f"new thread on {destination.get('boardName') or destination.get('boardSlug')}"

    def confirm(self):
        if not self.review_data:
            return
        try:
            fields, discussion = self.fields()
        except uploader.UploaderError as exc:
            self.fail(exc, self.field_entries["author"])
            return
        self.say("Preparing the job…", "busy")

        def work():
            job = self.app.create_job(self.review_data, fields, discussion)
            self.job_id = job["id"]
            return self.app.start(job["id"])

        if self.worker.run(work, done=self.job_step, failed=self.job_failed):
            self.root.after(300, lambda: self.show("Job"))

    # Job

    def build_job(self):
        frame = ttk.Frame(self.body)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        self.job_title = ttk.Label(frame, text="", font=("TkDefaultFont", 12, "bold"))
        self.job_title.grid(row=0, column=0, sticky="w")
        self.step_labels = []
        steps = ttk.Frame(frame)
        steps.grid(row=1, column=0, sticky="ew", pady=6)
        for name, _states in STEPS:
            label = ttk.Label(steps, text=name)
            label.pack(anchor="w")
            self.step_labels.append(label)
        self.job_reason = ttk.Label(frame, text="", wraplength=660, justify="left")
        self.job_reason.grid(row=2, column=0, sticky="w")
        self.log = tk.Text(frame, height=8, state="disabled", wrap="word")
        self.log.grid(row=3, column=0, sticky="nsew", pady=6)
        self.actions = ttk.Frame(frame)
        self.actions.grid(row=4, column=0, sticky="ew")
        return frame

    def job_step(self, job):
        self.refresh_job()

    def job_failed(self, error):
        self.refresh_job()
        self.fail(error)

    def refresh_job(self):
        if not self.job_id:
            self.job_title.configure(text="No job yet")
            return
        job = self.app.store.get(self.job_id)
        state = job["state"]
        self.job_title.configure(text=job["data"].get("subject") or job["title"])
        current = next((i for i, (_n, states) in enumerate(STEPS) if state in states), None)
        for i, (label, (name, _)) in enumerate(zip(self.step_labels, STEPS)):
            if state in DONE_STATES or (current is not None and i < current):
                mark = "✓"
            elif i == current:
                mark = "!" if state in ATTENTION else "▶"
            else:
                mark = "·"
            label.configure(text=f"{mark}  {name}")
        busy = self.worker.busy
        working = busy and BUSY_TEXT.get(state)
        headline = working or STATE_TEXT.get(state, state)
        detail = job.get("reason")
        if detail and not working and detail not in ROUTINE_REASONS and state not in DONE_STATES:
            # Kept verbatim: it can quote the search identifier, whose case matters.
            text = f"{headline} — {detail}" + ("" if detail.endswith((".", "!", "?")) else ".")
        else:
            text = headline + "."
        if state == "waiting_index" and job.get("next_check_at"):
            text += f" Next check {time.strftime('%H:%M', time.localtime(job['next_check_at']))}."
        self.job_reason.configure(text=text)
        lines = list(self.app.current.lines) if self.app.current else job["data"].get("log", [])
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.insert("end", "\n".join(lines[-40:]))
        self.log.configure(state="disabled")
        self.render_actions(job)
        # Rewrite the status line only when the job moves on, so a reported error stays readable.
        if (state, busy) != self.status_key:
            self.status_key = (state, busy)
            kind = "busy" if busy else "ok" if state in DONE_STATES else "error" if state in ATTENTION else "info"
            self.say(headline + ("…" if busy else ""), kind)

    def render_actions(self, job):
        for child in self.actions.winfo_children():
            child.destroy()
        state, busy = job["state"], self.worker.busy

        def add(text, command, side="left"):
            button = ttk.Button(self.actions, text=text, command=command)
            button.pack(side=side, padx=(0, 4))
            if busy and text != "Stop upload":
                button.state(["disabled"])

        if state == "uploading" and self.app.current:
            add("Stop upload", self.stop_upload)
        if state in ("draft", "prepared"):
            add("Start", lambda: self.run_job(self.app.start))
        if state in ("waiting_index", "paused", "upload_uncertain"):
            add("Check again", lambda: self.run_job(lambda j: self.app.resume(j, recheck=True)))
            add("Verify NZB…", self.verify_nzb)
        if state == "upload_uncertain":
            add("Upload again…", self.upload_again)
        if state in ("ready", "publishing"):
            add("Publish now", lambda: self.run_job(self.app.resume))
        if state == "error" and "rejected" in job["data"]:
            add("Change board…", self.change_board)
        if receipt := job["data"].get("receipt"):
            add("Open forum post", lambda: webbrowser.open(receipt["url"]), side="right")
        if state in DONE_STATES or state == "error":
            add("New release", lambda: self.show("New release"), side="right")

    def run_job(self, fn):
        self.say("Working…", "busy")
        self.worker.run(fn, self.job_id, done=self.job_step, failed=self.job_failed)
        self.refresh_job()

    def stop_upload(self):
        if messagebox.askyesno("Stop upload", "Stop the local upload?\n\nArticles the server already accepted stay posted and cannot be withdrawn from here."):
            self.app.cancel()

    def verify_nzb(self):
        path = filedialog.askopenfilename(title="Choose an NZB", filetypes=[("NZB", "*.nzb")])
        if not path:
            return
        from_index = messagebox.askyesno("Where did this NZB come from?",
                                         "Did you download this NZB from a search on an independent index, such as Binsearch?\n\n"
                                         "Answer No for an NZB from your own upload. It can confirm the files exist, but not that readers can find them.")
        self.run_job(lambda j: self.app.check_nzb(j, Path(path), from_index))

    def upload_again(self):
        if messagebox.askyesno("Upload again", "Post a second copy under a new release identifier?\n\nOnly do this after checking that the first upload is not on the index."):
            self.run_job(self.app.retry_upload)

    def change_board(self):
        def load():
            forum = self.app.forum()
            return forum.ok(forum.request("GET", "/capabilities"), "Loading boards").get("boards", [])

        self.say("Loading boards…", "busy")
        self.worker.run(load, done=self.choose_board, failed=self.fail)

    def choose_board(self, boards):
        if not boards:
            self.say("This forum account has no boards open to publishing. Ask staff to grant access.", "error")
            return
        self.say("Choose a board for this release.")
        choices = board_choices(boards)
        top = tk.Toplevel(self.root, padx=12, pady=8)
        top.title("Change board")
        top.transient(self.root)
        var = tk.StringVar()
        ttk.Label(top, text="Publish this release on:").pack(anchor="w")
        box = ttk.Combobox(top, textvariable=var, values=list(choices), state="readonly", width=40)
        box.pack(fill="x", pady=6)
        box.focus_set()

        def publish():
            slug = choices[var.get()]  # read on the Tk thread; the worker must not touch Tk variables
            top.destroy()
            self.run_job(lambda j: self.app.retarget(j, slug, None))

        button = ttk.Button(top, text="Publish there", command=publish, state="disabled")
        button.pack(anchor="e")
        box.bind("<<ComboboxSelected>>", lambda _e: button.state(["!disabled"]))

    def tick(self):
        """Refresh the job view and run index checks that have come due while the app is open."""
        if self.current == "Job" and self.job_id:
            self.refresh_job()
            job = self.app.store.get(self.job_id)
            due = job["state"] in ("waiting_index", "publishing") and (job.get("next_check_at") or 0) <= time.time()
            if due and not self.worker.busy:
                self.worker.run(self.app.resume, self.job_id, done=self.job_step, failed=self.job_failed)
        self.root.after(1000, self.tick)


def main() -> None:
    parser = argparse.ArgumentParser(description="abook release uploader")
    parser.add_argument("--prototype", action="store_true", help="simulated job states for review")
    args = parser.parse_args()
    root = tk.Tk()
    if args.prototype:
        import prototype
        backend = prototype.SimulatedUploader()
        prototype.add_menu(root, backend)
    else:
        backend = uploader.Uploader(uploader.Store(uploader.data_dir()), uploader.Vault())
    App(root, backend)
    root.mainloop()


if __name__ == "__main__":
    main()
