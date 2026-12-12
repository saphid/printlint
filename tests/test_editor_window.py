"""Opt-in Tk integration check. Run on an isolated display with PRINTLINT_TEST_EDITOR=1."""

import os
import sys
import threading
import time
from dataclasses import replace

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("PRINTLINT_TEST_EDITOR") != "1", reason="requires a private graphical display")


def wait(root, condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        root.update()
        root.after(10)


def test_cancel_while_the_native_folder_picker_takes_focus(monkeypatch):
    import tkinter as tk
    from tkinter import filedialog

    from printlint.editor.dialogs import Prompt

    root = tk.Tk()
    try:
        root.update()
        prompt = Prompt(root, "Save project", "Choose a folder.")
        name = prompt.entry("Name", "Field kit")
        location = prompt.entry("Save in", "Original", browse=True)
        saves = []
        prompt.present("Save", lambda: saves.append(name.get()))
        browse = prompt.controls[2]

        def cancel_picker(**kwargs):
            prompt.close()  # Escape can reach the parent before the nested picker takes focus.
            prompt.controls[-1].invoke()
            return ""

        monkeypatch.setattr(filedialog, "askdirectory", cancel_picker)
        browse.invoke()
        assert prompt.window.winfo_exists() and not saves
        assert name.get() == "Field kit" and location.get() == "Original"

        def unavailable(**kwargs):
            raise tk.TclError("Cannot show picker")

        monkeypatch.setattr(filedialog, "askdirectory", unavailable)
        browse.invoke()
        assert "Type the folder path" in prompt.feedback.cget("text")
        assert location.get() == "Original" and not location.instate(["disabled"])
        monkeypatch.setattr(filedialog, "askdirectory", lambda **kwargs: "New")
        browse.invoke()
        assert location.get() == "New"
        prompt.close()
        assert not prompt.window.winfo_exists()
    finally:
        root.destroy()


def test_cancel_description_and_retire_out_of_order_results(monkeypatch):
    import tkinter as tk

    # Python can include Tk even when Pillow's optional Tk extension is absent.
    monkeypatch.setitem(sys.modules, "PIL._imagingtk", None)
    from printlint.editor import model
    from printlint.editor.app import Editor

    root = tk.Tk()
    release = threading.Event()
    started = threading.Event()
    build = model.build
    original = build(model.parse(("80", "50", "25", "2", "8", "0.3"), "generic"))
    revised = build(replace(original.box, inside_mm=(90, 50, 25)))

    def delayed(box):
        if box.inside_mm[0] == 81:
            started.set()
            assert release.wait(20)
            return original
        return revised if box.inside_mm[0] == 90 else original

    monkeypatch.setattr(model, "build", delayed)
    editor = Editor(root)
    try:
        wait(root, lambda: editor.preview is original)
        assert editor.drawing.photo and editor.drawing.photo.width() > 0
        length = editor.entries[0]
        length.select_range(0, "end")
        length.event_generate("<Control-d>")
        wait(root, lambda: root.grab_current() and root.focus_get() and root.focus_get().winfo_toplevel() == root.grab_current())
        root.focus_get().event_generate("<Escape>")
        wait(root, lambda: root.grab_current() is None)
        assert length.get() == "80" and not editor.dirty

        def edit(text):
            length.delete(0, "end")
            length.insert(0, text)
            assert editor.drawing.preview is None and not editor.overall.cget("text")
            assert editor.save_button.instate(["disabled"]) and editor.details.instate(["disabled"])

        edit("81")
        wait(root, started.is_set)
        edit("90")
        wait(root, lambda: editor.preview is revised)
        release.set()
        editor.workers.shutdown()
        root.after(100)
        root.update()
        assert editor.drawing.preview is revised and "98.6" in editor.overall.cget("text")
        assert not editor.save_button.instate(["disabled"])
        edit("")
        assert length.get() == "" and editor.preview is None
    finally:
        release.set()
        editor.workers.shutdown(cancel_futures=True)
        root.destroy()


def test_restore_original_size_then_move_source_during_review(tmp_path, monkeypatch):
    import tkinter as tk

    from printlint.editor import model
    from printlint.editor.app import Editor

    original = model.build(model.parse(("80", "50", "25", "2", "8", "0.3"), "mk4"))
    source = model.publish(original, tmp_path, "Original")
    monkeypatch.setattr(model, "build", lambda box: original)
    root = tk.Tk()
    editor = Editor(root)
    try:
        editor._load(source.box, source, original)
        editor.values[0].set("90")
        assert editor.dirty
        editor.values[0].set("80.00")
        wait(root, lambda: editor.preview is original)
        assert not editor.dirty and editor.save_button.instate(["disabled"])
        editor.review()
        assert root.grab_current()
        source.root.rename(tmp_path / "Moved")
        wait(root, lambda: editor.stale)
        assert not root.grab_current() and not editor.preview
        assert editor.revert.cget("text") == "Keep as new"
        assert editor.values[0].get() == "80.00"
    finally:
        editor.workers.shutdown(cancel_futures=True)
        root.destroy()
