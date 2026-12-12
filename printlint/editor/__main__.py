"""Start the optional desktop UI only when explicitly requested."""

import sys


def main() -> int:
    try:
        import tkinter as tk
    except ImportError:
        print("The printlint editor needs Python with Tk support. Install your Python distribution's Tk package "
              "(often python3-tk) or use a Python build with Tk. The CLI and MCP still work without it.", file=sys.stderr)
        return 2

    class Window(tk.Tk):
        def readprofile(self, baseName: str, className: str) -> None:
            """Skip Python and Tcl startup files. Without HOME, Tk looks in the current folder."""

    try:
        root = Window()
    except tk.TclError as error:
        print(f"Cannot start the printlint editor. Use a graphical desktop and check Tk with python -m tkinter. "
              f"The CLI and MCP work without a display. ({error})", file=sys.stderr)
        return 2

    from .app import Editor

    Editor(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
