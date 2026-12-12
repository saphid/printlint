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
        super().__init__(parent, bg=STAGE, width=1, height=1, highlightthickness=0)
        self.preview: Preview | None = None
        self.message = ""
        self.error = False
        self.mode = tk.StringVar(self, "Lifted")
        self.photo: tk.PhotoImage | None = None
        self.pending: str | None = None
        self.bind("<Configure>", self._resize)

    def _resize(self, event: tk.Event) -> None:
        if self.pending:
            self.after_cancel(self.pending)
        self.pending = self.after(50, self.draw)

    def show(self, preview: Preview | None, message: str = "", error: bool = False) -> None:
        self.preview, self.message, self.error = preview, message, error
        self.draw()

    def draw(self) -> None:
        self.delete("all")
        self.photo = None
        w, h = self.winfo_width(), self.winfo_height()
        if not self.preview:
            self.create_text(w / 2, h / 2, text=self.message, fill=RUST if self.error else MUTED,
                             font="TkHeadingFont", justify="center", width=max(1, w - 72))
            return
        inside = self.mode.get() == "Inside"
        source = self.preview.views[self.mode.get()]
        pad = font.nametofont("TkDefaultFont").metrics("linespace") * 2 if inside else 0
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
        if inside:
            length, width, _ = self.preview.box.inside_mm
            wall = self.preview.box.wall_mm
            dx, dy = size[0] * wall / (length + 2 * wall), size[1] * wall / (width + 2 * wall)
            self._dimension(x + dx, y - 9, size[0] - 2 * dx, f"Length  {number(length)} mm")
            self._dimension(x + size[0] + 9, y + dy, size[1] - 2 * dy, f"Width  {number(width)} mm", vertical=True)

    def _dimension(self, x: float, y: float, span: float, text: str, *, vertical: bool = False) -> None:
        dx, dy = (0.0, span) if vertical else (span, 0.0)
        line = self.create_line(x, y, x + dx, y + dy, width=2, fill=GREEN)
        if span > 24:
            self.itemconfigure(line, arrow="both")
        if vertical and font.nametofont("TkHeadingFont").measure(text) > 2 * (self.winfo_height() - y - dy / 2):
            text = text.split("  ")[-1]
        self.create_text(x + dx / 2 + (6 if vertical else 0), y + dy / 2 - (0 if vertical else 6), text=text,
                         anchor="n" if vertical else "s", angle=90 if vertical else 0, fill=INK, font="TkHeadingFont")
