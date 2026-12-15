"""Native controls and an orthographic, part-selectable model view."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from tkinter import font, ttk
from typing import NamedTuple

from PIL import Image, ImageDraw, ImageFilter

from .model import Preview, changes, dimensions, gap_mm, number
from .preview import BODY, LID, Panel

PAPER, STAGE, LINE = "#ffffff", "#e9f2ef", "#cbdad7"
INK, MUTED, GREEN, RUST, FOCUS = "#112e37", "#47606a", "#086556", "#a83713", "#175cca"


def style(root: tk.Tk) -> None:
    theme = ttk.Style(root)
    theme.theme_use("clam")
    default = font.nametofont("TkDefaultFont")
    size = int(default.actual("size"))
    if 0 < size < 11:
        size = 11
        default.configure(size=size)
        font.nametofont("TkHeadingFont").configure(size=size)
    family = str(default.actual("family"))
    step = 1 if size > 0 else -1
    theme.configure(".", font="TkDefaultFont", background=PAPER, foreground=INK, bordercolor=LINE, focuscolor=FOCUS)
    theme.configure("TSeparator", background=LINE)
    for name, level in (("Brand", 6), ("Title", 4), ("Heading", 1), ("Bold", 0)):
        theme.configure(f"{name}.TLabel", font=(family, size + step * level, "bold"))
    theme.configure("Note.TLabel", foreground=MUTED)
    theme.configure("Stage.TFrame", background=STAGE)
    theme.configure("Stage.TLabel", background=STAGE, foreground=MUTED)
    theme.configure("Target.TLabel", foreground=FOCUS, font=(family, size, "bold"))
    padding = (7, 5) if root.winfo_screenwidth() < 100 * default.measure("0") else (11, 7)
    for target, color, text, active in (
        ("TButton", PAPER, INK, "#e4f0ec"),
        ("Primary.TButton", GREEN, PAPER, "#074d44"),
        ("Edit.TButton", FOCUS, PAPER, "#134292"),
        ("View.Toolbutton", PAPER, INK, "#d4ebe8"),
    ):
        theme.configure(target, background=color, foreground=text, padding=padding, borderwidth=1, relief="solid", width=0,
                        anchor="center", font=(family, size, "bold"), lightcolor=color, darkcolor=color, focusthickness=2)
        theme.map(target, background=[("disabled", "#edf1f0"), ("selected", INK), ("active", active)],
                  foreground=[("disabled", "#607679"), ("selected", PAPER)],
                  focuscolor=[("selected", PAPER), ("focus", PAPER if text == PAPER else FOCUS)],
                  bordercolor=[("focus", FOCUS), ("!focus", LINE if color == PAPER else color)],
                  lightcolor=[("focus", FOCUS), ("!focus", color)], darkcolor=[("focus", FOCUS), ("!focus", color)])
    for target in ("TEntry", "TCombobox"):
        theme.configure(target, padding=(7, 7), foreground=INK, fieldbackground=PAPER, selectbackground=FOCUS,
                        selectforeground=PAPER, insertcolor=INK, arrowsize=16)
        theme.map(target, bordercolor=[("focus", FOCUS), ("!focus", "#95afae")],
                  lightcolor=[("focus", FOCUS), ("!focus", PAPER)], darkcolor=[("focus", FOCUS), ("!focus", PAPER)],
                  selectbackground=[("focus", FOCUS), ("!focus", PAPER)], selectforeground=[("focus", PAPER), ("!focus", INK)],
                  foreground=[("readonly", INK)], fieldbackground=[("readonly", PAPER)])
    root.option_add("*TCombobox*Listbox.font", "TkDefaultFont")

    def activate(event: tk.Event) -> None:
        if isinstance(event.widget, (ttk.Button, ttk.Radiobutton)):
            event.widget.invoke()

    root.bind_class("TButton", "<Return>", activate)
    root.bind_class("TRadiobutton", "<Return>", activate)

    def clear_selection(event: tk.Event) -> None:
        if isinstance(event.widget, ttk.Entry):
            event.widget.selection_clear()

    for name in ("TEntry", "TCombobox"):
        root.bind_class(name, "<FocusOut>", clear_selection, add="+")


class Form(ttk.Frame):
    """Scroll long forms at high text scales. Tabbing brings each control into view."""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        width = min(450, max(320, font.nametofont("TkDefaultFont").measure("0") * 40),
                    max(290, round(self.winfo_screenwidth() * 0.37)))
        canvas = tk.Canvas(self, width=width, height=1, bg=PAPER, highlightthickness=0)
        bar = ttk.Scrollbar(self, command=canvas.yview, takefocus=False)
        canvas.configure(yscrollcommand=bar.set)
        canvas.pack(side="left", fill="both", expand=True)
        self.body = ttk.Frame(canvas, padding=(16, 14))
        window = canvas.create_window(0, 0, anchor="nw", window=self.body)

        def resize(event: tk.Event) -> None:
            canvas.itemconfigure(window, width=canvas.winfo_width())
            height = self.body.winfo_reqheight()
            canvas.configure(scrollregion=(0, 0, canvas.winfo_width(), height))
            if height > canvas.winfo_height():
                bar.pack(side="right", fill="y")
            else:
                bar.pack_forget()
                canvas.yview_moveto(0)

        def reveal(event: tk.Event) -> None:
            field = event.widget
            if not str(field).startswith(str(self.body) + "."):
                return
            top = field.winfo_rooty() - self.body.winfo_rooty() - 32
            bottom = top + field.winfo_height() + 52
            if top < canvas.canvasy(0) or bottom > canvas.canvasy(canvas.winfo_height()):
                canvas.yview_moveto(max(0, top - 20) / max(1, self.body.winfo_reqheight()))

        def wheel(event: tk.Event) -> None:
            if str(event.widget).startswith(str(canvas)):
                canvas.yview_scroll(-1 if event.num == 4 or event.delta > 0 else 1, "units")

        self.body.bind("<Configure>", resize)
        canvas.bind("<Configure>", resize)
        self.winfo_toplevel().bind("<FocusIn>", reveal, add="+")
        for key in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.winfo_toplevel().bind(key, wheel, add="+")


class Tile(NamedTuple):
    panel: Panel
    x: int
    y: int
    ratio: float
    selected: str | None = None


Target = tuple[int, int, Image.Image]


class Drawing(tk.Canvas):
    def __init__(self, parent: tk.Misc, select: Callable[[str], None] | None = None) -> None:
        super().__init__(parent, bg=STAGE, width=1, height=56, highlightthickness=0)
        self.select_part = select
        self.part = BODY
        self.before: Preview | None = None
        self.sketch: Image.Image | None = None
        self.targets: tuple[Target, ...] = ()
        self.frames: dict[tuple[int, int, tuple[Tile, ...]], tuple[tk.PhotoImage, tuple[Target, ...]]] = {}
        self.preview: Preview | None = None
        self.message = ""
        self.error = False
        self.mode = tk.StringVar(self, "Lifted")
        self.caption = ttk.Label(parent, style="Stage.TLabel", justify="center", anchor="center")
        self.caption.pack(side="bottom", fill="x", padx=12, pady=(0, 14))
        self.photo: tk.PhotoImage | None = None
        self.pending: str | None = None
        self.bind("<Configure>", self._resize)
        self.bind("<Motion>", self._hover)
        self.bind("<Button-1>", self._pick)
        # A wide caption can temporarily leave the canvas unmapped during resize.
        parent.bind("<Configure>", self._resize, add="+")

    def _resize(self, event: tk.Event) -> None:
        if self.pending:
            self.after_cancel(self.pending)
        self.pending = self.after_idle(self.draw)

    def show(self, preview: Preview | None, message: str = "", error: bool = False, *,
             before: Preview | None = None, sketch: Image.Image | None = None) -> None:
        if self.pending:
            self.after_cancel(self.pending)
        self.preview, self.message, self.error = preview, message, error
        self.before, self.sketch = before, sketch
        self.draw()

    @property
    def comparing(self) -> bool:
        return self.before is not None

    def _hit(self, x: int, y: int) -> str | None:
        if self.select_part is None or not self.preview:
            return None
        for left, top, image in self.targets:
            if left <= x < left + image.width and top <= y < top + image.height:
                pixel = image.getpixel((x - left, y - top))
                assert isinstance(pixel, tuple)
                red, _, blue, alpha = pixel
                if alpha >= 128:
                    return BODY if blue > red else LID
        return None

    def _hover(self, event: tk.Event) -> None:
        self.configure(cursor="hand2" if self._hit(event.x, event.y) else "")

    def _pick(self, event: tk.Event) -> None:
        if self.select_part and (part := self._hit(event.x, event.y)):
            self.select_part(part)

    def _compact(self, labels: tuple[str, ...], w: int, h: int) -> tuple[str, bool]:
        # Keep the values on single lines. Long decimals or large headings
        # can otherwise wrap enough times to push the model out of view.
        for name in ("TkHeadingFont", "TkDefaultFont"):
            face = font.nametofont(name)
            line = face.metrics("linespace")
            widest = max(map(face.measure, labels))
            side = widest + 32 + 3 * line <= w
            reserve = 12 if side else self.winfo_reqheight() + 18
            if widest <= w - 32 and len(labels) * line + reserve <= h:
                return name, side
        return "TkDefaultFont", False

    def _labels(self, preview: Preview, source: Image.Image) -> tuple[int, str, str]:
        """Choose both full axis labels or a single, complete dimension list."""
        view_w, view_h = self.master.winfo_width(), self.master.winfo_height()
        inside = self.mode.get() == "Inside"
        side = False
        pad = 0
        horizontal = vertical = ""
        size = dimensions(round(n, 3) for n in preview.scene.sizes[self.part])
        caption = f"{self.part} STL   ·   {size}"
        if self.mode.get() == "Fit":
            caption = "Closed rim   ·   section through both walls"
        face = "TkDefaultFont"
        if inside:
            length, width, height = preview.box.inside_mm
            horizontal, vertical = f"Length  {number(length)} mm", f"Width  {number(width)} mm"
            caption = f"Inside height  {number(height)} mm  ·  floor to rim"
            face = "TkHeadingFont"
            heading = font.nametofont(face)
            line = heading.metrics("linespace")
            # Reserve the caption and the two axes. Keep the rotated text within
            # the model's height so it cannot overlap the horizontal label.
            available = view_w - 48 - 2 * line
            image_height = min(view_h - 32 - 3 * line - 20, available * source.height / source.width)
            if (heading.measure(horizontal) + 4 <= available and heading.measure(vertical) + 4 <= image_height
                    and heading.measure(caption) <= view_w - 32):
                pad = 2 * line
            else:
                labels = (horizontal, vertical, f"Height  {number(height)} mm")
                face, side = self._compact(labels, view_w, view_h)
                caption = "\n".join(labels)
        self.caption.configure(text=caption, wraplength=max(1, view_w - 32), justify="left" if side else "center",
                               font=face, foreground=INK if inside else MUTED)
        self.caption.pack_configure(side="right" if side else "bottom", fill="y" if side else "x",
                                    padx=(8, 18) if side else 12, pady=4 if side else (0, 14))
        return pad, horizontal, vertical

    @staticmethod
    def _paint(frame: Image.Image, tile: Tile) -> Target:
        panel, x, y, ratio, selected = tile
        source = panel.image
        size = max(1, round(ratio * source.width)), max(1, round(ratio * source.height))
        image = source.resize(size, Image.Resampling.LANCZOS)
        alpha = image.getchannel("A")
        shadow = Image.new("L", (size[0] + 32, size[1] + 32))
        shadow.paste(66, (16, 16, 16 + size[0], 16 + size[1]), alpha)
        frame.paste(INK, (x - 16, y - 10, x + size[0] + 16, y + size[1] + 22), shadow.filter(ImageFilter.GaussianBlur(7)))
        if selected and panel.edges:
            outline = panel.mask(selected).resize(size, Image.Resampling.BILINEAR)
            for offset, color in ((4, FOCUS), (2, PAPER)):
                for dx, dy in ((offset, 0), (0, offset), (-offset, 0), (0, -offset)):
                    frame.paste(color, (x + dx, y + dy, x + size[0] + dx, y + size[1] + dy), outline)
        frame.paste(image, (x, y), alpha)
        return x, y, image

    def _display(self, tiles: tuple[Tile, ...]) -> None:
        w, h = self.winfo_width(), self.winfo_height()
        key = w, h, tiles
        # Keep just the two checked frames needed to step back and forward.
        # Never cache a draft or restore a hit target without its exact image.
        if key in self.frames:
            self.photo, self.targets = self.frames[key]
        else:
            frame = Image.new("RGB", (w, h), STAGE)
            ImageDraw.Draw(frame).point([(i, j) for i in range(10, w, 20) for j in range(10, h, 20)], fill="#bdcfca")
            targets = tuple(self._paint(frame, tile) for tile in tiles)
            # PPM works without Pillow's optional Tk extension.
            pixels = f"P6\n{w} {h}\n255\n".encode("ascii") + frame.tobytes()
            self.photo = tk.PhotoImage(master=self, data=pixels, format="PPM")
            if self.preview:
                self.targets = targets
                if len(self.frames) == 2:
                    del self.frames[next(iter(self.frames))]
                self.frames[key] = self.photo, targets
        self.tag_lower(self.create_image(0, 0, image=self.photo, anchor="nw"))

    def _height(self, panel: Panel, x: int, y: int, ratio: float, height: float, limit: float) -> None:
        """Dimension the outside of the actual part, never the exploded distance."""
        edge, top, bottom = panel.edges[self.part]
        start = x + edge * ratio
        top, bottom = y + top * ratio, y + bottom * ratio
        end = start + 18
        label = f"{round(height, 3):g} mm"
        face = font.nametofont("TkHeadingFont")
        if end + face.measure(label) + 20 > limit or bottom - top < 12:
            return
        for v in (top, bottom):
            self.create_line(start + 4, v, end + 5, v, fill=FOCUS)
        line = self.create_line(end, top, end, bottom, width=2, fill=FOCUS)
        if bottom - top > 24:
            self.itemconfigure(line, arrow="both")
        self.create_text(end + 10, (top + bottom) / 2, text=label, anchor="w", font="TkHeadingFont", fill=INK)

    def _gap(self, panel: Panel, x: int, y: int, ratio: float, result: Preview) -> None:
        if not panel.gap:
            return
        left, right = (x + ratio * u for u in panel.gap)
        bottom = y + round(panel.image.height * ratio)
        wall = x + ratio * panel.image.width - right
        face = font.nametofont("TkHeadingFont")
        line = face.metrics("linespace")
        if wall > face.measure(BODY) + 12 and bottom - y > wall + line + 10:
            self.create_text(left - wall / 2, (y + wall + bottom) / 2, text=BODY, font="TkHeadingFont", fill=PAPER)
            self.create_text(right + wall / 2, y + wall / 2, text=LID, font="TkHeadingFont", fill=INK)
        for u, step in ((left, -16), (right, 16)):
            self.create_line(u, bottom + 2, u, bottom + 14, fill=INK)
            self.create_line(u + step, bottom + 9, u, bottom + 9, fill=INK, arrow="last")
        measured = gap_mm(round(result.summary["lateral_gap_mm"], 4))
        self.create_text((left + right) / 2, bottom + 16, anchor="n", text=measured, font="TkHeadingFont", fill=INK)

    def _compare(self, w: int, h: int, before: Preview, now: Preview) -> None:
        tiles = []
        mode = self.mode.get()
        pair = (before.scene.panels[mode], now.scene.panels[mode])
        face = font.nametofont("TkHeadingFont")
        line = face.metrics("linespace") + 12
        if mode == "Fit":
            h -= line + 6
        # Each raster was fitted independently. Normalize by its camera scale
        # before fitting the pair, so a shorter box actually looks shorter.
        scale = min(min((w / 2 - 32) / p.image.width, (h - line - 24) / p.image.height) * p.pixels_per_mm for p in pair)
        if scale <= 0:
            return
        bottom = (h + line + max(p.image.height * scale / p.pixels_per_mm for p in pair)) / 2
        self.create_line(w / 2, 12, w / 2, h - 12, fill="#b0c5c1")
        for index, (panel, result) in enumerate(zip(pair, (before, now), strict=True)):
            center = w * (index * 2 + 1) / 4
            name = "Now" if index else "Before"
            state = "Passed" if result.passed else "Failed"
            label = f"{name}  ·  {state}"
            self.create_text(center, line / 2, text=label if face.measure(label) < w / 2 - 12 else name,
                             font="TkHeadingFont", fill=GREEN if result.passed else RUST)
            ratio = scale / panel.pixels_per_mm
            x = round(center - panel.image.width * ratio / 2)
            y = round(bottom - panel.image.height * ratio)
            tiles.append(Tile(panel, x, y, ratio, self.part if index else None))
            if mode == "Lifted":
                self._height(panel, x, y, ratio, result.scene.sizes[self.part][2], (index + 1) * w / 2)
            elif mode == "Fit":
                self._gap(panel, x, y, ratio, result)
        self._display(tuple(tiles))

    def draw(self) -> None:
        self.pending = None
        self.delete("all")
        self.targets = ()
        self.photo = None
        w, h = self.winfo_width(), self.winfo_height()
        result = self.preview
        if not result and not self.sketch:
            self.caption.configure(text="")
            self.create_text(w / 2, h / 2, text=self.message, fill=RUST if self.error else MUTED,
                             font="TkHeadingFont", justify="center", width=max(1, w - 48))
            return
        if result and not self.before:
            panel = result.scene.panels[self.mode.get()]
            source = panel.image
            pad, horizontal, vertical = self._labels(result, source)
            if panel.gap:
                h -= font.nametofont("TkHeadingFont").metrics("linespace") + 18
            ratio = min((w - 48 - pad) / source.width, (h - 32 - pad) / source.height)
            if ratio <= 0:
                return
            width, height = round(source.width * ratio), round(source.height * ratio)
            x, y = (w - width - pad) // 2, (h - height + pad) // 2
            self._display((Tile(panel, x, y, ratio, self.part),))
            if panel.edges and self.mode.get() == "Lifted":
                self._height(panel, x, y, ratio, result.scene.sizes[self.part][2], w)
            if panel.gap:
                self._gap(panel, x, y, ratio, result)
            if pad:
                length, depth, _ = result.box.inside_mm
                wall = result.box.wall_mm
                dx, dy = width * wall / (length + 2 * wall), height * wall / (depth + 2 * wall)
                self._dimension(x + dx, y - 9, width - 2 * dx, horizontal)
                self._dimension(x + width + 9, y + dy, height - 2 * dy, vertical, vertical=True)
        else:
            caption = "Draft  ·  Checking both parts"
            if result and self.before:
                self._compare(w, h, self.before, result)
                caption = changes(self.before.box, result.box)
                heading = font.nametofont("TkHeadingFont")
                if heading.measure(f"{caption}   ·   Same scale") <= w - 32:
                    caption += "   ·   Same scale"
                elif heading.measure(caption) > w - 32:
                    caption = "Same scale  ·  Review all changes"
            elif self.sketch:
                source = self.sketch
                ratio = min((w - 48) / source.width, (h - 32) / source.height)
                if ratio > 0:
                    x, y = round((w - source.width * ratio) / 2), round((h - source.height * ratio) / 2)
                    self._display((Tile(Panel(source, 1, {}), x, y, ratio),))
            self.caption.configure(text=caption, wraplength=max(1, self.master.winfo_width() - 28), font="TkHeadingFont",
                                   foreground=INK, justify="center")
            self.caption.pack_configure(side="bottom", fill="x", padx=12, pady=(0, 14))

    def _dimension(self, x: float, y: float, span: float, text: str, *, vertical: bool = False) -> None:
        dx, dy = (0.0, span) if vertical else (span, 0.0)
        line = self.create_line(x, y, x + dx, y + dy, width=2, fill=GREEN)
        if span > 24:
            self.itemconfigure(line, arrow="both")
        self.create_text(x + dx / 2 + (6 if vertical else 0), y + dy / 2 - (0 if vertical else 6), text=text,
                         anchor="n" if vertical else "s", angle=90 if vertical else 0, fill=INK, font="TkHeadingFont")
