"""Headless installs can import printlint and ask how to enable the editor."""

import os
import subprocess
import sys


def _run(code):
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    return subprocess.run([sys.executable, "-c", code], env=env, text=True, capture_output=True, timeout=60)


def test_editor_imports_are_headless_and_launch_explains_missing_toolkit():
    result = _run("""
import sys
sys.modules['tkinter'] = None
import printlint.cli, printlint.mcp_server, printlint.editor.model
from printlint.editor.__main__ import main
assert 'printlint.editor.app' not in sys.modules
sys.exit(main())
""")
    assert result.returncode == 2
    assert "Tk" in result.stderr and "printlint" in result.stderr
    assert not result.stdout and "Traceback" not in result.stderr


def test_editor_skips_startup_profiles_and_explains_display_failure():
    result = _run("""
from types import SimpleNamespace
import sys
from printlint.editor.__main__ import main
class Window:
    def __init__(self):
        self.readprofile("__main__", "Tk")
        raise RuntimeError("display unavailable")
    def readprofile(self, baseName, className):
        raise AssertionError("Unexpected startup profile")
sys.modules["tkinter"] = SimpleNamespace(Tk=Window, TclError=RuntimeError)
sys.exit(main())
""")
    assert result.returncode == 2
    assert "display" in result.stderr and "Traceback" not in result.stderr
