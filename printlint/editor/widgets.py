"""Native controls and the non-interactive, scale-to-fit model view."""

from __future__ import annotations

import tkinter as tk
from tkinter import font, ttk

from PIL import Image, ImageDraw, ImageFilter

from .model import Preview, number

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
    for target, color, text, active in (
        ("TButton", PAPER, INK, "#e4f0ec"),
        ("Primary.TButton", GREEN, PAPER, "#074d44"),
        ("View.Toolbutton", PAPER, INK, "#d4ebe8"),
    ):
        theme.configure(target, background=color, foreground=text, padding=(12, 7), borderwidth=1, relief="solid", width=0,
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
        width = min(450, max(340, font.nametofont("TkDefaultFont").measure("0") * 40))
        canvas = tk.Canvas(self, width=width, height=1, bg=PAPER, highlightthickness=0)
        bar = ttk.Scrollbar(self, command=canvas.yview, takefocus=False)
        canvas.configure(yscrollcommand=bar.set)
        canvas.pack(side="left", fill="both", expand=True)
        self.body = ttk.Frame(canvas, padding=(20, 14))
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


class Drawing(tk.Canvas):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent, bg=STAGE, width=1, height=56, highlightthickness=0)
        self.preview: Preview | None = None
        self.message = ""
        self.error = False
        self.mode = tk.StringVar(self, "Lifted")
        self.caption = ttk.Label(parent, style="Stage.TLabel", justify="center", anchor="center")
        self.caption.pack(side="bottom", fill="x", padx=12, pady=(0, 14))
        self.photo: tk.PhotoImage | None = None
        self.pending: str | None = None
        self.bind("<Configure>", self._resize)
        # A wide caption can temporarily leave the canvas unmapped during resize.
        parent.bind("<Configure>", self._resize, add="+")

    def _resize(self, event: tk.Event) -> None:
        if self.pending:
            self.after_cancel(self.pending)
        self.pending = self.after_idle(self.draw)

    def show(self, preview: Preview | None, message: str = "", error: bool = False) -> None:
        if self.pending:
            self.after_cancel(self.pending)
        self.preview, self.message, self.error = preview, message, error
        self.draw()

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
        caption = "1 body  +  1 lid    ·    Print separately, open side up"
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

    def draw(self) -> None:
        self.pending = None
        self.delete("all")
        self.photo = None
        w, h = self.winfo_width(), self.winfo_height()
        if not self.preview:
            self.caption.configure(text="")
            self.create_text(w / 2, h / 2, text=self.message, fill=RUST if self.error else MUTED,
                             font="TkHeadingFont", justify="center", width=max(1, w - 72))
            return
        source = self.preview.views[self.mode.get()]
        pad, horizontal, vertical = self._labels(self.preview, source)
        ratio = min((w - 48 - pad) / source.width, (h - 32 - pad) / source.height)
        if ratio <= 0:
            return
        size = max(1, round(ratio * source.width)), max(1, round(ratio * source.height))
        image = source.resize(size, Image.Resampling.LANCZOS)
        x, y = (w - size[0] - pad) // 2, (h - size[1] + pad) // 2
        frame = Image.new("RGB", (w, h), STAGE)
        ImageDraw.Draw(frame).point([(i, j) for i in range(10, w, 20) for j in range(10, h, 20)], fill="#bdcfca")
        shadow = Image.new("L", frame.size)
        shadow.paste(74, (x, y + 7, x + size[0], y + size[1] + 7), image.getchannel("A"))
        frame.paste(INK, (0, 0, w, h), shadow.filter(ImageFilter.GaussianBlur(8)))
        frame.paste(image, (x, y), image)
        # Tk reads RGB directly as PPM, even without Pillow's optional Tk extension.
        pixels = f"P6\n{w} {h}\n255\n".encode("ascii") + frame.tobytes()
        self.photo = tk.PhotoImage(master=self, data=pixels, format="PPM")
        self.create_image(0, 0, image=self.photo, anchor="nw")
        if pad:
            length, width, _ = self.preview.box.inside_mm
            wall = self.preview.box.wall_mm
            dx, dy = size[0] * wall / (length + 2 * wall), size[1] * wall / (width + 2 * wall)
            self._dimension(x + dx, y - 9, size[0] - 2 * dx, horizontal)
            self._dimension(x + size[0] + 9, y + dy, size[1] - 2 * dy, vertical, vertical=True)

    def _dimension(self, x: float, y: float, span: float, text: str, *, vertical: bool = False) -> None:
        dx, dy = (0.0, span) if vertical else (span, 0.0)
        line = self.create_line(x, y, x + dx, y + dy, width=2, fill=GREEN)
        if span > 24:
            self.itemconfigure(line, arrow="both")
        self.create_text(x + dx / 2 + (6 if vertical else 0), y + dy / 2 - (0 if vertical else 6), text=text,
                         anchor="n" if vertical else "s", angle=90 if vertical else 0, fill=INK, font="TkHeadingFont")
