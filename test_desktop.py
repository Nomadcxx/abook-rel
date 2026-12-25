"""The desktop window, driven against the simulated backend."""

import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

import desktop
import prototype
import uploader

SLEEP = time.sleep


class DesktopTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"no display: {exc}")
        self.ask = self.patch("desktop.messagebox.askyesno", return_value=True)
        self.patch("desktop.webbrowser.open")
        self.patch("prototype.time.sleep")  # the simulated network answers at once
        self.back = prototype.SimulatedUploader()
        self.addCleanup(self.close)
        self.app = desktop.App(self.root, self.back)
        self.no_duplicates = True
        review = self.back.review
        self.patch_object(self.back, "review", lambda *a: {**review(*a), **({"duplicates": []} if self.no_duplicates else {})})
        find = self.back.find_duplicates
        self.patch_object(self.back, "find_duplicates", lambda *a: [] if self.no_duplicates else find(*a))
        self.pump()

    def patch(self, target, **options):
        patcher = mock.patch(target, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def patch_object(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def close(self):
        self.idle()
        self.back.store.close()
        self.root.destroy()

    def pump(self, seconds=0.2):
        end = time.time() + seconds
        while time.time() < end:
            self.root.update()
            SLEEP(0.005)

    def idle(self):
        end = time.time() + 15
        while time.time() < end:
            self.pump(0.12)
            if not self.app.worker.busy:
                self.pump(0.12)
                if not self.app.worker.busy:
                    return
        self.fail("the worker never became idle")

    def wait_for_preview(self, text):
        """The preview can wait for the app's next one-second refresh."""
        end = time.time() + 5
        while text not in self.app.subject.cget("text").lower() and time.time() < end:
            self.pump(0.1)
        self.assertIn(text, self.app.subject.cget("text").lower())

    def jobs(self):
        return self.back.store.latest(1000)

    def enter(self, title, *files):
        self.app.show("New release")
        self.app.title_var.set(title)
        self.app.files.delete(*self.app.files.get_children())
        for name in files or (f"/books/{title}.m4b",):
            self.app.add_file(name)

    def review(self, title, *files):
        self.enter(title, *files)
        self.app.read_files()
        self.idle()
        self.assertEqual(self.app.current, "Review")

    def folder(self, *titles):
        with mock.patch("desktop.filedialog.askdirectory", return_value="/folder"), \
                mock.patch("desktop.media.book_folders", return_value=[(t, [Path(f"/folder/{t}/1.m4b")]) for t in titles]):
            self.app.add_folder()
        self.idle()

    def press(self, widget, key="<Return>"):
        widget.focus_force()
        self.pump(0.1)
        widget.event_generate(key)
        self.idle()

    def on_screen(self, widget):
        """How many pixels of the widget's height show inside the window body."""
        top = max(widget.winfo_rooty(), self.app.body.winfo_rooty())
        bottom = min(widget.winfo_rooty() + widget.winfo_height(), self.app.body.winfo_rooty() + self.app.body.winfo_height())
        return bottom - top if widget.winfo_ismapped() else 0

    def refuse(self, title):
        self.back.options["reject"] = True
        self.review(title)
        self.app.confirm()
        self.idle()
        self.assertEqual(self.back.store.get(self.app.job_id)["state"], "error")
        return self.app.job_id

    # layout

    def test_review_shows_every_edition_and_whole_buttons_with_a_duplicate(self):
        self.no_duplicates = False
        for size in ("940x640", "1080x880"):
            self.root.geometry(size)
            self.app.render_duplicates([])
            self.app.show("Review")  # laid out first without the notice, which then has to make the page longer
            self.pump()
            self.review("Meridian")
            with self.subTest(size=size):
                self.assertLessEqual(self.root.winfo_height(), int(size.split("x")[1]))  # a small screen can cap it lower
                for row in self.app.editions.get_children():
                    _x, y, _w, height = self.app.editions.bbox(row) or (0, 9999, 0, 0)
                    self.assertLessEqual(y + height, self.app.editions.winfo_height(), "an edition row is hidden")
                for button in (self.app.confirm_button, self.app.queue_button):
                    self.assertEqual(self.on_screen(button), button.winfo_reqheight())

    def test_setup_and_jobs_keep_their_buttons_in_a_small_window(self):
        self.refuse("Refused")
        self.root.geometry("940x640")
        self.pump()
        for button in self.app.actions.winfo_children():
            self.assertEqual(self.on_screen(button), button.winfo_reqheight())
        self.app.show("Setup")
        self.pump()
        buttons = [w for w in self.descendants(self.app.screens["Setup"]) if w.winfo_class() == "TButton"]
        self.assertEqual([self.on_screen(b) for b in buttons], [b.winfo_reqheight() for b in buttons])

    def descendants(self, widget):
        for child in widget.winfo_children():
            yield child
            yield from self.descendants(child)

    def test_tabbing_to_a_field_scrolls_it_into_view(self):
        self.root.geometry("940x640")
        self.review("Meridian")
        for box in (self.app.review_board_box, self.app.field_entries["title"]):
            box.focus_force()
            self.pump()
            self.assertEqual(self.on_screen(box), box.winfo_height())
            self.assertLessEqual(box.winfo_rooty() + box.winfo_height(), self.app.confirm_button.winfo_rooty())

    def test_the_wheel_never_changes_a_dropdown(self):
        self.review("Meridian")
        box = self.app.review_board_box
        before = box.get()
        for event, options in (("<Button-5>", {}), ("<MouseWheel>", {"delta": -120})):
            box.event_generate(event, x=5, y=5, **options)
        self.pump()
        self.assertEqual(box.get(), before)

    def test_the_window_fits_the_screen(self):
        self.assertLessEqual(self.root.winfo_height(), self.root.winfo_screenheight())
        self.assertLessEqual(self.root.minsize()[1], self.root.winfo_screenheight())

    # keyboard

    def test_enter_presses_the_focused_button_only(self):
        self.folder("One", "Two")
        self.press(self.app.skip_button)
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.app.field_vars["title"].get(), "Two")
        self.press(self.app.queue_button)
        self.assertEqual([j["state"] for j in self.jobs()], ["draft"])

    def test_enter_in_a_review_field_uploads_nothing(self):
        self.review("Typed")
        self.press(self.app.field_entries["publisher"])
        self.assertEqual(self.jobs(), [])

    def test_enter_in_the_title_still_continues(self):
        self.enter("Typed")
        self.press(self.app.title_entry)
        self.assertEqual(self.app.current, "Review")

    # the right job

    def test_change_board_publishes_the_job_it_was_opened_for(self):
        first, second = self.refuse("First"), self.refuse("Second")
        self.app.job_list.selection_set(first)
        self.pump()
        self.app.change_board()
        self.app.job_list.selection_set(second)  # while the boards load
        self.idle()
        dialog = next(w for w in self.root.winfo_children() if w.winfo_class() == "Toplevel")
        self.assertEqual(self.root.grab_current(), dialog)
        self.assertTrue(any("First" in str(w.cget("text")) for w in dialog.winfo_children() if w.winfo_class() == "TLabel"))
        box = next(w for w in self.descendants(dialog) if w.winfo_class() == "TCombobox")
        box.set(box.cget("values")[1])
        box.event_generate("<<ComboboxSelected>>")
        self.pump()
        next(w for w in self.descendants(dialog) if w.winfo_class() == "TButton" and w.cget("text") == "Publish there").invoke()
        self.idle()
        self.assertEqual(self.back.store.get(first)["state"], "published")
        self.assertEqual(self.back.store.get(second)["state"], "error")

    # edits and preview

    def test_choosing_an_edition_keeps_what_was_typed(self):
        self.review("Meridian")
        self.app.field_vars["narrator"].set("My narrator")
        self.app.field_vars["publisher"].set("My publisher")
        self.app.description.insert("1.0", "My words")
        self.app.editions.selection_set("0")
        self.idle()
        self.assertEqual(self.app.field_vars["narrator"].get(), "My narrator")
        self.assertEqual(self.app.field_vars["publisher"].get(), "My publisher")
        self.assertEqual(self.app.description.get("1.0", "end").strip(), "My words")
        self.assertEqual(self.app.field_vars["year"].get(), "2024")  # untouched fields still follow the edition
        self.app.editions.selection_set("1")
        self.idle()
        self.assertEqual(self.app.field_vars["year"].get(), "2019")
        self.assertEqual(self.app.field_vars["publisher"].get(), "My publisher")
        self.review("Another")  # a new book starts clean
        self.assertEqual(self.app.field_vars["narrator"].get(), "Sam Reader")
        self.assertEqual(self.app.field_vars["publisher"].get(), "")

    def test_the_preview_follows_edits_without_taking_the_focus(self):
        self.review("Meridian")
        self.wait_for_preview("meridian")
        title = self.app.field_entries["title"]
        title.focus_force()
        self.app.field_vars["title"].set("Changed")
        self.pump(0.1)
        self.assertNotIn("Meridian", self.app.subject.cget("text"))
        self.wait_for_preview("changed")
        self.app.field_vars["author"].set("")
        self.wait_for_preview("author")
        self.assertEqual(self.root.focus_get(), title)

    # closing

    def test_closing_during_an_upload_asks_first(self):
        self.review("Meridian")
        self.app.confirm(start=False)
        self.idle()
        job = self.jobs()[0]
        with mock.patch.object(self.root, "destroy") as destroy, mock.patch.object(self.back.store, "close"):
            self.app.on_close()
            self.ask.assert_not_called()
            self.assertEqual(destroy.call_count, 1)
            self.back.store.save(job, "uploading", "posting")
            self.back.active_job = job["id"]
            self.ask.return_value = False
            self.app.on_close()
            self.ask.assert_called_once()
            self.assertEqual(destroy.call_count, 1)
            self.ask.return_value = True
            self.app.on_close()
            self.assertEqual(destroy.call_count, 2)
        self.back.active_job = None
        self.back.store.save(job, "upload_uncertain", "stopped")

    # folders and leftovers

    def test_a_separate_book_does_not_disturb_the_folder(self):
        self.folder("One", "Two", "Three")
        self.assertIn("Book 1 of 3", self.app.summary.cget("text"))
        self.review("Unrelated")
        self.assertNotIn(" of 3", self.app.summary.cget("text"))
        self.app.confirm(start=False)
        self.idle()
        self.assertIn("Book 1 of 3", self.app.summary.cget("text"))
        self.assertEqual(self.app.field_vars["title"].get(), "One")
        for _ in range(3):
            self.app.confirm(start=False)
            self.idle()
        self.assertEqual(sorted(j["title"] for j in self.jobs()), ["One", "Three", "Two", "Unrelated"])

    def test_retitling_a_folder_book_keeps_its_place(self):
        self.folder("One", "Two")
        self.review("Better title", str(Path("/folder/One/1.m4b")))
        self.assertIn("Book 1 of 2", self.app.summary.cget("text"))

    def test_a_second_folder_joins_the_first(self):
        self.folder("One", "Two")
        self.folder("Three")
        titles = []
        for _ in range(3):
            titles.append(self.app.field_vars["title"].get())
            self.app.confirm(start=False)
            self.idle()
        self.assertEqual(titles, ["One", "Two", "Three"])

    def test_a_book_after_a_finished_folder_is_not_part_of_it(self):
        self.folder("One")
        self.app.confirm()
        self.idle()
        self.review("Later")
        self.assertNotIn(" of 1", self.app.summary.cget("text"))
        self.assertFalse(self.app.skip_button.winfo_ismapped())

    def test_new_release_is_empty_after_a_book_is_queued(self):
        self.review("Meridian")
        self.app.confirm(start=False)
        self.idle()
        self.assertEqual(self.app.title_var.get(), "")
        self.assertEqual(self.app.files.get_children(), ())

    def test_new_release_clears_when_the_files_came_through_a_link(self):
        real = Path("/real/Meridian.m4b")
        review = self.back.review
        self.patch_object(self.back, "review", lambda *a: {**review(*a), "files": [str(real)]})  # the app reads the real path
        self.patch_object(Path, "resolve", lambda path, *a: real if path == Path("/link/Meridian.m4b") else path)
        self.review("Meridian", str(Path("/link/Meridian.m4b")))
        self.app.confirm(start=False)
        self.idle()
        self.assertEqual(self.app.files.get_children(), ())

    def test_a_long_parking_board_shows_that_it_is_not_public(self):
        self.root.geometry("940x640")
        self.review("Meridian")
        label = next(iter(desktop.board_choices([{"name": "[hidden] Book Post Parking", "slug": "hidden-book-post-parking-57", "parking": True}])))
        self.app.review_board_var.set(label)
        self.pump()
        text = desktop.theme.tkfont.nametofont("TkDefaultFont").measure(label)
        self.assertGreaterEqual(self.app.review_board_box.winfo_width(), text + self.app.theme.px(48))

    def test_a_book_entered_while_the_last_one_is_saved_is_kept(self):
        self.review("Meridian")
        self.app.confirm(start=False)
        self.enter("Next")
        self.idle()
        self.assertEqual(self.app.title_var.get(), "Next")
        self.assertEqual(len(self.app.files.get_children()), 1)

    def test_skip_while_a_book_loads_loses_nothing(self):
        self.folder("One", "Two", "Three")
        self.app.skip_button.invoke()
        self.app.skip_button.invoke()
        self.idle()
        self.assertEqual(self.app.field_vars["title"].get(), "Two")


if __name__ == "__main__":
    unittest.main()
