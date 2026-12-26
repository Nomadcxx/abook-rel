#!/usr/bin/env python3
"""abook release uploader: desktop app.

The window drives the same Uploader as the headless CLI on one worker thread,
which runs requests in order. Results come back through a queue serviced with
Tk's after(), so file, network and process work never blocks the interface.
theme.py gives it the forum's look.

    python3 desktop.py              the real app
    python3 desktop.py --prototype  the same screens against simulated job states

The upstream Nyuu GUI (marduk191/Nyuu_GUI at 0421660, MIT) was compared for its
file picker and progress display. Native ttk widgets were as small and clearer,
so no upstream source is copied.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import queue
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import media
import theme
import uploader
import usenet
from theme import C

# Steps for a job published once uploaded (the default), and for one that waits for the index first.
STEPS_PUBLISH_FIRST = [
    ("Prepare files", {"draft", "prepared"}),
    ("Upload to Usenet", {"uploading", "upload_uncertain"}),
    ("Publish on the forum", {"ready", "publishing", "error"}),
    ("Find on an index", {"published", "pending_approval"}),
]
STEPS_INDEX_FIRST = [
    ("Prepare files", {"draft", "prepared"}),
    ("Upload to Usenet", {"uploading", "upload_uncertain"}),
    ("Wait for the index", {"waiting_index", "paused", "ready"}),
    ("Publish on the forum", {"publishing", "published", "pending_approval", "error"}),
]
DONE_STATES = set(uploader.DONE_STATES)
QUEUED = {"draft", "prepared"}
ATTENTION = {"upload_uncertain", "paused", "error"}
STATE_TEXT = {
    "draft": "Queued",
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
                   "uploaded; waiting for the index", "uploaded; publishing before the index lists it", "manual recheck",
                   "retrying with a new destination"}
# Two columns of (section, note, fields); a field is (setting, label, secret). "board" is the board picker.
SETUP_COLUMNS = [
    [("Forum", "Get a key on the forum: your name → Settings → Security → API keys. Create a full key, not a read-only "
               "one; it starts with abook_. Publishing also needs the Uploader group, which a moderator or admin adds. "
               "That page says what your account can do.",
      [("forum_url", "Forum address", False), ("forum_key", "API key", True), ("board", "Default board", False)]),
     ("Tools", "Leave blank to use the copy that came with the app." if uploader.BUNDLED_TOOLS else "Leave blank to use the program on your PATH.",
      [("tool_ffprobe", "FFprobe", False), ("tool_7z", "7-Zip", False), ("tool_par2", "par2", False), ("tool_nyuu", "Nyuu", False)])],
    [("Usenet server", "Connections is posting connections (default 12; Nyuu adds 1-4 check connections). Leave Newsgroup as alt.binaries.mp3.abooks and Poster blank for a random From header.",
      [("usenet_host", "Server", False), ("usenet_port", "TLS port", False), ("usenet_user", "Username", False),
       ("usenet_password", "Password", True), ("usenet_connections", "Connections", False),
       ("group", "Newsgroup", False), ("poster", "Poster (optional)", False)]),
     ("Index", "The app checks NZBKing first, then NZBIndex, then Binsearch. NZBKing needs a free account and NZBIndex an "
               "API key; leave either blank to skip it. Binsearch needs neither.",
      [("nzbking_user", "NZBKing username", False), ("nzbking_password", "NZBKing password", True),
       ("nzbindex_key", "NZBIndex API key", True), ("publish_after", "Publish", False)])],
]
PUBLISH_CHOICES = (("upload", "As soon as the upload is confirmed"), ("index", "After an index lists the release"))
SETUP_DEFAULTS = {"forum_url": uploader.FORUM_URL, "usenet_port": "563", "usenet_connections": str(uploader.DEFAULT_CONNECTIONS), "group": uploader.DEFAULT_GROUP}
ABRIDGED_CHOICES = (("No (Unabridged)", "No"), ("Yes (Abridged)", "Yes"), ("Not specified", ""))
ABRIDGED_TO_LABEL = {value: label for label, value in ABRIDGED_CHOICES}
ABRIDGED_FROM_LABEL = {label: value for label, value in ABRIDGED_CHOICES}
# Three label and field pairs per row on Review.
REVIEW_FIELDS = (
    ("title", "Title"), ("author", "Author"), ("narrator", "Narrator"),
    ("series", "Series"), ("seriesNumber", "Number"), ("year", "Year"),
    ("audiobookCopyright", "Audio year"), ("publisher", "Publisher"), ("abridged", "Abridged"),
    ("coverUrl", "Cover URL"), ("tags", "Genre / Tags"), ("proxyFor", "Proxy for"),
    ("audibleAsin", "Audible ASIN"),
)


def duration_text(seconds: float) -> str:
    hours, rest = divmod(int(seconds), 3600)
    return f"{hours} h {rest // 60:02d} min"


def board_choices(boards: list[dict]) -> dict[str, str]:
    return {f"{b['name']} ({b['slug']})" + (" · not public" if b.get("parking") else ""): b["slug"] for b in boards}


def duplicate_label(dup: dict) -> str:
    bits = [b for b in (dup.get("board"), dup.get("parked") and "parked, not public", dup.get("narrator") and f"Read by {dup['narrator']}", dup.get("format")) if b]
    extra = f" · {' · '.join(bits)}" if bits else ""
    return f"{dup.get('title')} (#{dup.get('id')}{extra})"


def job_steps(job: dict) -> tuple[list[str], int | None]:
    """The job's step names and its current step, or None once every step is done."""
    steps = STEPS_PUBLISH_FIRST if job["data"].get("publishAfter") == "upload" else STEPS_INDEX_FIRST
    if job["state"] in DONE_STATES and not uploader.index_pending(job):
        return [name for name, _ in steps], None
    return [name for name, _ in steps], next((i for i, (_n, states) in enumerate(steps) if job["state"] in states), None)


def needs_attention(job: dict) -> bool:
    """Stuck until the uploader acts, including a published release no index has listed in time."""
    stopped = uploader.index_pending(job) and not job["next_check_at"]
    return job["state"] in ATTENTION or uploader.index_overdue(job) or stopped


def state_text(job: dict) -> str:
    if job["data"].get("parked") and job["state"] in DONE_STATES:
        return "Parked, not public yet" + (" · waiting for moderator approval" if job["state"] == "pending_approval" else "")
    return STATE_TEXT.get(job["state"], job["state"])


def job_status(job: dict) -> str:
    text = state_text(job)
    if uploader.index_pending(job):
        if uploader.index_overdue(job) or not job["next_check_at"]:
            return text + " · not on an index yet"
        return text + " · checking the index"
    return text


class Worker:
    """Runs calls one at a time, in the order asked, on a background thread; callbacks run on the Tk thread."""

    def __init__(self, root: tk.Misc):
        self.root, self.tasks, self.results, self.pending = root, queue.Queue(), queue.Queue(), 0
        threading.Thread(target=self._serve, daemon=True).start()
        root.after(100, self._poll)

    @property
    def busy(self) -> bool:
        return self.pending > 0

    def run(self, fn, *args, done=None, failed=None) -> None:
        self.pending += 1
        self.tasks.put((fn, args, done, failed))

    def _serve(self):
        while True:
            fn, args, done, failed = self.tasks.get()
            try:
                self.results.put((done, fn(*args), None))
            except Exception as exc:  # reported to the user on the Tk thread
                self.results.put((failed, None, exc))

    def _poll(self):
        try:
            while True:
                callback, value, error = self.results.get_nowait()
                self.pending -= 1
                if callback:
                    callback(error if error else value)
        except queue.Empty:
            pass
        finally:
            self.root.after(100, self._poll)


