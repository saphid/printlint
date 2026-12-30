"""The fitted-box workspace. Only the Tk thread can publish a result to the screen."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from pathlib import Path
from tkinter import font, messagebox, ttk

from PIL import Image

from ..design import Box, parse_request
from ..design.box import EXAMPLE
from ..profiles import resolve_profile
from ..project.inspection import SavedDesign
from . import model
from .dialogs import Prompt, details, follow
from .history import History, Inputs
from .inspection import evidence, failed_part
from .model import Preview, changes, dimensions, fields, number
from .preview import BODY, LID
from .widgets import GREEN, INK, PAPER, RUST, Drawing, Form, style

PRINTERS = {
    "generic": "Generic bed · size only",
    "mk4": "Original Prusa MK4 · non-IS",
    "p1s": "Bambu Lab P1S",
    "p2s": "Bambu Lab P2S",
    "x1c": "Bambu Lab X1 Carbon",
    "a1": "Bambu Lab A1",
    "a1mini": "Bambu Lab A1 mini",
    "ender3": "Creality Ender-3",
    "voron24_350": "Voron 2.4 · 350",
}


def _select(event: tk.Event) -> str:
    if isinstance(event.widget, ttk.Entry):
        event.widget.select_range(0, "end")
        event.widget.icursor("end")
    return "break"


def _shortcut(action: Callable[[], None]) -> Callable[[tk.Event], str]:
    def run(event: tk.Event) -> str:
        action()
        return "break"
    return run


def _note(parent: tk.Misc, text: str = "") -> ttk.Label:
    note = ttk.Label(parent, text=text, style="Note.TLabel", wraplength=300, justify="left")
    note.pack(anchor="w", fill="x", pady=(6, 0))
    note.bind("<Configure>", lambda event: note.configure(wraplength=max(1, event.width - 5)))
    return note


class Editor:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("Fitted box · printlint")
        root.geometry(f"{min(1220, root.winfo_screenwidth() - 40)}x{min(790, root.winfo_screenheight() - 70)}")
        root.configure(background=PAPER)
        style(root)
        self.workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="box")
        self.source: SavedDesign | None = None
        self.preview: Preview | None = None
        self.latest: Preview | None = None
        self.before: Preview | None = None
        self.original: Path | None = None
        self.report: tk.Toplevel | None = None
        self.building: Future[Preview] | None = None
        self.sketching: Future[Image.Image] | None = None
        self.timer: str | None = None
        self.stale = self.dirty = self.loading = False
        self.initial: Box | None = None
        self.entries: list[ttk.Entry] = []
        self.labels: list[ttk.Label] = []
        self.values = [tk.StringVar(root) for _ in model.FIELDS]
        self.printer = tk.StringVar(root)
        self._toolbar()
        form = self._form()
        views = self._results()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind_class("TEntry", "<Control-a>", _select)
        actions: dict[str, Callable[[], None]] = {
            "n": self.new, "o": self.open, "s": self.save, "d": self.describe, "r": self.review, "q": self.close,
            "z": self.undo, "y": self.redo, "Shift-Z": self.redo, "e": self.edit_part,
            "b": lambda: self.select(BODY), "l": lambda: self.select(LID), "k": self.compare,
        }
        for key, action in actions.items():
            # Intercept shortcuts before entry class bindings (Ctrl+D can delete a selection).
            for widget in (root, *self.entries, self.machine):
                widget.bind(f"<Control-{key}>", _shortcut(action))
                if root.tk.call("tk", "windowingsystem") == "aqua":
                    widget.bind(f"<Command-{key}>", _shortcut(action))
        for value in [*self.values, self.printer]:
            value.trace_add("write", self._edited)
        self.new()
        # Keep the toolbar and dimensions legible when desktop fonts are scaled up.
        root.update_idletasks()
        line = font.nametofont("TkDefaultFont").metrics("linespace")
        minimum = form.winfo_reqwidth() + views.winfo_reqwidth() + 3 * line
        root.minsize(min(root.winfo_screenwidth() - 20, max(840, minimum)),
                     min(root.winfo_screenheight() - 50, max(530, 20 * line)))
        self._watch()

    def _toolbar(self) -> None:
        bar = ttk.Frame(self.root, padding=(18, 12))
        bar.pack(fill="x")
        mark = tk.Canvas(bar, width=32, height=32, bg=PAPER, highlightthickness=0)
        mark.pack(side="left", padx=(0, 6))
        mark.create_polygon(1, 8, 16, 0, 31, 8, 16, 16, fill="#f7a323")
        mark.create_polygon(2, 11, 15, 18, 15, 32, 2, 25, fill="#178b80")
        mark.create_polygon(17, 18, 30, 11, 30, 25, 17, 32, fill=INK)
        if self.root.winfo_screenwidth() >= 80 * font.nametofont("TkDefaultFont").measure("0"):
            ttk.Label(bar, text="printlint", style="Brand.TLabel").pack(side="left")
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=12)
        self.title = ttk.Label(bar, width=1, style="Bold.TLabel")
        self.title.pack(side="left", fill="x", expand=True)
        self.undo_button = ttk.Button(bar, text="Undo", command=self.undo)
        self.undo_button.pack(side="left")
        self.redo_button = ttk.Button(bar, text="Redo", command=self.redo)
        self.redo_button.pack(side="left", padx=(4, 16))
        ttk.Button(bar, text="New", command=self.new).pack(side="left")
        ttk.Button(bar, text="Open", command=self.open).pack(side="left", padx=8)
        self.save_button = ttk.Button(bar, command=self.save, style="Primary.TButton")
        self.save_button.pack(side="left")
        self.divider = ttk.Separator(self.root)
        self.divider.pack(fill="x")
        self.location = ttk.Frame(self.root, padding=(18, 0, 18, 10))
        self.path = tk.StringVar(self.root)
        ttk.Label(self.location, text="Project folder", style="Note.TLabel").pack(side="left", padx=(0, 10))
        self.folder = ttk.Entry(self.location, textvariable=self.path, state="readonly", font="TkDefaultFont")
        self.folder.pack(side="left", fill="x", expand=True)
        self.folder.bind("<Map>", lambda event: self.folder.xview_moveto(1))
        self.recover = ttk.Button(self.location, text="Open original", command=lambda: self.open(self.original))
        self.revert = ttk.Button(self.location, command=self.reset)
        self.revert.pack(side="left", padx=(10, 0))

    def _form(self) -> Form:
        form = Form(self.root)
        form.pack(side="left", fill="y")
        panel = form.body
        top = ttk.Frame(panel)
        top.pack(fill="x")
        ttk.Label(top, text="Fitted box", style="Title.TLabel").pack(side="left")
        ttk.Button(top, text="Describe", command=self.describe).pack(side="right")
        for start, title in ((0, "Inside when closed"), (3, "Slip-on lid")):
            if start:
                ttk.Separator(panel).pack(fill="x", pady=(14, 0))
            row = ttk.Frame(panel)
            row.pack(fill="x", pady=(14, 8))
            ttk.Label(row, text=title, style="Heading.TLabel").pack(side="left")
            ttk.Label(row, text="mm", style="Note.TLabel").pack(side="right")
            row = ttk.Frame(panel)
            row.pack(fill="x")
            for col in range(3):
                row.columnconfigure(col, weight=1, uniform="mm")
                index = start + col
                field = ttk.Entry(row, width=4, textvariable=self.values[index], exportselection=False, font="TkDefaultFont")
                pad = (0 if col == 0 else 6, 0 if col == 2 else 6)
                label = ttk.Label(row, text=model.FIELDS[index])
                label.grid(row=0, column=col, sticky="w", padx=pad, pady=(0, 5))
                self.labels.append(label)
                field.grid(row=1, column=col, sticky="ew", padx=pad)
                field.bind("<FocusOut>", lambda _: self.history.finish_typing())
                self.entries.append(field)
            if start == 0:
                _note(panel, "Height runs from the floor to the rim.")
        _note(panel, "Wall also sets floor and roof thickness.")
        self.clearance = _note(panel)
        self.clearance.configure(foreground=GREEN)
        ttk.Separator(panel).pack(fill="x", pady=14)
        ttk.Label(panel, text="Printer limits", style="Heading.TLabel").pack(anchor="w", pady=(0, 10))
        self.machine = ttk.Combobox(panel, values=list(PRINTERS.values()), textvariable=self.printer, state="readonly",
                                    font="TkDefaultFont")
        self.machine.pack(fill="x")
        self.profile = _note(panel)
        ttk.Separator(self.root, orient="vertical").pack(side="left", fill="y")
        return form

    def _results(self) -> ttk.Frame:
        workspace = ttk.Frame(self.root, style="Stage.TFrame")
        workspace.pack(fill="both", expand=True)
        bar = ttk.Frame(workspace, style="Stage.TFrame", padding=(18, 16, 18, 0))
        bar.pack(fill="x")
        view = ttk.Frame(workspace, style="Stage.TFrame")
        view.pack(fill="both", expand=True)
        self.drawing = Drawing(view, self.select)
        self.views = []
        for label in ("Lifted", "Closed", "Inside", "Fit"):
            button = ttk.Radiobutton(bar, text=label, value=label, variable=self.drawing.mode, style="View.Toolbutton",
                                     takefocus=True, command=partial(self._mode, label))
            button.pack(side="left")
            self.views.append(button)
        self.compare_button = ttk.Button(bar, text="Compare", command=self.compare)
        self.compare_button.pack(side="right")
        bottom = ttk.Frame(workspace, padding=(18, 12))
        bottom.pack(side="bottom", fill="x")
        status = ttk.Frame(bottom)
        status.pack(fill="x")
        status.columnconfigure(0, weight=1)
        self.verdict = ttk.Label(status, style="Heading.TLabel")
        self.verdict.grid(row=0, column=0, sticky="w")
        self.outside = ttk.Label(status, text="Outside with lid", style="Note.TLabel")
        self.overall = ttk.Label(status, style="Bold.TLabel", justify="right")
        status.bind("<Configure>", self._layout_status)
        self.next_step = _note(bottom)
        tools = ttk.Frame(bottom)
        tools.pack(fill="x", pady=(8, 0))
        self.selection = tk.StringVar(self.root, LID)
        self.parts = []
        for label in (BODY, LID):
            button = ttk.Radiobutton(tools, text=label, value=label, variable=self.selection, style="View.Toolbutton",
                                     takefocus=True, command=partial(self.select, label))
            button.pack(side="left")
            self.parts.append(button)
        self.edit_button = ttk.Button(tools, text="Edit", command=self.edit_part, style="Edit.TButton")
        self.edit_button.pack(side="right")
        self.details = ttk.Button(tools, text="Review", command=self.review)
        self.details.pack(side="right", padx=(0, 8))
        ttk.Separator(workspace).pack(side="bottom", fill="x")
        self.caption = self.drawing.caption
        self.drawing.pack(fill="both", expand=True)
        return bar

    def _layout_status(self, _event: tk.Event | None = None) -> None:
        if not self.preview:
            return
        available = self.overall.master.winfo_width()
        size = dimensions(self.preview.summary["outside_mm"])
        self.overall.configure(text=size)
        header = self.verdict.winfo_reqwidth() + 12 + self.outside.winfo_reqwidth()
        if header <= available:
            self.outside.grid(row=0, column=1, sticky="e")
            if header + 12 + self.overall.winfo_reqwidth() <= available:
                self.overall.grid(row=0, column=2, columnspan=1, padx=(12, 0), sticky="e")
                return
            row = 1
        else:
            self.outside.grid(row=1, column=0, sticky="e")
            row = 2

        # Give the measurements the full row. Tk's automatic wrapping can split
        # a number or even the two letters of "mm" despite nonbreaking spaces.
        if self.overall.winfo_reqwidth() > available:
            length, width, height = size.split(" × ")
            self.overall.configure(text=f"{length} × {width}\n× {height}")
            if self.overall.winfo_reqwidth() > available:
                self.overall.configure(text=f"{length}\n× {width}\n× {height}")
        self.overall.grid(row=row, column=0, columnspan=2, padx=0, sticky="e")

    def _focus(self, index: int = 0) -> None:
        self.entries[index].focus_set()
        self.entries[index].select_range(0, "end")

    def _discard(self) -> bool:
        return not self.dirty or messagebox.askyesno("Unsaved changes", "Discard your unsaved edits?", parent=self.root, default="no")

    def close(self) -> None:
        if not self.root.tk.call("grab", "current") and self._discard():
            self.workers.shutdown(wait=False, cancel_futures=True)
            self.root.destroy()

    def new(self) -> None:
        if self._discard():
            self._load(parse_request(EXAMPLE, printer="generic"))

    def reset(self) -> None:
        if self.stale:
            self.source = None
            self.initial = None
            self.original = None
            self.stale = False
            self.location.pack_forget()
            self._edited()
            self._focus()
        elif self.source and self._discard():
            self._load(self.source.box, self.source, original=self.original)

    def _load(self, box: Box, source: SavedDesign | None = None, preview: Preview | None = None, *,
              original: Path | None = None) -> None:
        self.loading = True
        self.latest = self.before = None
        self.initial = box
        self.original = original
        self.selection.set(BODY if self.drawing.mode.get() == "Inside" else LID)
        self.source, self.stale = source, False
        self.recover.pack_forget()
        if source:
            if original:
                self.recover.pack(side="left", before=self.revert, padx=(10, 0))
            self.path.set(str(source.root))
            self.location.pack(before=self.divider, fill="x")
            self.root.after_idle(self.folder.xview_moveto, 1)
        else:
            self.location.pack_forget()
        for var, text in zip(self.values, fields(box), strict=True):
            var.set(text)
        self.printer.set(PRINTERS[box.printer])
        self.loading = False
        self.history = History(self._inputs())
        self.dirty = False
        self._refresh(preview)
        if preview and not preview.passed and evidence(preview, self.selection.get()).field:
            self.edit_part()
        else:
            self._focus()

    def _inputs(self) -> Inputs:
        return Inputs(tuple(value.get() for value in self.values), self.printer.get())

    def _input(self, request: str | None = None) -> Box:
        return model.parse([value.get() for value in self.values], self._printer(), request)

    def _printer(self) -> str:
        return next(key for key, label in PRINTERS.items() if label == self.printer.get())

    def _edited(self, *_: str) -> None:
        if not self.loading:
            self.history.record(self._inputs())
            self.dirty = True
            self._refresh()

    def undo(self) -> None:
        self._step(-1)

    def redo(self) -> None:
        self._step(1)

    def _step(self, direction: int) -> None:
        inputs = self.history.step(direction)
        if inputs is None:
            return
        self.loading = True
        for var, text in zip(self.values, inputs.values, strict=True):
            var.set(text)
        self.printer.set(inputs.printer)
        self.loading = False
        self.dirty = True
        self._refresh(reuse=True)

    def _stop_sketch(self) -> None:
        if self.sketching:
            self.sketching.cancel()
            self.sketching = None

    def _retire(self) -> None:
        if self.report and self.report.winfo_exists():
            self.report.destroy()
        self.report = None
        if self.timer:
            self.root.after_cancel(self.timer)
            self.timer = None
        if self.building:
            self.building.cancel()
            self.building = None
        self._stop_sketch()
        self.preview = None
        for button in (self.save_button, self.details, self.edit_button, self.compare_button, *self.parts, *self.views):
            button.state(["disabled"])
        self.edit_button.configure(text="Edit")
        self._target(None)
        self.caption.configure(text="")
        self.outside.grid_remove()
        self.overall.grid_remove()
        self.overall.configure(text="")
        self.next_step.configure(text="")

    def _problem(self, message: str) -> None:
        self.building = None
        self._stop_sketch()
        if message.startswith(("body.stl (", "lid.stl (")):
            message = message.replace("[", "").replace("]", "").replace(", ", " × ").replace(". Reduce", ".\nReduce")
        self.drawing.show(None, message.replace("--printer", "printer"), True)
        self.verdict.configure(text="Check your design", foreground=RUST)
        self.next_step.configure(text="Your edits are still here. Correct the problem to check again.")

    def _header(self) -> None:
        self.undo_button.state(["!disabled" if self.history.can_undo else "disabled"])
        self.redo_button.state(["!disabled" if self.history.can_redo else "disabled"])
        self.save_button.configure(text="Save revision" if self.source else "Save project")
        state = "Saved" if self.source else "Editable example"
        if self.stale:
            state = "Source changed"
        elif self.dirty:
            state = "Unsaved edits"
        self.title.configure(text=state)
        name = f"{self.source.root.name} · " if self.source else ""
        self.root.title(f"{name}Fitted box · printlint")
        self.revert.configure(text="Keep as new" if self.stale else "Revert")
        self.revert.state(["!disabled" if self.dirty or self.stale else "disabled"])

    def _refresh(self, ready: Preview | None = None, *, reuse: bool = False) -> None:
        self._retire()
        printer = self._printer()
        profile = resolve_profile(printer=printer, material="pla")
        self.profile.configure(text=f"{dimensions(profile.usable_bed_mm)}  ·  PLA\n"
                                    f"{profile.nozzle_mm:g} mm nozzle  ·  {profile.layer_height_mm:g} mm layers")
        self.clearance.configure(text="Side gap applies on each side of the body.")
        try:
            if self.stale:
                self.latest = self.before = None
                raise ValueError("The source moved or changed. Reopen an intact folder or keep your edits as a new design.")
            box = self._input()
        except ValueError as error:
            self._header()
            self._problem(str(error))
            return
        self.dirty = box != self.initial
        self._header()
        gap = box.clearance_mm
        self.clearance.configure(text=f"{model.gap_mm(gap)} per side  ·  {model.gap_mm(2 * gap)} across")
        if reuse:
            ready = next((item for item in (self.latest, self.before) if item and item.box == box), None)
        if ready and ready.box == box:
            self._show(ready)
            return
        self.drawing.show(None, "Generating the body and lid")
        self.verdict.configure(text="Checking geometry", foreground=INK)
        self.next_step.configure(text="You can keep editing while the checks run.")
        self.timer = self.root.after(80, self._sketch, box)

    def _sketch(self, box: Box) -> None:
        self.timer = self.root.after(140, self._start, box)
        job = self.sketching = self.workers.submit(model.sketch, box, self.drawing.mode.get())

        def show(image: Image.Image) -> None:
            if self.sketching is job:
                self.drawing.show(None, sketch=image)

        # The full build owns error reporting and the save gate.
        follow(self.root, job, show, lambda _: None)

    def _start(self, box: Box) -> None:
        self.timer = None
        job = self.building = self.workers.submit(model.build, box)

        def finish(result: Preview) -> None:
            if self.building is job:
                self._show(result)

        def fail(message: str) -> None:
            if self.building is job:
                self._problem(message)

        follow(self.root, job, finish, fail)

    def _show(self, result: Preview) -> None:
        self.building = None
        self._stop_sketch()
        self.history.finish_typing()
        self.preview = result
        if self.latest and self.latest.box != result.box:
            self.before = self.latest
        self.latest = result
        for button in (self.details, *self.views, *self.parts):
            button.state(["!disabled"])
        if self.before:
            self.compare_button.state(["!disabled"])
        gap_changed = self.before and self.before.box.clearance_mm != result.box.clearance_mm
        failed = failed_part(result)
        if failed:
            self.selection.set(failed)
            self.drawing.mode.set("Lifted")
        elif gap_changed:
            self.drawing.mode.set("Fit")
            self.selection.set(LID)
        if result.passed:
            if not self.source or self.dirty:
                self.save_button.state(["!disabled"])
            self.verdict.configure(text="Geometry passed", foreground=GREEN)
        else:
            self.verdict.configure(text=f"Geometry failed · {failed}" if failed else "Geometry failed", foreground=RUST)
        compare = result.passed and self.before and (not self.before.passed or gap_changed)
        self.compare_button.state(["selected" if compare else "!selected"])
        self._view()
        self._layout_status()

    def select(self, part: str) -> None:
        if self.preview:
            if (part, self.drawing.mode.get()) in ((LID, "Inside"), (BODY, "Fit")):
                self.drawing.mode.set("Lifted")
            self.selection.set(part)
            self._view()

    def edit_part(self) -> None:
        if self.preview:
            field = evidence(self.preview, self.selection.get(), self.before).field
            if field:
                if field == "Side gap":
                    self.drawing.mode.set("Fit")
                    self._view()
                self._focus(model.FIELDS.index(field))
            else:
                self.review()

    def _target(self, field: str | None) -> None:
        for name, label in zip(model.FIELDS, self.labels, strict=True):
            label.configure(style="Target.TLabel" if name == field else "TLabel")

    def compare(self) -> None:
        if self.preview and self.before:
            self.compare_button.state(["!selected" if self.drawing.comparing else "selected"])
            self._view()

    def _mode(self, mode: str) -> None:
        if mode == "Fit":
            self.selection.set(LID)
        self._view()

    def _view(self) -> None:
        if not self.preview:
            return
        if self.drawing.mode.get() == "Inside":
            self.selection.set(BODY)
        part = self.selection.get()
        self.drawing.part = part
        info = evidence(self.preview, part, self.before)
        self._target(info.field)
        self.edit_button.configure(text=f"Edit {info.field.lower()}" if info.field else "See finding")
        self.edit_button.state(["!disabled"])
        self.next_step.configure(text=info.text)
        self.drawing.show(self.preview, before=self.before if self.compare_button.instate(["selected"]) else None)

    def _watch(self) -> None:
        source = self.source

        def again(_: None = None) -> None:
            self.root.after(1200, self._watch)

        def changed(message: str) -> None:
            if source is self.source:
                self.stale = True
                self._refresh()
            again()

        if source and not self.stale:
            follow(self.root, self.workers.submit(source.verify), again, changed)
        else:
            again()

    def describe(self) -> None:
        current = self.preview
        self.history.finish_typing()
        self._retire()
        self.drawing.show(None, "Waiting for inside measurements")
        self.verdict.configure(text="Describe one fitted box", foreground=INK)
        prompt = Prompt(self.root, "Describe a fitted box", f"Example  {EXAMPLE}\n"
                        "Replace the inside dimensions only. Keep the wall, overlap, side gap and printer shown.",
                        cancel=lambda: self._refresh(current))
        request = prompt.entry("Inside length × width × height in mm")

        def apply() -> None:
            try:
                box = self._input(request.get())
            except ValueError as error:
                prompt.error(str(error))
                return
            prompt.window.destroy()
            self.loading = True
            for var, value in zip(self.values[:3], fields(box)[:3], strict=True):
                var.set(value)
            self.loading = False
            self._edited()
            self.history.finish_typing()
            self._focus()

        prompt.present("Use dimensions", apply)

    def open(self, original: Path | None = None) -> None:
        if not self._discard():
            return
        prompt = Prompt(self.root, "Open a fitted box", "Choose the folder containing project.json. "
                        "The editor checks the saved design without changing it. Projects with jobs stay closed.")
        path = prompt.entry("Project folder", str(original or ""), browse=True)

        def accept() -> None:
            if not path.get().strip():
                prompt.error("Choose a saved project folder.")
                return
            job = self.workers.submit(model.reopen, Path(path.get()))
            prompt.wait("Checking the saved files and geometry", job, lambda pair: self._load(pair[0].box, *pair))

        prompt.present("Open project", accept)

    def save(self) -> None:
        preview, source = self.preview, self.source
        if self.save_button.instate(["disabled"]) or not preview:
            return
        if source:
            note = f"Save beside '{source.root.name}' and keep the original.\n{changes(source.box, preview.box)}"
        else:
            note = f"Inside  {dimensions(preview.box.inside_mm)}\nA new folder will hold the design, both STLs and the checks."
        prompt = Prompt(self.root, "Save a revision" if source else "Save a project", note)
        name = prompt.entry("New folder name")
        location = prompt.entry("Save in", str(source.root.parent if source else Path.home()), browse=not source)
        if source:
            location.state(["readonly"])

        def accept() -> None:
            if self.stale or preview is not self.preview:
                prompt.error("The source moved or changed. Cancel and reopen an intact folder.")
                return
            if not location.get().strip():
                prompt.error("Choose an existing parent folder.")
                return
            job = self.workers.submit(model.publish, preview, Path(location.get()), name.get(), source)
            prompt.wait("Saving and verifying the new folder", job,
                        lambda saved: self._load(saved.box, saved, preview, original=source.root if source else None))

        prompt.present("Save in new folder", accept)

    def review(self) -> None:
        result = self.preview
        if not result:
            return
        box = result.box
        part = failed_part(result) or self.selection.get()
        info = evidence(result, part, self.before)
        sections = [(f"{part} · {dimensions(result.scene.sizes[part])}", info.text)]
        for item in result.summary["checks"]:
            if not item["ok"]:
                report = "\n".join(str(item[k]) for k in ("plain", "message", "fix") if item.get(k))
                sections.append((f"{item['rule']}  ·  {item['part'] or 'Assembly'}  ·  {item['severity']}", report))
        if self.before:
            sections.append(("Changes since the last check", changes(self.before.box, box)))
        for item in result.summary["checks"]:
            if item["ok"]:
                sections.append((item["rule"], item["message"]))
        sections.extend([
            ("Exported parts", "\n".join(f"{name} STL  {dimensions(size)}" for name, size in result.scene.sizes.items())),
            ("Closed dimensions", f"Inside  {dimensions(box.inside_mm)}\nOutside  {dimensions(result.summary['outside_mm'])}\n"
             f"Walls, floor and roof  {number(box.wall_mm)} mm   ·   Overlap  {number(box.engagement_mm)} mm"),
            ("Slip fit · no latch", f"{model.gap_mm(box.clearance_mm)} per side, {model.gap_mm(2 * box.clearance_mm)} across. "
             f"The measured side gap on the exported parts is about {result.summary['lateral_gap_mm']:.9g} mm. "
             "Overlap is how far the lid slides down the sides before its roof rests on the rim."),
            ("1 body.stl   +   1 lid.stl", "Use separate plates, both open side up. For assembly, turn the lid over "
             "180° about X, align the sides and lower it straight down over the body."),
            ("Printer assumptions", f"{self.printer.get()}  ·  {self.profile.cget('text')}\n"
             "Check the actual bed, exclusions, material and nozzle in the slicer."),
            ("Next step", f"{result.summary['next']}\nNo job prepared. Printing and physical fit are untested."),
        ])
        if result.summary["available_preset"]:
            sections.append(("For a separate MK4 workflow only", result.summary["available_preset"]))
        if self.source:
            sections.append(("Project folder", str(self.source.root)))

        def adjust() -> None:
            self.select(part)
            self.edit_part()

        edit = (info.field, adjust) if info.field else None
        self.report = details(self.root, "Geometry passed" if result.passed else "Geometry failed", sections, edit)
