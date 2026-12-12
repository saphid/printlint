"""The fitted-box workspace. Only the Tk thread can publish a result to the screen."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from tkinter import font, messagebox, ttk

from ..design import Box, parse_request
from ..design.box import EXAMPLE
from ..profiles import resolve_profile
from ..project.inspection import SavedDesign
from . import model
from .dialogs import Prompt, details, follow
from .model import Preview, changes, dimensions, fields, number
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
    note.bind("<Configure>", lambda event: note.configure(wraplength=event.width))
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
        self.report: tk.Toplevel | None = None
        self.building: Future[Preview] | None = None
        self.timer: str | None = None
        self.stale = self.dirty = self.loading = False
        self.entries: list[ttk.Entry] = []
        self.values = [tk.StringVar(root) for _ in model.FIELDS]
        self.printer = tk.StringVar(root)
        self._toolbar()
        form = self._form()
        views = self._results()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind_class("TEntry", "<Control-a>", _select)
        for key, action in {"n": self.new, "o": self.open, "s": self.save, "d": self.describe, "r": self.review, "q": self.close}.items():
            # Intercept shortcuts before entry class bindings (Ctrl+D can delete a selection).
            for widget in (root, *self.entries):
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
        ttk.Label(bar, text="printlint", style="Brand.TLabel").pack(side="left")
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=18)
        self.title = ttk.Label(bar, width=1, style="Bold.TLabel")
        self.title.pack(side="left", fill="x", expand=True)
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
                ttk.Label(row, text=model.FIELDS[index]).grid(row=0, column=col, sticky="w", padx=pad, pady=(0, 5))
                field.grid(row=1, column=col, sticky="ew", padx=pad)
                self.entries.append(field)
            if start == 0:
                _note(panel, "Measure usable space with the lid on.")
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
        self.drawing = Drawing(view)
        for label in ("Lifted", "Closed", "Inside"):
            ttk.Radiobutton(bar, text=label, value=label, variable=self.drawing.mode, style="View.Toolbutton",
                            takefocus=True, command=self._view).pack(side="left")
        self.details = ttk.Button(bar, text="Review", command=self.review)
        self.details.pack(side="right")
        bottom = ttk.Frame(workspace, padding=(20, 13))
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

    def _focus(self) -> None:
        self.entries[0].focus_set()
        self.entries[0].select_range(0, "end")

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
            self.stale = False
            self.location.pack_forget()
            self._edited()
            self._focus()
        elif self.source and self._discard():
            self._load(self.source.box, self.source)

    def _load(self, box: Box, source: SavedDesign | None = None, preview: Preview | None = None) -> None:
        self.loading = True
        self.source, self.stale = source, False
        if source:
            self.path.set(str(source.root))
            self.location.pack(before=self.divider, fill="x")
            self.root.after_idle(self.folder.xview_moveto, 1)
        else:
            self.location.pack_forget()
        for var, text in zip(self.values, fields(box), strict=True):
            var.set(text)
        self.printer.set(PRINTERS[box.printer])
        self.loading = False
        self.dirty = False
        self._refresh(preview)
        self._focus()

    def _input(self, request: str | None = None) -> Box:
        return model.parse([value.get() for value in self.values], self._printer(), request)

    def _printer(self) -> str:
        return next(key for key, label in PRINTERS.items() if label == self.printer.get())

    def _edited(self, *_: str) -> None:
        if not self.loading:
            self.dirty = True
            self._refresh()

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
        self.preview = None
        self.save_button.state(["disabled"])
        self.details.state(["disabled"])
        self.caption.configure(text="")
        self.outside.grid_remove()
        self.overall.grid_remove()
        self.overall.configure(text="")
        self.next_step.configure(text="")

    def _problem(self, message: str) -> None:
        self.building = None
        if message.startswith(("body.stl (", "lid.stl (")):
            message = message.replace("[", "").replace("]", "").replace(", ", " × ").replace(". Reduce", ".\nReduce")
        self.drawing.show(None, message.replace("--printer", "printer"), True)
        self.verdict.configure(text="Check your design", foreground=RUST)
        self.next_step.configure(text="Your edits are still here. Correct the problem to check again.")

    def _header(self) -> None:
        self.save_button.configure(text="Save revision" if self.source else "Save project")
        state = "Saved" if self.source else "Editable example"
        if self.stale:
            state = "Source changed"
        elif self.dirty:
            state = "Unsaved edits"
        self.title.configure(text=f"{state}   ·   {self.source.root.name}" if self.source else state)
        self.revert.configure(text="Keep as new" if self.stale else "Revert")
        self.revert.state(["!disabled" if self.dirty or self.stale else "disabled"])

    def _refresh(self, ready: Preview | None = None) -> None:
        self._retire()
        printer = self._printer()
        profile = resolve_profile(printer=printer, material="pla")
        self.profile.configure(text=f"{dimensions(profile.usable_bed_mm)}  ·  PLA\n"
                                    f"{profile.nozzle_mm:g} mm nozzle  ·  {profile.layer_height_mm:g} mm layers")
        self.clearance.configure(text="Side gap applies on each side of the body.")
        try:
            if self.stale:
                raise ValueError("The source moved or changed. Reopen an intact folder or keep your edits as a new design.")
            box = self._input()
        except ValueError as error:
            self._header()
            self._problem(str(error))
            return
        if self.source:
            self.dirty = box != self.source.box
        self._header()
        gap = box.clearance_mm
        self.clearance.configure(text=f"{model.gap_mm(gap)} per side  ·  {model.gap_mm(2 * gap)} across")
        if ready:
            self._show(ready)
            return
        self.drawing.show(None, "Generating the body and lid")
        self.verdict.configure(text="Checking geometry", foreground=INK)
        self.next_step.configure(text="You can keep editing while the checks run.")
        self.timer = self.root.after(260, self._start, box)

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
        self.preview = result
        self.details.state(["!disabled"])
        self._view()
        if result.passed:
            edit = changes(self.source.box, result.box) if self.source else ""
            if not self.source or edit:
                self.save_button.state(["!disabled"])
            self.verdict.configure(text="Geometry passed", foreground=GREEN)
            next_step = edit or ("Check dimensions and save." if not self.source else "Verify your slicer setup before preparing each part.")
            self.next_step.configure(text=f"{next_step}   No job prepared. Physical fit untested.")
        else:
            failure = next(item for item in result.summary["checks"] if not item["ok"])
            self.verdict.configure(text="Geometry failed", foreground=RUST)
            action = "Try a wider base or a shorter box." if failure["rule"] == "P003" else "Review the checks and revise."
            self.next_step.configure(text=f"{failure['rule']}  ·  {failure['message']}  {action}".replace("—", "-"))
        self._layout_status()

    def _view(self) -> None:
        if self.preview:
            self.drawing.show(self.preview)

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
            self._focus()

        prompt.present("Use dimensions", apply)

    def open(self) -> None:
        if not self._discard():
            return
        prompt = Prompt(self.root, "Open a fitted box", "Choose the folder containing project.json. "
                        "The editor checks the saved design without changing it. Projects with jobs stay closed.")
        path = prompt.entry("Project folder", browse=True)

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
            prompt.wait("Saving and verifying the new folder", job, lambda saved: self._load(saved.box, saved, preview))

        prompt.present("Save in new folder", accept)

    def review(self) -> None:
        result = self.preview
        if not result:
            return
        box = result.box
        sections: list[tuple[str, str]] = []
        for item in result.summary["checks"]:
            if not item["ok"]:
                sections.append((f"{item['rule']}  ·  {item['part'] or 'Assembly'}", f"{item['message']}\n{item.get('fix', '')}"))
        sections.extend([
            ("Closed dimensions", f"Inside  {dimensions(box.inside_mm)}\nOutside  {dimensions(result.summary['outside_mm'])}\n"
             f"Walls, floor and roof  {number(box.wall_mm)} mm   ·   Overlap  {number(box.engagement_mm)} mm"),
            ("Slip fit · no latch", f"{model.gap_mm(box.clearance_mm)} per side, {model.gap_mm(2 * box.clearance_mm)} across. "
             f"The measured side gap on the exported parts is about {result.summary['lateral_gap_mm']:.4f} mm. "
             "Overlap is how far the lid slides down the sides before its roof rests on the rim."),
            ("1 body.stl   +   1 lid.stl", "Use separate plates, both open side up. For assembly, turn the lid over "
             "180° about X, align the sides and lower it straight down over the body."),
            ("Printer assumptions", f"{self.printer.get()}  ·  {self.profile.cget('text')}\n"
             "Check the actual bed, exclusions, material and nozzle in the slicer."),
            ("Next step", f"{result.summary['next']}\nNo job prepared. Printing and physical fit are untested."),
        ])
        if result.summary["available_preset"]:
            sections.append(("For a separate MK4 workflow only", result.summary["available_preset"]))
        for item in result.summary["checks"]:
            if item["ok"]:
                sections.append((item["rule"], item["message"]))
        if self.source:
            sections.append(("Project folder", str(self.source.root)))
        self.report = details(self.root, "Geometry passed" if result.passed else "Geometry failed", sections)
