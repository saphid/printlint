"""Keyboard-operable prompts. A rejected choice stays editable."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from tkinter import filedialog, ttk
from typing import TypeVar

from .widgets import FOCUS, GREEN, INK, MUTED, PAPER, RUST

T = TypeVar("T")


def follow(widget: tk.Misc, job: Future[T], done: Callable[[T], None], failed: Callable[[str], None]) -> None:
    """Workers never call Tk. Poll only while the owning window exists."""
    if not job.done():
        widget.after(40, follow, widget, job, done, failed)
    elif not job.cancelled():
        try:
            result = job.result()
        except Exception as error:
            failed(str(error) or type(error).__name__)
        else:
            done(result)


def _window(root: tk.Tk, title: str) -> tk.Toplevel:
    window = tk.Toplevel(root, highlightthickness=2, highlightbackground=GREEN, highlightcolor=GREEN)
    window.withdraw()
    window.transient(root)
    window.title(title)
    return window


def _present(window: tk.Toplevel, focus: tk.Widget) -> None:
    window.update_idletasks()
    parent = window.master
    limit = parent.winfo_width() - 24, parent.winfo_height() - 24
    window.maxsize(*limit)
    w, h = min(window.winfo_reqwidth(), limit[0]), min(window.winfo_reqheight(), limit[1])
    x = parent.winfo_rootx() + (parent.winfo_width() - w) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - h) // 2
    window.geometry(f"+{max(0, x)}+{max(0, y)}")
    window.deiconify()
    window.grab_set()
    focus.focus_set()


class Prompt:
    def __init__(self, root: tk.Tk, title: str, note: str, *, cancel: Callable[[], None] | None = None):
        self.window = _window(root, title)
        self.busy = False
        self.cancel = cancel
        self.body = ttk.Frame(self.window, padding=18)
        self.body.pack(fill="both", expand=True)
        ttk.Label(self.body, text=title, style="Title.TLabel").pack(anchor="w")
        self.wrap = min(root.winfo_width() - 72, 620)
        ttk.Label(self.body, text=note, wraplength=self.wrap, justify="left", style="Note.TLabel").pack(anchor="w", pady=(6, 4))
        self.controls: list[ttk.Widget] = []

    def entry(self, label: str, value: str = "", *, browse: bool = False) -> ttk.Entry:
        ttk.Label(self.body, text=label, style="Bold.TLabel").pack(anchor="w", pady=(14, 5))
        row = ttk.Frame(self.body)
        row.pack(fill="x")
        field = ttk.Entry(row, width=54 if not browse else 40, exportselection=False, font="TkDefaultFont")
        field.pack(side="left", fill="x", expand=True)
        field.insert(0, value)
        field.xview_moveto(1)
        self.controls.append(field)
        if browse:
            def choose() -> None:
                # The picker runs a nested event loop. Escape can still reach this prompt as focus changes.
                self._set_busy(True)
                self.feedback.configure(text="")
                try:
                    folder = filedialog.askdirectory(parent=self.window, title=label, initialdir=field.get() or str(Path.home()),
                                                     mustexist=True)
                except (tk.TclError, OSError, RuntimeError):
                    self.feedback.configure(text="Could not open the folder picker. Type the folder path here.", foreground=RUST)
                    folder = ""
                finally:
                    self._set_busy(False)
                if folder:
                    field.delete(0, "end")
                    field.insert(0, folder)
                    field.xview_moveto(1)
                field.focus_set()

            button = ttk.Button(row, text="Browse", command=choose)
            button.pack(side="left", padx=(8, 0))
            self.controls.append(button)
        return field

    def present(self, action: str, accept: Callable[[], None]) -> None:
        self.feedback = ttk.Label(self.body, wraplength=self.wrap, justify="left")
        buttons = ttk.Frame(self.body)
        buttons.pack(side="bottom", fill="x")
        self.feedback.pack(anchor="w", pady=10)
        cancel = ttk.Button(buttons, text="Cancel", command=self.close)
        cancel.pack(side="left")
        submit = ttk.Button(buttons, text=action, style="Primary.TButton", command=accept)
        submit.pack(side="right")
        self.controls.extend((cancel, submit))
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda event: self.close())
        for field in self.controls:
            if isinstance(field, ttk.Entry):
                field.bind("<Return>", lambda event: submit.invoke())
        _present(self.window, self.controls[0])

    def close(self) -> None:
        if not self.busy:
            self.window.destroy()
            if self.cancel:
                self.cancel()

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        for control in self.controls:
            control.state(["disabled" if busy else "!disabled"])

    def error(self, message: str) -> None:
        self._set_busy(False)
        self.feedback.configure(text=message, foreground=RUST)
        self.controls[0].focus_set()

    def wait(self, message: str, job: Future[T], done: Callable[[T], None]) -> None:
        self._set_busy(True)
        self.feedback.configure(text=message, foreground=GREEN)

        def finish(result: T) -> None:
            self.window.destroy()
            done(result)

        follow(self.window, job, finish, self.error)


def details(root: tk.Tk, title: str, sections: list[tuple[str, str]],
            edit: tuple[str, Callable[[], None]] | None = None) -> tk.Toplevel:
    window = _window(root, title)
    body = ttk.Frame(window, padding=16)
    body.pack(fill="both", expand=True)
    buttons = ttk.Frame(body)
    buttons.pack(side="bottom", fill="x", pady=(10, 0))
    close = ttk.Button(buttons, text="Close", command=window.destroy)
    close.pack(side="left")
    if edit:
        field, action = edit

        def adjust() -> None:
            window.destroy()
            action()

        ttk.Button(buttons, text=f"Edit {field.lower()}", command=adjust, style="Edit.TButton").pack(side="right")
        window.bind("<Control-e>", lambda event: adjust())
        if root.tk.call("tk", "windowingsystem") == "aqua":
            window.bind("<Command-e>", lambda event: adjust())
    text = tk.Text(body, wrap="word", width=68, height=21, padx=12, pady=6, background=PAPER, foreground=INK, borderwidth=0,
                   highlightthickness=2, highlightcolor=FOCUS, font="TkDefaultFont", spacing2=3, takefocus=True)
    scroll = ttk.Scrollbar(body, command=text.yview, takefocus=False)
    scroll.pack(side="right", fill="y")
    text.configure(yscrollcommand=scroll.set)
    text.pack(fill="both", expand=True)
    text.tag_configure("title", foreground=GREEN, font="TkHeadingFont", spacing1=10, spacing3=4)
    text.tag_configure("note", foreground=MUTED, spacing3=4)
    for heading, note in sections:
        text.insert("end", heading + "\n", "title")
        text.insert("end", note.replace("—", "-") + "\n", "note")
    text.configure(state="disabled")

    def to_close(event: tk.Event) -> str:
        close.focus_set()
        return "break"

    text.bind("<Tab>", to_close)
    window.bind("<Escape>", lambda event: window.destroy())
    _present(window, text)
    return window