class App(ttk.Frame):
    def __init__(self, root: tk.Tk, app: uploader.Uploader):
        self.theme = t = theme.Theme(root)
        super().__init__(root)
        self.root, self.app = root, app
        self.worker = Worker(root)
        self.review_data: dict | None = None
        self.review_boards: dict[str, str] = {}
        self.duplicates: dict[str, dict] = {}
        self.dup_seq = 0
        self.dup_timer: str | None = None
        self.last_dup_query: tuple[str, str, str] | None = None
        self.job_id: str | None = None
        self.working_on: str | None = None  # the job a run_job call is working on
        self.status_key: tuple | None = None
        self.actions_key: tuple | None = None
        self.batch: list[tuple[str, list[Path]]] = []  # books from a folder still to review
        self.batch_total, self.batch_skipped = 0, []
        self.creating = False
        self.queue_running = False  # Start queue was pressed and that run has not returned
        self.batch_book: tuple[str, list[Path]] | None = None  # the folder's book under review; None while reviewing a separate one
        self.reading = False  # a review is being read
        self.filled: dict[str, str] = {}  # what the app put in each Review field, to tell edits from it
        self.preview_wanted = False
        self.preview_seq = 0
        self.preview_timer: str | None = None
        self.hold_until = 0.0  # background runs wait after a failure
        root.title("abook release uploader")
        # Room is left for the title bar and a taskbar. Setup and Review scroll when the window is short.
        width, height = root.winfo_screenwidth(), root.winfo_screenheight() - t.px(80)
        root.geometry(f"{min(t.px(1080), width)}x{min(t.px(980), height)}")
        root.minsize(min(t.px(940), width), min(t.px(600), height))
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        self.grid(sticky="nsew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        self.build_header()
        self.body = ttk.Frame(self, padding=(t.px(28), t.px(16)))
        self.body.grid(row=2, column=0, sticky="nsew")
        self.body.columnconfigure(0, weight=1)
        self.body.rowconfigure(0, weight=1)
        t.rule(self).grid(row=3, column=0, sticky="ew")
        status = ttk.Frame(self, style="Masthead.TFrame", padding=(t.px(20), t.px(8)))
        status.grid(row=4, column=0, sticky="ew")
        self.status_mark = ttk.Label(status, style="Mark.TLabel", width=2, anchor="center")
        self.status_mark.pack(side="left")
        self.status = ttk.Label(status, text="", style="Status.TLabel", anchor="w")
        self.status.pack(side="left", fill="x", expand=True)

        self.screens = {"Setup": self.build_setup(), "New release": self.build_new(), "Review": self.build_review(), "Jobs": self.build_job()}
        self.root.bind("<Return>", self.on_return)
        self.root.bind_class("TButton", "<Return>", lambda e: e.widget.invoke())
        self.root.bind("<FocusIn>", self.scroll_to_focus)
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.unbind_class("TCombobox", sequence)  # the wheel must never change a board by accident
            self.root.bind(sequence, self.on_wheel)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(1000, self.tick)
        self.start_screen()

    def on_close(self):
        if self.working() and not messagebox.askyesno(
                "Close the uploader", "A release is still being worked on. If you close now, its upload may stop partway.\n\n"
                "The app checks what reached the server the next time you open it. Close anyway?"):
            return
        try:
            self.app.store.close()
        finally:
            self.root.destroy()

    def working(self) -> bool:
        """True while a release is being built, uploaded or published. A routine index check does not count."""
        job_id = self.app.active_job or self.working_on
        return self.queue_running or self.creating or bool(
            job_id and any(j["id"] == job_id and j["state"] in ("draft", "prepared", "uploading", "ready", "publishing")
                           for j in self.app.store.latest(1000)))

    # helpers

    def build_header(self):
        t = self.theme
        header = ttk.Frame(self, style="Masthead.TFrame", padding=(t.px(20), t.px(12)))
        header.grid(row=0, column=0, sticky="ew")
        brand = ttk.Frame(header, style="Masthead.TFrame")
        brand.pack(side="left")
        if t.logo:
            ttk.Label(brand, image=t.logo, style="Brand.TLabel").grid(row=0, column=0, rowspan=2, padx=(0, t.px(12)))
        # Drawn as canvas text so the amber dot sits tight between the words, as on the forum.
        font = t.fonts["wordmark"]
        wordmark = tk.Canvas(brand, background=C["masthead"], highlightthickness=0, borderwidth=0,
                             width=font.measure("abook.link"), height=font.metrics("linespace"))
        x = 0
        for text, colour in (("abook", C["ink"]), (".", C["signal"]), ("link", C["ink"])):
            wordmark.create_text(x, 0, text=text, fill=colour, font=font, anchor="nw")
            x += font.measure(text)
        wordmark.grid(row=0, column=1, sticky="sw")
        ttk.Label(brand, text="RELEASE UPLOADER", style="Tagline.TLabel").grid(row=1, column=1, sticky="nw", pady=(t.px(2), 0))
        nav = ttk.Frame(header, style="Masthead.TFrame")
        nav.pack(side="right")
        self.nav = {}
        for name in ("Setup", "New release", "Review", "Jobs"):
            button = ttk.Button(nav, text=name, style="Nav.TButton", command=lambda n=name: self.show(n))
            button.pack(side="left", padx=(t.px(2), 0))
            self.nav[name] = button
        t.rule(self).grid(row=1, column=0, sticky="ew")

    def heading(self, frame, title: str, note: str = "", span: int = 2) -> ttk.Label:
        """Screen title and the muted line under it, in rows 0 and 1."""
        t = self.theme
        ttk.Label(frame, text=title, style="Title.TLabel").grid(row=0, column=0, columnspan=span, sticky="w")
        label = ttk.Label(frame, text=note, style="Muted.TLabel", wraplength=t.px(920), justify="left")
        label.grid(row=1, column=0, columnspan=span, sticky="w", pady=(t.px(2), t.px(10)))
        return label

    def section(self, parent, row: int, text: str, span: int = 2, top: int = 10) -> None:
        """The forum's ruled section head: a short rule, the title, then a rule to the edge."""
        t = self.theme
        head = ttk.Frame(parent)
        head.grid(row=row, column=0, columnspan=span, sticky="ew", pady=(t.px(top), t.px(5)))
        head.columnconfigure(2, weight=1)
        t.rule(head, width=t.px(14)).grid(row=0, column=0)
        ttk.Label(head, text=text, style="Head.TLabel").grid(row=0, column=1, padx=t.px(8))
        t.rule(head).grid(row=0, column=2, sticky="ew")

    def panel(self, parent) -> tuple[tk.Frame, ttk.Label]:
        """A notice box with a coloured left bar, as on the forum."""
        t = self.theme
        box = tk.Frame(parent, background=C["paper2"], highlightthickness=1, highlightbackground=C["rule"], highlightcolor=C["rule"])
        bar = tk.Frame(box, width=t.px(3), background=C["signal"])
        bar.pack(side="left", fill="y")
        label = ttk.Label(box, text="", style="Panel.TLabel", wraplength=t.px(860), justify="left", padding=(t.px(14), t.px(9)))
        label.pack(side="left", fill="x", expand=True)
        box.bar = bar
        return box, label

    def say(self, text: str, kind: str = "info") -> None:
        """Status line text, with a mark and colour that repeat the meaning of the text."""
        mark, colour = {"info": ("•", C["muted"]), "ok": ("✓", C["good"]), "busy": ("…", C["signal"]), "error": ("!", C["error"])}[kind]
        self.status_mark.configure(text=mark, foreground=colour)
        self.status.configure(text=text)

    def fail(self, error: Exception, focus: tk.Widget | None = None) -> None:
        message = str(error) if isinstance(error, (uploader.UploaderError, media.MediaError, usenet.UsenetError, ConnectionError)) \
            else "Something went wrong. Details were not shown because they may include private values."
        self.say(message, "error")
        if focus is not None:
            if isinstance(focus, ttk.Entry):  # includes Combobox; labelled() clears it on the next edit
                focus.state(["invalid"])
            focus.focus_set()

    def show(self, name: str) -> None:
        for frame in self.screens.values():
            frame.grid_remove()
        self.screens[name].grid(row=0, column=0, sticky="nsew")
        for key, button in self.nav.items():
            button.state(["selected"] if key == name else ["!selected"])
        self.current = name
        if name == "Jobs":
            self.status_key = self.actions_key = None
            self.refresh_jobs()

    def on_return(self, event):
        """Return continues from the book title. Elsewhere it only presses the focused button."""
        if event.widget is self.title_entry:
            self.read_files()

    def scroll_area(self, parent) -> ttk.Frame:
        """A frame that fills row 0 of parent and scrolls when it is taller than the space there."""
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        canvas = tk.Canvas(parent, background=C["paper"], highlightthickness=0, borderwidth=0, width=1, height=1)
        canvas.grid(row=0, column=0, sticky="nsew")
        self.scrolled(parent, canvas)
        inner = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, window=inner, anchor="nw")

        def fit(_event):
            # The height is left to the content, so a notice that appears later makes the page longer.
            canvas.itemconfigure(window, width=canvas.winfo_width())
            canvas.configure(scrollregion=(0, 0, canvas.winfo_width(), max(canvas.winfo_height(), inner.winfo_reqheight())))

        canvas.bind("<Configure>", fit)
        inner.bind("<Configure>", fit)
        parent.canvas, parent.inner = canvas, inner
        return inner

    def on_wheel(self, event):
        canvas = getattr(self.screens[self.current], "canvas", None)
        if canvas is None or isinstance(event.widget, (ttk.Treeview, tk.Text)) and event.widget.yview() != (0.0, 1.0):
            return
        if canvas.yview() != (0.0, 1.0):
            up = event.num == 4 or event.delta > 0
            canvas.yview_scroll(-1 if up else 1, "units")

    def scroll_to_focus(self, event):
        """Bring a field reached with Tab into view."""
        screen = self.screens.get(getattr(self, "current", ""))
        canvas = getattr(screen, "canvas", None)
        if canvas is None or not str(event.widget).startswith(str(screen.inner) + "."):
            return
        gap, total = self.theme.px(8), max(1, screen.inner.winfo_height())
        top = event.widget.winfo_rooty() - screen.inner.winfo_rooty() - gap
        bottom = top + event.widget.winfo_height() + 2 * gap
        if top < canvas.canvasy(0):
            canvas.yview_moveto(top / total)
        elif bottom > canvas.canvasy(canvas.winfo_height()):
            canvas.yview_moveto((bottom - canvas.winfo_height()) / total)

    def start_screen(self) -> None:
        if not self.app.store.setting("forum_url"):
            self.show("Setup")
            self.say("Enter your forum key and Usenet details to begin.")
            return
        unfinished = [j for j in self.app.store.latest() if j["state"] not in DONE_STATES or uploader.index_pending(j)]
        if unfinished:
            self.job_id = unfinished[0]["id"]
            self.show("Jobs")
            self.say(f"Reopened your jobs: {len(unfinished)} still need something.")
        else:
            self.show("New release")
            self.say("Enter a title and choose the audio files.")

    def labelled(self, parent, row, text, widget, column=0):
        t = self.theme
        ttk.Label(parent, text=text).grid(row=row, column=column, sticky="w", padx=(t.px(18) if column else 0, t.px(10)), pady=t.px(3))
        widget.grid(row=row, column=column + 1, sticky="ew", pady=t.px(3))
        if isinstance(widget, ttk.Entry):
            for sequence in ("<Key>", "<<ComboboxSelected>>"):
                widget.bind(sequence, lambda e: e.widget.state(["!invalid"]), add="+")
        return widget

    # Setup

    def build_setup(self):
        t = self.theme
        screen = ttk.Frame(self.body)
        frame = self.scroll_area(screen)
        frame.columnconfigure(0, weight=1, uniform="setup")
        frame.columnconfigure(2, weight=1, uniform="setup")
        frame.columnconfigure(1, minsize=t.px(36))
        self.heading(frame, "Setup", "Connect your forum account and Usenet server. Keys and passwords stay in your system keyring "
                                     "and are never shown again; leave one blank to keep the saved value.", span=3)
        self.setup_vars, self.setup_entries = {}, {}
        for column, sections in zip((0, 2), SETUP_COLUMNS):
            box = ttk.Frame(frame)
            box.grid(row=2, column=column, sticky="new")
            box.columnconfigure(1, weight=1)
            row = 0
            for title, note, fields in sections:
                self.section(box, row, title, top=0 if row == 0 else 14)
                row += 1
                if note:
                    ttk.Label(box, text=note, style="Muted.TLabel", wraplength=t.px(420), justify="left").grid(
                        row=row, column=0, columnspan=2, sticky="w", pady=(0, t.px(4)))
                    row += 1
                for key, label, secret in fields:
                    if key == "publish_after":
                        self.publish_var = tk.StringVar(value=self.app.store.setting("publish_after") or "upload")
                        ttk.Label(box, text=label).grid(row=row, column=0, sticky="nw", padx=(0, t.px(12)), pady=t.px(3))
                        choices = ttk.Frame(box)
                        choices.grid(row=row, column=1, sticky="w")
                        for value, text in PUBLISH_CHOICES:
                            ttk.Radiobutton(choices, text=text, variable=self.publish_var, value=value).pack(anchor="w")
                    elif key == "board":
                        self.board_var = tk.StringVar(value=self.app.store.setting("board") or "")
                        self.board_box = self.labelled(box, row, label, ttk.Combobox(box, textvariable=self.board_var, state="readonly"))
                    else:
                        var = tk.StringVar(value="" if secret else (self.app.store.setting(key, SETUP_DEFAULTS.get(key, "")) or ""))
                        self.setup_entries[key] = self.labelled(box, row, label, ttk.Entry(box, textvariable=var, show="•" if secret else ""))
                        self.setup_vars[key] = var
                    row += 1
        footer = ttk.Frame(screen)
        footer.grid(row=1, column=0, sticky="ew", pady=(t.px(12), 0))
        footer.columnconfigure(0, weight=1)
        self.setup_result = ttk.Label(footer, text="", style="Muted.TLabel", wraplength=t.px(680), justify="left")
        self.setup_result.grid(row=0, column=0, sticky="w")
        ttk.Button(footer, text="Test and save", style="Primary.TButton", command=self.save_setup).grid(row=0, column=1, sticky="e")
        return screen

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
        values["publish_after"] = self.publish_var.get()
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
        saved_slug = self.app.store.setting("board")
        for label, slug in self.boards.items():
            if slug == saved_slug:
                self.board_var.set(label)
                break
        tools = ", ".join(f"{k} {v or 'missing'}" for k, v in result["tools"].items())
        lines = [f"Usenet: {result['greeting']}", f"Tools: {tools}"]
        if warning := result.get("warning"):
            lines.append(f"Warning: {warning}")
        self.setup_result.configure(text="\n".join(lines))
        if not result["boards"]:
            self.say("This forum account has no boards open to publishing. Ask a moderator or admin for publishing access.", "error")
        elif saved_slug not in self.boards.values():
            self.board_box.focus_set()
            self.say("Choose a default forum board, then press Test and save again.")
        elif warning:
            self.setup_entries["group"].focus_set()
            self.say(warning + " Change Newsgroup and press Test and save again.", "error")
        else:
            self.say("Setup complete.", "ok")
            self.show("New release")

    # New release

    def build_new(self):
        t = self.theme
        frame = ttk.Frame(self.body)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(3, weight=1)
        self.heading(frame, "New release", "Enter the book title and choose its audio: M4B/M4A file(s), or every MP3 track of one book. "
                                           "To queue several books, add a folder that holds one subfolder per book.")
        self.title_var = tk.StringVar()
        self.title_entry = self.labelled(frame, 2, "Book title", ttk.Entry(frame, textvariable=self.title_var))
        ttk.Label(frame, text="Audio files").grid(row=3, column=0, sticky="nw", padx=(0, t.px(12)), pady=(t.px(14), 0))
        box = ttk.Frame(frame)
        box.grid(row=3, column=1, sticky="nsew", pady=(t.px(10), 0))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        # One row per file, keyed by its full path: the name, then the folder it is in.
        self.files = ttk.Treeview(box, columns=("folder",), selectmode="extended", height=8)
        self.files.heading("#0", text="File", anchor="w")
        self.files.heading("folder", text="Folder", anchor="w")
        self.files.column("#0", width=t.px(280), stretch=False)
        self.files.column("folder", width=t.px(320))
        self.files.grid(row=0, column=0, sticky="nsew")
        self.scrolled(box, self.files)
        buttons = ttk.Frame(frame)
        buttons.grid(row=4, column=1, sticky="ew", pady=(t.px(12), 0))
        ttk.Button(buttons, text="Add files…", command=self.add_files).pack(side="left")
        ttk.Button(buttons, text="Add a folder of books…", command=self.add_folder).pack(side="left", padx=(t.px(8), 0))
        ttk.Button(buttons, text="Remove selected", command=lambda: self.files.delete(*self.files.selection())).pack(side="left", padx=t.px(8))
        ttk.Button(buttons, text="Clear", command=lambda: self.files.delete(*self.files.get_children())).pack(side="left")
        ttk.Button(buttons, text="Continue", style="Primary.TButton", command=self.read_files).pack(side="right")
        return frame

    def add_files(self):
        for name in filedialog.askopenfilenames(title="Choose audio files", filetypes=[("Audiobook", "*.m4b *.m4a *.mp3"), ("All files", "*")]):
            self.add_file(name)

    def add_file(self, name: str) -> None:
        if not self.files.exists(name):
            path = Path(name)
            self.files.insert("", "end", iid=name, text=path.name, values=(str(path.parent),))

    def add_folder(self):
        folder = filedialog.askdirectory(title="Choose a folder with one subfolder per book")
        if not folder:
            return
        books = media.book_folders(Path(folder))
        if not books:
            self.fail(uploader.UploaderError("No subfolder there holds audio files. Give each book its own folder."))
            return
        if self.wait_for_book():
            return
        # A second folder joins the one under review, which goes on from the book on screen.
        self.return_to_folder()
        self.batch += books
        self.batch_total += len(books)
        self.next_book()

    def wait_for_book(self) -> bool:
        """True, with a note, while a book is being read or saved."""
        if self.reading or self.creating:
            self.say("Wait for the last book to finish loading, then try again.", "busy")
        return self.reading or self.creating

    def return_to_folder(self) -> None:
        """Put the folder's book under review back at the front, to come up again after a separate book."""
        if self.batch_book:
            self.batch.insert(0, self.batch_book)
            self.batch_book = None

    def leave_folder(self) -> None:
        self.batch, self.batch_total, self.batch_skipped, self.batch_book = [], 0, [], None

    def skip_book(self):
        if not self.wait_for_book():
            self.next_book()

    def next_book(self):
        """Review the next book from the folder, or show the queue once every book is reviewed."""
        if not self.batch:
            total, skipped = self.batch_total, self.batch_skipped
            self.leave_folder()
            self.show("Jobs")
            note = f" Skipped {len(skipped)}: {skipped[0]}" + (" and more." if len(skipped) > 1 else "") if skipped else ""
            self.say(f"Reviewed {total} books.{note}", "error" if skipped else "ok")
            return
        self.batch_book = title, files = self.batch.pop(0)
        self.title_var.set(title)
        self.files.delete(*self.files.get_children())
        for path in files:
            self.add_file(str(path))
        self.read_files()

    def book_failed(self, error, separate=False):
        self.reading = False
        if separate or not self.batch_total:
            self.fail(error)
            return
        self.batch_skipped.append(f"{self.title_var.get()} ({error})")
        self.next_book()

    def scrolled(self, parent, view) -> None:
        """A vertical scrollbar beside view in parent's grid, shown only while the content overflows."""
        scroll = ttk.Scrollbar(parent, command=view.yview)

        def update(first, last):
            scroll.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                scroll.grid_remove()
            else:
                scroll.grid(row=0, column=1, sticky="ns", padx=(self.theme.px(4), 0))

        view.configure(yscrollcommand=update)

    def read_files(self):
        if self.wait_for_book():
            return
        title = self.title_var.get().strip()
        if not title:
            self.fail(uploader.UploaderError("Enter the book title."), self.title_entry)
            return
        if not self.files.get_children():
            self.fail(uploader.UploaderError("Add the audio files."), self.files)
            return
        self.say("Reading the files and looking up the book…", "busy")
        files = [Path(f) for f in self.files.get_children()]
        # Files from outside the folder's current book are a separate book, reviewed before the folder goes on.
        separate = bool(self.batch_total) and not (
            self.batch_book and {f.resolve() for f in files} & {f.resolve() for f in self.batch_book[1]})
        self.reading = True
        self.worker.run(self.app.review, title, files, done=lambda r: self.review_done(r, separate),
                        failed=lambda e: self.book_failed(e, separate))

    # Review

    def build_review(self):
        t = self.theme
        screen = ttk.Frame(self.body)
        frame = self.scroll_area(screen)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        self.summary = self.heading(frame, "Review the release", span=1)
        self.section(frame, 2, "Matching editions", span=1, top=0)
        editions = ttk.Frame(frame)
        editions.grid(row=3, column=0, sticky="nsew")
        editions.columnconfigure(0, weight=1)
        editions.rowconfigure(0, weight=1)
        self.editions = ttk.Treeview(editions, columns=("author", "narrator", "year", "source"), height=3, selectmode="browse")
        for column, text, width in (("#0", "Edition", 260), ("author", "Author", 160), ("narrator", "Narrator", 160), ("year", "Year", 64), ("source", "Source", 110)):
            self.editions.heading(column, text=text, anchor="w")
            self.editions.column(column, width=t.px(width), stretch=column == "#0")
        self.editions.grid(row=0, column=0, sticky="nsew")
        self.scrolled(editions, self.editions)
        self.editions.bind("<<TreeviewSelect>>", lambda _e: self.apply_edition())

        self.section(frame, 4, "Book details", span=1)
        form = ttk.Frame(frame)
        form.grid(row=5, column=0, sticky="ew")
        for column in (1, 3, 5):
            form.columnconfigure(column, weight=1)
        self.field_vars, self.field_entries = {}, {}
        for i, (key, label) in enumerate(REVIEW_FIELDS):
            var = tk.StringVar()
            if key == "abridged":
                widget = ttk.Combobox(form, textvariable=var, values=[lbl for lbl, _ in ABRIDGED_CHOICES], state="readonly", width=14)
            else:
                widget = ttk.Entry(form, textvariable=var, width=12)
            self.field_entries[key] = self.labelled(form, i // 3, label, widget, column=(i % 3) * 2)
            self.field_vars[key] = var
            var.trace_add("write", lambda *_a: self.schedule_preview())
            if key in ("title", "author", "series"):
                widget.bind("<KeyRelease>", lambda _e: self.schedule_dup_check(), add="+")
        notes_row = (len(REVIEW_FIELDS) - 1) // 3  # Notes fills the rest of the last row of fields
        desc_row = notes_row + 1
        self.notes_var = tk.StringVar()
        ttk.Label(form, text="Notes").grid(row=notes_row, column=2, sticky="w", padx=(t.px(18), t.px(10)), pady=t.px(3))
        self.notes_entry = ttk.Entry(form, textvariable=self.notes_var)
        self.notes_entry.grid(row=notes_row, column=3, columnspan=3, sticky="ew", pady=t.px(3))
        ttk.Label(form, text="Description").grid(row=desc_row, column=0, sticky="nw", padx=(0, t.px(10)), pady=(t.px(7), t.px(3)))
        self.description = tk.Text(form, height=3, wrap="word", undo=True)
        t.text(self.description, field=True)
        self.description.grid(row=desc_row, column=1, columnspan=5, sticky="ew", pady=t.px(3))
        # Tab moves on as in the other fields; Return adds a line here instead of publishing (see on_return).
        self.description.bind("<Tab>", lambda e: (e.widget.tk_focusNext().focus_set(), "break")[1])

        self.dup_panel, self.dup_notice = self.panel(frame)
        self.dup_panel.bar.configure(background=C["error"])
        self.dup_panel.grid(row=6, column=0, sticky="ew", pady=(t.px(8), 0))
        self.dup_panel.grid_remove()

        self.section(frame, 7, "Where to post", span=1)
        self.target_var = tk.StringVar(value="thread")
        target = ttk.Frame(frame)
        target.grid(row=8, column=0, sticky="ew")
        thread_row = ttk.Frame(target)
        thread_row.pack(fill="x", pady=(0, t.px(4)))
        ttk.Radiobutton(thread_row, text="Start a new release thread on", variable=self.target_var, value="thread", command=self.update_preview).pack(side="left")
        self.review_board_var = tk.StringVar()
        self.review_board_box = ttk.Combobox(thread_row, textvariable=self.review_board_var, state="readonly")
        self.review_board_box.pack(side="left", fill="x", expand=True, padx=(t.px(10), 0))
        self.review_board_box.bind("<<ComboboxSelected>>", lambda _e: (self.target_var.set("thread"), self.update_preview()))

        reply = ttk.Frame(target)
        reply.pack(fill="x")
        self.reply_button = ttk.Radiobutton(reply, text="Add a reply to", variable=self.target_var, value="reply", command=self.update_preview)
        self.reply_button.pack(side="left")
        self.duplicate_var = tk.StringVar()
        self.duplicate_box = ttk.Combobox(reply, textvariable=self.duplicate_var, state="readonly")
        self.duplicate_box.pack(side="left", fill="x", expand=True, padx=(t.px(10), t.px(8)))
        self.duplicate_box.bind("<<ComboboxSelected>>", lambda _e: (self.target_var.set("reply"), self.update_preview()))
        self.open_dup_button = ttk.Button(reply, text="Open thread", command=self.open_selected_duplicate)
        self.open_dup_button.pack(side="left")
        self.open_dup_button.state(["disabled"])

        # The preview and the buttons stay in view while the form scrolls.
        preview, self.subject = self.panel(screen)
        preview.grid(row=1, column=0, sticky="ew", pady=t.px(10))
        actions = ttk.Frame(screen)
        actions.grid(row=2, column=0, sticky="ew")
        ttk.Button(actions, text="Check post", command=self.update_preview).pack(side="left")
        ttk.Button(actions, text="Check duplicates", command=self.check_duplicates_now).pack(side="left", padx=(t.px(8), 0))
        self.review_buttons = ttk.Frame(actions)
        self.review_buttons.pack(side="right")
        self.confirm_button = ttk.Button(self.review_buttons, text="Upload and publish", style="Primary.TButton", command=self.confirm)
        self.queue_button = ttk.Button(self.review_buttons, text="Add to queue", command=lambda: self.confirm(start=False))
        self.skip_button = ttk.Button(self.review_buttons, text="Skip book", command=self.skip_book)
        return screen

    def update_review_buttons(self):
        """In a folder of books, queue each one; the last review offers to start everything queued."""
        queued = sum(1 for j in self.app.store.latest(1000) if j["state"] in QUEUED)
        for button in (self.confirm_button, self.queue_button, self.skip_button):
            button.pack_forget()
        gap = self.theme.px(8)
        if self.batch:
            self.queue_button.configure(style="Primary.TButton")
            self.queue_button.pack(side="right")
        else:
            self.confirm_button.configure(text=f"Upload and publish all {queued + 1}" if queued else "Upload and publish")
            self.confirm_button.pack(side="right")
            self.queue_button.configure(style="TButton")
            self.queue_button.pack(side="right", padx=(0, gap))
        if self.batch_total:
            self.skip_button.pack(side="right", padx=(0, gap))

    def render_duplicates(self, duplicates: list[dict]):
        if self.review_data is not None:
            self.review_data["duplicates"] = duplicates
        selected_id = None
        if cur := self.duplicates.get(self.duplicate_var.get()):
            selected_id = cur.get("id")
        self.duplicates = {duplicate_label(d): d for d in duplicates}
        labels = list(self.duplicates)
        self.duplicate_box.configure(values=labels)
        if selected_id:
            keep = next((lbl for lbl, d in self.duplicates.items() if d.get("id") == selected_id), "")
            self.duplicate_var.set(keep)
        elif labels:
            self.duplicate_var.set(labels[0])
        else:
            self.duplicate_var.set("")
            if self.target_var.get() == "reply":
                self.target_var.set("thread")
        state = ["!disabled"] if labels else ["disabled"]
        self.reply_button.state(state)
        self.duplicate_box.state(state)
        self.open_dup_button.state(state)
        if duplicates:
            top = duplicates[:3]
            lines = [f"Already on abook.link? {len(duplicates)} likely match(es) found — open to compare narrator/quality, or reply to the existing thread:"]
            lines += [f"• {duplicate_label(d)}" for d in top]
            if len(duplicates) > 3:
                lines.append(f"  … and {len(duplicates) - 3} more in the Reply dropdown below.")
            self.dup_notice.configure(text="\n".join(lines))
            self.dup_panel.grid()
        else:
            self.dup_panel.grid_remove()

    def open_selected_duplicate(self):
        dup = self.duplicates.get(self.duplicate_var.get()) or (next(iter(self.duplicates.values())) if self.duplicates else None)
        if dup and dup.get("url"):
            webbrowser.open(dup["url"])

    def schedule_dup_check(self):
        if self.dup_timer:
            self.root.after_cancel(self.dup_timer)
        self.dup_timer = self.root.after(750, self._run_scheduled_dup_check)

    def _run_scheduled_dup_check(self):
        self.dup_timer = None
        if self.current == "Review" and self.review_data:
            self.check_duplicates_now(silent=True)

    def check_duplicates_now(self, silent: bool = False):
        if not self.review_data:
            return
        title = self.field_vars["title"].get().strip()
        author = self.field_vars["author"].get().strip()
        series = self.field_vars["series"].get().strip()
        key = (title, author, series)
        if len(title) < 3 and len(author) < 3:
            return
        if silent and key == self.last_dup_query:
            return
        self.last_dup_query = key
        seq = self.dup_seq = self.dup_seq + 1
        if not silent:
            self.say("Checking the forum catalogue for duplicates…", "busy")

        def done(dups):
            if seq != self.dup_seq or not self.review_data:
                return
            self.render_duplicates(dups)
            if not silent:
                if dups:
                    self.say(f"Found {len(dups)} possible duplicate(s) on abook.link.", "info")
                else:
                    self.say("No existing releases matched on abook.link.", "ok")

        def failed(error):
            if seq == self.dup_seq and not silent:
                self.fail(error)

        self.worker.run(self.app.find_duplicates, title, author, series, done=done, failed=failed)

    def review_done(self, review, separate=False):
        self.reading = False
        if separate:
            self.return_to_folder()
        self.review_data = review
        self.filled = {}
        self.last_dup_query = None
        audio = review["audio"]
        chapters = review["measured"].get("chapters")
        chap_text = f" · {chapters} chapters" if chapters else ""
        place = f"Book {self.batch_total - len(self.batch)} of {self.batch_total} · " if self.batch_total else ""
        if separate:
            place = f"Separate book, then back to your folder ({len(self.batch)} left) · "
        self.summary.configure(text=f"{place}{audio['format']} · {audio['tracks']} file(s){chap_text} · {duration_text(audio['duration'])} · "
                                    f"{media.human_size(audio['size'])}")
        self.editions.delete(*self.editions.get_children())
        self.editions.insert("", "end", iid="none", text="None of these (use file tags and my entries)")
        for i, s in enumerate(review["suggestions"]):
            self.editions.insert("", "end", iid=str(i), text=s.get("title", ""), values=(s.get("author", ""), s.get("narrator", ""), s.get("year", ""), s.get("source", "")))
        self.editions.configure(height=min(5, max(3, len(review["suggestions"]) + 1)))
        self.screens["Review"].canvas.yview_moveto(0)
        choice = "0" if len(review["suggestions"]) == 1 else "none"
        self.editions.selection_set(choice)
        self.review_boards = board_choices(review.get("boards") or [])
        self.review_board_box.configure(values=list(self.review_boards))
        default_slug = self.app.store.setting("board")
        default_label = next((lbl for lbl, slug in self.review_boards.items() if slug == default_slug), next(iter(self.review_boards), ""))
        self.review_board_var.set(default_label)
        self.target_var.set("thread")
        self.render_duplicates(review["duplicates"])
        self.notes_var.set("")
        self.update_review_buttons()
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
        fresh = not self.filled  # a new book; after that, a field that no longer holds what the app put there was edited
        for key, var in self.field_vars.items():
            raw = fields.get(key) or str(chosen.get(key) or "")
            value = ABRIDGED_TO_LABEL.get(raw, ABRIDGED_TO_LABEL["No"]) if key == "abridged" else raw
            if fresh or var.get() == self.filled[key]:
                var.set(value)
                self.filled[key] = value
        text = (fields.get("description") or str(chosen.get("description") or "")).strip()
        if fresh or self.description.get("1.0", "end").strip() == self.filled["description"]:
            self.description.delete("1.0", "end")
            self.description.insert("1.0", text)
            self.filled["description"] = text
        conflicts = uploader.Uploader.conflicts(fields, chosen)
        if conflicts:
            self.say("The file tags disagree with this edition for: " + ", ".join(conflicts) + ". The file tags are kept; edit them if needed.")
        self.update_preview()
        if index >= 0:
            self.check_duplicates_now(silent=True)

    def fields(self):
        manual = {}
        for key, var in self.field_vars.items():
            val = var.get().strip()
            manual[key] = ABRIDGED_FROM_LABEL.get(val, "") if key == "abridged" else val
        manual["description"] = self.description.get("1.0", "end").strip()
        manual["notes"] = self.notes_var.get().strip()
        dup = self.duplicates.get(self.duplicate_var.get()) if self.target_var.get() == "reply" else None
        discussion = dup["id"] if dup else None
        if self.target_var.get() == "reply" and not discussion:
            raise uploader.UploaderError("Choose the existing release to reply to.")
        board = self.review_boards.get(self.review_board_var.get()) or self.app.store.setting("board")
        accept = bool(self.review_data["duplicates"]) and not discussion
        return self.app.compose_fields(self.review_data, manual, self.chosen_index(), accept, discussion), discussion, board

    def field_error(self, error: uploader.UploaderError) -> None:
        self.fail(error, self.field_entries["author"] if "author" in str(error).lower() else self.duplicate_box)

    def schedule_preview(self):
        """Check the post again once typing pauses; the old preview goes at once, since it no longer matches."""
        if not self.review_data:
            return
        if self.preview_timer:
            self.root.after_cancel(self.preview_timer)
        self.preview_seq += 1  # an answer still on its way is for the old fields
        self.subject.configure(text="Checking the forum post…")
        self.preview_timer = self.root.after(750, lambda: self.update_preview(quiet=True))

    def update_preview(self, quiet: bool = False):
        """Show the post as the forum would title it. Quiet checks report in the preview and leave the focus alone."""
        if self.preview_timer:
            self.root.after_cancel(self.preview_timer)
            self.preview_timer = None
        if not self.review_data:
            return
        if self.worker.busy:
            # Checked once the worker is free (see tick), with the fields as they are then.
            self.preview_wanted = True
            self.subject.configure(text="The post is checked once the current step finishes.")
            return
        self.preview_wanted = False
        try:
            fields, discussion, board = self.fields()
        except uploader.UploaderError as exc:
            self.subject.configure(text=str(exc))
            if not quiet:
                self.field_error(exc)
            return
        self.subject.configure(text="Checking the forum post…")
        seq = self.preview_seq = self.preview_seq + 1

        def done(result):
            if seq == self.preview_seq:
                self.subject.configure(text=f"Subject: {result['subject']}\nDestination: {self.destination_text(result['destination'])}")

        def failed(error):
            if seq == self.preview_seq:
                self.subject.configure(text="The post could not be checked. Press Check post to try again.")
                self.fail(error)

        self.worker.run(self.app.preview, self.review_data, fields, discussion, board, done=done, failed=failed)

    @staticmethod
    def destination_text(destination: dict) -> str:
        if destination.get("type") == "reply":
            return f"reply to “{destination.get('subject')}”"
        return f"new thread on {destination.get('boardName') or destination.get('boardSlug')}"

    def confirm(self, start: bool = True):
        """Save the reviewed book as a queued job; with start, run the queue, which handles every queued book in turn."""
        if not self.review_data or self.wait_for_book():
            return
        try:
            fields, discussion, board = self.fields()
        except uploader.UploaderError as exc:
            self.field_error(exc)
            return
        dups = self.review_data.get("duplicates") or []
        if dups and not discussion:
            listing = "\n".join(f"• {duplicate_label(d)}" for d in dups[:4])
            if not messagebox.askyesno(
                "Possible duplicate on abook.link",
                f"This book may already be on the forum:\n\n{listing}\n\n"
                "Start a new release thread anyway? Choose No to inspect or reply to the existing thread instead.",
            ):
                return
        self.creating = True
        reviewed = {Path(f).resolve() for f in self.review_data["files"]}
        self.say("Preparing the job…", "busy")

        def created(job):
            self.creating = False
            self.review_data = None
            self.job_id = job["id"]
            if {Path(f).resolve() for f in self.files.get_children()} == reviewed:  # not another book entered meanwhile
                self.title_var.set("")
                self.files.delete(*self.files.get_children())
            if start:
                self.leave_folder()
                self.start_queue()
                self.show("Jobs")
            elif self.batch_total:
                self.next_book()
            else:
                self.show("Jobs")
                self.say("Added to the queue. Press Start queue when every book is in.", "ok")

        def failed(error):
            self.creating = False
            self.fail(error)

        self.worker.run(self.app.create_job, self.review_data, fields, discussion, board, done=created, failed=failed)

    # Jobs

    def build_job(self):
        t = self.theme
        frame = ttk.Frame(self.body)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        frame.rowconfigure(6, weight=3)
        top = ttk.Frame(frame)
        top.grid(row=0, column=0, sticky="ew")
        ttk.Label(top, text="Jobs", style="Title.TLabel").pack(side="left")
        self.start_button = ttk.Button(top, text="Start queue", style="Primary.TButton", command=self.start_queue)
        box = ttk.Frame(frame)
        box.grid(row=1, column=0, sticky="nsew", pady=(t.px(10), 0))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.job_list = ttk.Treeview(box, columns=("status", "updated"), height=5, selectmode="browse")
        for column, text, width in (("#0", "Release", 430), ("status", "Status", 300), ("updated", "Updated", 110)):
            self.job_list.heading(column, text=text, anchor="w")
            self.job_list.column(column, width=t.px(width), stretch=column == "#0")
        self.job_list.tag_configure("attention", foreground=C["error"])
        self.job_list.tag_configure("done", foreground=C["muted"])
        self.job_list.grid(row=0, column=0, sticky="nsew")
        self.scrolled(box, self.job_list)
        self.job_list.bind("<<TreeviewSelect>>", self.select_job)
        self.job_title = ttk.Label(frame, text="", style="Strong.TLabel", wraplength=t.px(920), justify="left")
        self.job_title.grid(row=2, column=0, sticky="w", pady=(t.px(16), 0))
        steps = ttk.Frame(frame)
        steps.grid(row=3, column=0, sticky="ew", pady=(t.px(12), t.px(14)))
        self.step_labels, self.step_lines = [], []
        for i, (name, _states) in enumerate(STEPS_PUBLISH_FIRST):
            if i:
                line = t.rule(steps, height=t.px(2))
                line.grid(row=0, column=2 * i - 1, sticky="ew", padx=t.px(12))
                steps.columnconfigure(2 * i - 1, weight=1)
                self.step_lines.append(line)
            label = ttk.Label(steps, text=name, image=t.steps["todo"], compound="left", style="Step.TLabel")
            label.grid(row=0, column=2 * i)
            self.step_labels.append(label)
        self.reason_panel, self.job_reason = self.panel(frame)
        self.reason_panel.grid(row=4, column=0, sticky="ew")
        self.section(frame, 5, "Activity", span=1, top=14)
        self.log = tk.Text(frame, height=4, state="disabled", wrap="word")
        t.text(self.log)
        self.log.grid(row=6, column=0, sticky="nsew")
        self.log_text = None
        self.actions = ttk.Frame(frame)
        self.actions.grid(row=7, column=0, sticky="ew", pady=(t.px(14), 0))
        return frame

    def select_job(self, _event):
        selected = self.job_list.selection()
        if selected and selected[0] != self.job_id:
            self.job_id = selected[0]
            self.status_key = self.actions_key = None
            self.refresh_job()

    def job_step(self, _job):
        self.working_on = None
        self.refresh_jobs()

    def job_failed(self, error):
        self.working_on = None
        self.refresh_jobs()
        self.fail(error)

    def refresh_jobs(self):
        """The job list, newest first, then the selected job."""
        jobs = self.app.store.latest()
        ids = [j["id"] for j in jobs]
        for iid in set(self.job_list.get_children()) - set(ids):
            self.job_list.delete(iid)
        for position, job in enumerate(jobs):
            row = {"text": job["data"].get("subject") or job["title"],
                   "values": (job_status(job), time.strftime("%d %b %H:%M", time.localtime(job["updated_at"]))),
                   "tags": ("attention",) if needs_attention(job) else ("done",) if job_steps(job)[1] is None else ()}
            if self.job_list.exists(job["id"]):
                self.job_list.item(job["id"], **row)
                if self.job_list.index(job["id"]) != position:
                    self.job_list.move(job["id"], "", position)
            else:
                self.job_list.insert("", position, iid=job["id"], **row)
        if self.job_id not in ids:
            self.job_id = ids[0] if ids else None
            self.status_key = self.actions_key = None
        if self.job_id and self.job_list.selection() != (self.job_id,):
            self.job_list.selection_set(self.job_id)
            self.job_list.see(self.job_id)
        queued = sum(1 for j in self.app.store.latest(1000) if j["state"] in QUEUED)
        if queued and not self.queue_running:
            self.start_button.configure(text=f"Start queue ({queued})")
            self.start_button.state(["disabled"] if self.worker.busy else ["!disabled"])
            self.start_button.pack(side="right")
        else:
            self.start_button.pack_forget()
        self.refresh_job()

    def refresh_job(self):
        if not self.job_id:
            self.job_title.configure(text="No job yet")
            self.job_reason.configure(text="Start a new release to follow its progress here.")
            return
        job = self.app.store.get(self.job_id)
        state = job["state"]
        self.job_title.configure(text=job["data"].get("subject") or job["title"])
        names, current = job_steps(job)
        attention = needs_attention(job)
        for i, (label, name) in enumerate(zip(self.step_labels, names)):
            if current is None or i < current:
                icon, style = "done", "StepDone.TLabel"
            elif i == current:
                icon, style = ("attention" if attention else "now"), "StepNow.TLabel"
            else:
                icon, style = "todo", "Step.TLabel"
            label.configure(text=name, image=self.theme.steps[icon], style=style)
        for i, line in enumerate(self.step_lines, 1):
            line.configure(background=C["good" if current is None or i <= current else "rule"])
        busy = self.worker.busy and self.job_id in (self.working_on, self.app.active_job)
        working = busy and BUSY_TEXT.get(state)
        headline = working or state_text(job)
        detail = job.get("reason")
        if uploader.index_pending(job):
            if uploader.index_overdue(job):
                text = f"{headline}. {uploader.INDEX_ALERT}"
            elif not job["next_check_at"]:
                text = (f"{headline}, but no index has listed it and the checks have stopped. Search NZBKing for it and use "
                        "Verify NZB, or upload the book again as a reply to the thread.")
            else:
                text = f"{headline}. Waiting for an index to list it; next check {time.strftime('%H:%M', time.localtime(job['next_check_at']))}."
        elif detail and not working and detail not in ROUTINE_REASONS and state not in DONE_STATES:
            # Kept verbatim: it can quote the search identifier, whose case matters.
            text = f"{headline} — {detail}" + ("" if detail.endswith((".", "!", "?")) else ".")
        else:
            text = headline + "."
        if job["data"].get("parked") and state in DONE_STATES:
            text += " Open the forum post and move the thread to a release board when it's ready."
        if state == "waiting_index" and job.get("next_check_at"):
            text += f" Next check {time.strftime('%H:%M', time.localtime(job['next_check_at']))}."
        self.job_reason.configure(text=text)
        self.reason_panel.bar.configure(background=C["error" if attention else "good" if state in DONE_STATES else "signal"])
        uploading = self.app.current and state == "uploading"
        lines = list(self.app.current.lines) if uploading else job["data"].get("log", [])
        log_text = "\n".join(lines[-40:])
        if log_text != self.log_text:
            self.log_text = log_text
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.insert("end", log_text)
            self.log.see("end")
            self.log.configure(state="disabled")
        # Rebuild the buttons only when they change, so hover and keyboard focus survive the 1 s refresh.
        actions_key = (self.job_id, state, self.worker.busy, bool(uploading), bool(job["data"].get("receipt")), "rejected" in job["data"],
                       uploader.index_pending(job))
        if actions_key != self.actions_key:
            self.actions_key = actions_key
            self.render_actions(job)
        # Rewrite the status line only when the job moves on, so a reported error stays readable.
        if (self.job_id, state, busy, attention) != self.status_key:
            self.status_key = (self.job_id, state, busy, attention)
            kind = "busy" if busy else "error" if attention else "ok" if state in DONE_STATES else "info"
            self.say(headline + ("…" if busy else ""), kind)

    def render_actions(self, job):
        for child in self.actions.winfo_children():
            child.destroy()
        state, busy = job["state"], self.worker.busy
        gap = self.theme.px(8)

        def add(text, command, side="left", primary=False, worker=True):
            button = ttk.Button(self.actions, text=text, command=command, style="Primary.TButton" if primary else "TButton")
            button.pack(side=side, padx=(0, gap) if side == "left" else (gap, 0))
            if busy and worker:  # actions that need the worker wait until it is free
                button.state(["disabled"])

        if state == "uploading" and self.app.current:
            add("Stop upload", self.stop_upload, worker=False)
        if state in QUEUED:
            add("Remove from queue", self.remove_job)
        if state in ("waiting_index", "paused", "upload_uncertain") or uploader.index_pending(job):
            add("Check again", lambda: self.run_job(lambda j: self.app.resume(j, recheck=True)))
            add("Open on NZBKing", lambda: self.open_index(self.app.nzbking_url), worker=False)
            add("Open on Binsearch", lambda: self.open_index(self.app.binsearch_url), worker=False)
            add("Verify NZB…", self.verify_nzb)
        if state == "upload_uncertain":
            add("Upload again…", self.upload_again)
        if state in ("ready", "publishing"):
            add("Publish now", lambda: self.run_job(self.app.resume), primary=True)
        if state == "error" and "rejected" in job["data"]:
            add("Change board…", self.change_board, primary=True)
        if receipt := job["data"].get("receipt"):
            add("Open forum post", lambda: webbrowser.open(receipt["url"]), side="right", primary=True, worker=False)
        # The index buttons fill the row at the minimum width; New release is also a tab.
        if state == "error" or state in DONE_STATES and not uploader.index_pending(job):
            add("New release", lambda: self.show("New release"), side="right", worker=False)

    def open_index(self, search_url):
        if not self.job_id:
            return
        try:
            webbrowser.open(search_url(self.job_id))
        except uploader.UploaderError as exc:
            self.fail(exc)

    def run_job(self, fn, job_id: str | None = None):
        """Run fn on a job. A dialog passes the job it was opened for, since the selection can change behind it."""
        job_id = job_id or self.job_id
        self.say("Working…", "busy")
        self.working_on = job_id
        self.worker.run(fn, job_id, done=self.job_step, failed=self.job_failed)
        self.refresh_jobs()

    def start_queue(self):
        self.queue_running = True
        self.say("Working through the queue…", "busy")
        self.worker.run(self.app.run_queue, True, done=self.queue_done, failed=self.queue_failed)

    def queue_done(self, problems):
        self.queue_running = False
        self.status_key = None
        if self.current == "Jobs":
            self.refresh_jobs()
        if problems:
            self.say(problems[0] + (f" ({len(problems) - 1} more in the job list.)" if len(problems) > 1 else ""), "error")

    def queue_failed(self, error):
        self.queue_running = False
        self.hold_until = time.time() + 60
        self.status_key = None
        self.fail(error)

    def remove_job(self):
        job_id = self.job_id
        if messagebox.askyesno("Remove from queue", "Remove this book from the queue?\n\nNothing has been uploaded for it yet."):
            self.run_job(self.app.discard, job_id)

    def stop_upload(self):
        if messagebox.askyesno("Stop upload", "Stop the local upload?\n\nArticles the server already accepted stay posted and cannot be withdrawn from here."):
            self.app.cancel()

    def verify_nzb(self):
        job_id = self.job_id
        path = filedialog.askopenfilename(title="Choose an NZB", filetypes=[("NZB", "*.nzb")])
        if not path:
            return
        from_index = messagebox.askyesno("Where did this NZB come from?",
                                         "Did you download this NZB from a search on an independent index, such as NZBKing or Binsearch?\n\n"
                                         "Answer No for an NZB from your own upload. It can confirm the files exist, but not that readers can find them.")
        self.run_job(lambda j: self.app.check_nzb(j, Path(path), from_index), job_id)

    def upload_again(self):
        job_id = self.job_id
        if messagebox.askyesno("Upload again", "Post a second copy under a new release identifier?\n\nOnly do this after checking that the first upload is not on the index."):
            self.run_job(self.app.retry_upload, job_id)

    def change_board(self):
        job_id = self.job_id

        def load():
            forum = self.app.forum()
            return forum.ok(forum.request("GET", "/capabilities"), "Loading boards").get("boards", [])

        self.say("Loading boards…", "busy")
        self.worker.run(load, done=lambda boards: self.choose_board(boards, job_id), failed=self.fail)

    def choose_board(self, boards, job_id):
        if not boards:
            self.say("This forum account has no boards open to publishing. Ask a moderator or admin for publishing access.", "error")
            return
        self.say("Choose a board for this release.")
        t = self.theme
        choices = board_choices(boards)
        top = tk.Toplevel(self.root, background=C["paper"], padx=t.px(22), pady=t.px(18))
        top.title("Change board")
        top.transient(self.root)
        top.bind("<Escape>", lambda _e: top.destroy())
        var = tk.StringVar()
        ttk.Label(top, text="Change board", style="Strong.TLabel").pack(anchor="w")
        job = self.app.store.get(job_id)
        ttk.Label(top, text=job["data"].get("subject") or job["title"], wraplength=t.px(420), justify="left").pack(anchor="w", pady=(t.px(4), 0))
        ttk.Label(top, text="The forum refused this board. Publish the same upload on:", style="Muted.TLabel").pack(anchor="w", pady=(t.px(4), t.px(10)))
        box = ttk.Combobox(top, textvariable=var, values=list(choices), state="readonly", width=40)
        box.pack(fill="x")
        box.focus_set()

        def publish():
            slug = choices[var.get()]  # read on the Tk thread; the worker must not touch Tk variables
            top.destroy()
            self.run_job(lambda j: self.app.retarget(j, slug, None), job_id)

        buttons = ttk.Frame(top)
        buttons.pack(fill="x", pady=(t.px(16), 0))
        button = ttk.Button(buttons, text="Publish there", style="Primary.TButton", command=publish, state="disabled")
        button.pack(side="right")
        ttk.Button(buttons, text="Cancel", command=top.destroy).pack(side="right", padx=(0, t.px(8)))
        box.bind("<<ComboboxSelected>>", lambda _e: button.state(["!disabled"]))
        top.wait_visibility()
        top.grab_set()  # the main window waits, so the job list stays on this job

    def tick(self):
        """Refresh the jobs, and run index checks and retries that have come due while the app is open."""
        if self.current == "Jobs":
            self.refresh_jobs()
        if not self.worker.busy:
            if self.preview_wanted and self.current == "Review":
                self.update_preview(quiet=True)
            elif time.time() >= self.hold_until and self.app.due_jobs():
                self.worker.run(self.app.run_queue, done=self.queue_done, failed=self.queue_failed)
        self.root.after(1000, self.tick)


def sharp_on_windows() -> None:
    """Tell Windows the app scales itself; it would otherwise stretch the window and blur it at 125% and up."""
    if os.name == "nt":
        import ctypes
        with contextlib.suppress(AttributeError, OSError):
            ctypes.windll.shcore.SetProcessDpiAwareness(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="abook release uploader")
    parser.add_argument("--prototype", action="store_true", help="simulated job states for review")
    args = parser.parse_args()
    sharp_on_windows()
    root = tk.Tk()
    if args.prototype:
        import prototype
        backend = prototype.SimulatedUploader()
    else:
        backend = uploader.Uploader(uploader.Store(uploader.data_dir()), uploader.Vault())
    App(root, backend)
    if args.prototype:
        prototype.add_menu(root, backend)
    root.mainloop()


if __name__ == "__main__":
    main()
