"""Repair a real fitted box in the editor. Window tests require an isolated display."""

import os
import threading
import time

import pytest

from printlint.design import Box
from printlint.editor import model
from printlint.project import project

window = pytest.mark.skipif(os.environ.get("PRINTLINT_TEST_EDITOR") != "1", reason="requires a private graphical display")


@pytest.fixture
def editor():
    import tkinter as tk

    from printlint.editor.app import Editor

    root = tk.Tk()
    errors = []
    root.report_callback_exception = lambda _, error, tb: errors.append(error)
    app = Editor(root)
    try:
        yield app
    finally:
        app.workers.shutdown(cancel_futures=True)
        root.destroy()
    assert not errors


@pytest.fixture(scope="module")
def narrow(tmp_path_factory):
    root = tmp_path_factory.mktemp("editor") / "Narrow"
    project(str(root), request="box with lid inside 5x5x60 mm", printer="mk4")
    return model.reopen(root)


def wait(root, condition):
    end = time.monotonic() + 60
    while True:
        root.update()
        if condition():
            return
        assert time.monotonic() < end
        root.after(10)


@window
def test_select_fix_compare_undo_and_redo(editor, narrow):
    root = editor.root
    source, failed = narrow
    editor._load(source.box, source, failed)
    root.update()
    assert editor.save_button.instate(["disabled"])
    assert "P003" in editor.next_step.cget("text")
    editor.review()
    root.update()
    assert root.grab_current()
    root.focus_get().event_generate("<Control-e>")
    root.update()
    height = editor.entries[2]
    assert not root.grab_current() and root.focus_get() is height and height.selection_present()
    height.delete(0, "end")
    height.insert(0, "4")
    height.insert(1, "0")
    assert editor.preview is None and editor.details.instate(["disabled"])
    wait(root, lambda: editor.preview is not None)
    assert editor.preview.box == Box((5, 5, 40), "mk4")
    assert editor.preview.passed and not editor.save_button.instate(["disabled"])
    feedback = editor.next_step.cget("text")
    assert "6.9" in feedback and "4.7" in feedback
    assert editor.drawing.comparing
    # At a common scale, the shorter body occupies fewer rows of pixels.
    photo = editor.drawing.photo

    def teal_rows(x):
        pixels = (photo.get(x, y) for y in range(photo.height()))
        return sum(b > r + 35 and g > r + 35 for r, g, b in pixels)

    assert teal_rows(photo.width() // 4) > 1.25 * teal_rows(3 * photo.width() // 4) > 0
    height.event_generate("<Control-z>")
    root.update()
    assert height.get() == "60"
    wait(root, lambda: editor.preview is not None)
    assert not editor.preview.passed and not editor.dirty and editor.save_button.instate(["disabled"])
    height.event_generate("<Control-y>")
    root.update()
    assert height.get() == "40"
    wait(root, lambda: editor.preview is not None)
    assert editor.preview.passed and editor.dirty
    editor.save_button.invoke()
    root.update()
    name = root.focus_get()
    name.insert(0, "Shorter")
    name.event_generate("<Return>")
    wait(root, lambda: editor.source.root == source.root.parent / "Shorter")
    assert editor.source.box.inside_mm == (5, 5, 40) and not editor.history.can_undo
    editor.recover.invoke()
    root.update()
    folder = root.focus_get()
    assert folder.get() == str(source.root)
    folder.event_generate("<Return>")
    wait(root, lambda: editor.source.root == source.root)
    assert height.get() == "60" and not editor.preview.passed
    source.verify()


def test_fit_section_matches_the_checked_side_not_the_zero_seated_gap(tmp_path):
    import json

    from printlint.editor.inspection import evidence

    result = model.build(Box((80, 50, 25), "mk4"))
    report = json.loads(result.files["design/check.json"])
    seated = next(item for item in report["findings"] if item["rule"] == "clearance")
    assert seated["value"] == 0
    gap = report["metrics"]["lateral_gap_mm"]
    assert 0.29999 < gap < 0.30
    panel = result.scene.panels["Fit"]
    left, right = panel.gap
    assert (right - left) / panel.pixels_per_mm == pytest.approx(gap)
    assert panel.image.getpixel((round((left + right) / 2), panel.image.height - 5))[3] == 0
    assert evidence(result, "Lid").field == "Side gap"
    assert "Physical fit untested" in evidence(result, "Lid").text
    saved = model.publish(result, tmp_path, "Original")
    _, opened = model.reopen(saved.root)
    assert opened.scene.panels["Fit"].gap == panel.gap
    assert opened.scene.sizes["Lid"] == pytest.approx((88.6, 58.6, 10))


def test_history_groups_typing_and_rejects_an_abandoned_redo_branch():
    from printlint.editor.history import History, Inputs

    start = Inputs(model.fields(Box((80, 50, 25))), "mk4")
    history = History(start)
    for length in ("", "9", "90"):
        longer = Inputs((length, *start.values[1:]), start.printer)
        history.record(longer)
    printer = Inputs(longer.values, "a1mini")
    history.record(printer)
    description = Inputs(("10", "25", "40", *start.values[3:]), printer.printer)
    history.record(description)
    assert history.step(-1) == printer
    assert history.step(-1) == longer
    assert history.step(-1) == start
    assert history.step(-1) is None
    assert history.step(1) == longer
    history.record(start)
    assert not history.can_redo and history.step(1) is None


@window
def test_click_a_visible_solid_or_use_the_keyboard(editor, narrow):
    root = editor.root
    source, failed = narrow
    editor._load(source.box, source, failed)
    root.update()
    view = editor.drawing
    x = view.winfo_width() // 2
    # Locate the two real surfaces in the displayed image, ignoring its shadow.
    pixels = [view.photo.get(x, y) for y in range(view.winfo_height())]
    lid = [i for i, (r, g, b) in enumerate(pixels) if r > b + 50]
    body = [i for i, (r, g, b) in enumerate(pixels) if b > r + 35]
    assert lid and body

    def click(y):
        view.event_generate("<Button-1>", x=x, y=y)
        root.update()

    click(lid[len(lid) // 2])
    assert editor.selection.get() == "Lid" and editor.edit_button.cget("text") == "Edit side gap"
    click(2)
    assert editor.selection.get() == "Lid"
    click(body[len(body) // 2])
    assert editor.selection.get() == "Body" and editor.edit_button.cget("text") == "Edit height"
    root.focus_get().event_generate("<Control-l>")
    root.update()
    root.focus_get().event_generate("<Control-e>")
    root.update()
    assert view.mode.get() == "Fit" and root.focus_get() is editor.entries[5]
    root.focus_get().event_generate("<Control-b>")
    root.update()
    assert view.mode.get() == "Lifted" and "P003" in editor.next_step.cget("text")
    assert editor.save_button.instate(["disabled"])


@window
def test_unchecked_draft_and_retired_result_never_enable_save(editor, narrow, monkeypatch):
    root = editor.root
    source, failed = narrow
    fixed = model.build(Box((5, 5, 40), "mk4"))
    finish = threading.Event()
    started = threading.Event()

    def slow_build(box):
        assert box == fixed.box
        started.set()
        assert finish.wait(30)
        return fixed

    monkeypatch.setattr(model, "build", slow_build)
    try:
        editor._load(source.box, source, failed)
        editor.values[2].set("40")
        wait(root, lambda: editor.drawing.sketch is not None and started.is_set())
        assert editor.drawing.photo and not editor.drawing.targets and not editor.preview
        assert all(button.instate(["disabled"]) for button in (editor.save_button, editor.details, editor.compare_button, editor.edit_button))
        assert not editor.overall.cget("text")
        editor.save()
        editor.review()
        assert root.grab_current() is None
        job = editor.building
        editor.values[2].set("40.")
        assert not editor.drawing.photo and not editor.drawing.sketch
        finish.set()
        wait(root, job.done)
        root.after(100)
        root.update()
        assert editor.preview is None and editor.save_button.instate(["disabled"])
        editor.undo()
        root.update()
        assert editor.preview is failed and editor.entries[2].get() == "60"
        editor.redo()
        root.update()
        assert editor.preview is None and editor.entries[2].get() == "40."
        assert editor.save_button.instate(["disabled"])
    finally:
        finish.set()


def test_stability_warning_does_not_round_the_ratio_to_its_limit():
    from printlint.editor.inspection import evidence

    near = model.build(Box((5, 5, 52.01), "mk4"))
    check = next(c for c in near.summary["checks"] if not c["ok"] and c["rule"] == "P003")
    assert check["value"] == check["limit"] == 6  # One-decimal report, strict check uses the full precision.
    message = evidence(near, "Body").text
    assert "6.001" in message and "limit 6×" in message


@window
def test_description_is_one_edit_even_if_the_same_field_is_still_pending(editor):
    root = editor.root
    root.update()
    editor.values[0].set("90")
    editor.describe()
    root.update()
    request = root.focus_get()
    request.insert(0, "box with lid inside 95x50x25 mm")
    request.event_generate("<Return>")
    assert editor.entries[0].get() == "95"
    editor.undo()
    assert editor.entries[0].get() == "90"
    editor.undo()
    assert editor.entries[0].get() == "80"


@window
def test_late_sketch_cannot_replace_a_checked_model(editor, narrow, monkeypatch):
    root = editor.root
    source, failed = narrow
    started, finish, returned = threading.Event(), threading.Event(), threading.Event()

    def delayed_sketch(box, mode):
        started.set()
        assert finish.wait(30)
        returned.set()
        return failed.views[mode]

    monkeypatch.setattr(model, "sketch", delayed_sketch)
    monkeypatch.setattr(model, "build", lambda box: failed)
    try:
        editor._load(source.box, source)
        wait(root, lambda: started.is_set() and editor.preview is failed)
        finish.set()
        wait(root, returned.is_set)
        root.after(100)
        root.update()
        assert editor.drawing.preview is failed and editor.drawing.sketch is None
        assert editor.drawing.targets and not editor.details.instate(["disabled"])
    finally:
        finish.set()
