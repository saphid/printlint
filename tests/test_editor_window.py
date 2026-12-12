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


def test_inside_dimensions_stay_complete_when_space_or_font_changes():
    import tkinter as tk
    from tkinter import font, ttk

    from printlint.editor import model
    from printlint.editor.widgets import Drawing

    preview = model.build(model.parse(("80", "157.75", "25", "2", "8", ".3"), "generic"))
    root = tk.Tk()
    try:
        view = ttk.Frame(root)
        view.pack(expand=True, fill="both")
        drawing = Drawing(view)
        drawing.pack(expand=True, fill="both")
        drawing.mode.set("Inside")
        heading = font.nametofont("TkHeadingFont")
        heading.configure(size=-22)
        labels = ("Length  80 mm", "Width  157.75 mm")
        root.geometry("529x164")
        root.update()
        drawing.show(preview)

        def check(size, compact):
            root.geometry(size)
            root.update()
            caption = drawing.caption
            assert caption.winfo_ismapped() and caption.winfo_height() >= caption.winfo_reqheight()
            assert caption.winfo_width() >= caption.winfo_reqwidth()
            items = [i for i in drawing.find_all() if drawing.type(i) == "text"]
            for item in items:
                x1, y1, x2, y2 = drawing.bbox(item)
                assert 0 < x1 < x2 < drawing.winfo_width()
                assert 0 < y1 < y2 < drawing.winfo_height()
            if compact:
                assert not items
                assert caption.cget("text").splitlines() == [*labels, "Height  25 mm"]
            else:
                assert tuple(drawing.itemcget(i, "text") for i in items) == labels
                assert drawing.bbox(items[0])[3] < drawing.bbox(items[1])[1]
            assert "25 mm" in caption.cget("text")
            assert drawing.photo

        check("529x164", True)  # Save adds a folder row on a small scaled display.
        heading.configure(size=-40)
        check("529x164", True)  # Large headings must leave room for the model.
        heading.configure(size=-22)
        check("190x470", True)  # Enough height for Width, too narrow for Length.
        check("640x480", False)
        heading.configure(size=-48)
        check("640x480", True)
        heading.configure(size=-16)
        check("640x480", False)
        root.geometry("529x164")
        drawing.show(None, "Checking")
        root.update()
        assert not drawing.caption.cget("text") and not drawing.photo
        drawing.show(preview)
        check("529x164", True)
        precise = ("99.12345678901234", "121.76543210987654", "26.123456789012344")
        drawing.show(model.build(model.parse((*precise, "2", "8", ".3"), "generic")))
        heading.configure(size=-40)
        root.geometry("529x240")
        root.update()
        assert drawing.photo and drawing.caption.winfo_height() >= drawing.caption.winfo_reqheight()
        assert drawing.caption.cget("text").splitlines() == [
            f"{name}  {value} mm" for name, value in zip(("Length", "Width", "Height"), precise, strict=True)
        ]
    finally:
        root.destroy()


def test_outside_dimensions_keep_digits_and_units_together_when_resizing():
    import tkinter as tk
    from tkinter import font, ttk

    from printlint.editor import model
    from printlint.editor.app import Editor

    root = tk.Tk()
    editor = Editor(root)
    try:
        # Match a scaled laptop heading independently of the test display's DPI.
        family = font.nametofont("TkDefaultFont").actual("family")
        ttk.Style(root).configure("Bold.TLabel", font=(family, -22, "bold"))
        unwrapped = ttk.Label(root, style="Bold.TLabel")
        editor.drawing.mode.set("Inside")
        for inside in (
            ("127.0625", "107.0625", "25"), ("157.75", "107.75", "25"),
            ("127.125", "107.875", "26.125"), ("127.123456789", "107.123456789", "25.123456789"),
        ):
            preview = model.build(model.parse((*inside, "2", "8", ".3"), "generic"))
            editor._load(preview.box, preview=preview)
            expected = model.dimensions(preview.summary["outside_mm"])
            for width in (840, 995, 1024, 1220, 995):
                root.geometry(f"{width}x590")
                root.update()
                size = editor.overall
                text = size.cget("text")
                assert text.replace("\n× ", " × ") == expected
                unwrapped.configure(text=expected)
                if unwrapped.winfo_reqwidth() <= size.master.winfo_width():
                    assert text == expected
                unwrapped.configure(text=text)
                assert size.winfo_width() >= unwrapped.winfo_reqwidth()
                assert size.winfo_height() >= unwrapped.winfo_reqheight()
                for label in (editor.verdict, editor.outside, size):
                    assert label.winfo_ismapped() and label.winfo_width() >= label.winfo_reqwidth()
                    assert label.winfo_height() >= label.winfo_reqheight()
                    assert label.winfo_y() + label.winfo_height() <= label.master.winfo_height()
                assert editor.drawing.photo and editor.caption.winfo_ismapped()
        editor.values[1].set("")
        root.update()
        assert not editor.outside.winfo_ismapped() and not editor.overall.winfo_ismapped()
    finally:
        editor.workers.shutdown(cancel_futures=True)
        root.destroy()
