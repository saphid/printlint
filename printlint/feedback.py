"""``printlint feedback``: turn "this confused me / this looks wrong" into a pre-filled GitHub issue link.

Nothing is sent from here. The command builds a ``github.com/.../issues/new?template=...`` URL whose query fields land in
the matching issue form (``.github/ISSUE_TEMPLATE/*.yml``), then opens it in the browser or prints it. The user reviews
and submits on GitHub. Paths are cut to file names, and the user name and computer name are scrubbed before the URL is
built. The only file written is a small cache of the last human-readable ``check`` report (for ``--last``).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import Path
from typing import Any, TextIO

from ._version import __version__

REPO_URL = "https://github.com/saphid/printlint"
NEW_ISSUE_URL = f"{REPO_URL}/issues/new"
ISSUE_FORMS_URL = f"{NEW_ISSUE_URL}/choose"
# GitHub answers 500 once a signed-out user's /issues/new URL passes ~6,900 characters (the login redirect carries it);
# stay well below that.
MAX_URL_CHARS = 6000
MAX_COMMAND_CHARS = 500
MAX_STORED_OUTPUT_CHARS = 64_000
MAX_STDIN_BYTES = 1_000_000
LAST_CHECK_FILE = "last-check.json"
FULL_OUTPUT_FILE = "feedback-output.txt"
HINT_TEXT = "Something unclear or wrong? Run: printlint feedback"
HINT_ENV = "PRINTLINT_NO_FEEDBACK_HINT"
CACHE_ENV = "PRINTLINT_CACHE_DIR"
FIELD_IDS = ("description", "command", "output", "environment")


@dataclass(frozen=True)
class Kind:
    key: str
    template: str
    label: str  # kind label, applied by the form together with "feedback"
    menu: str  # plain words for the prompt
    title: str  # default issue title
    fields: tuple[str, ...]


KINDS: dict[str, Kind] = {
    k.key: k
    for k in (
        Kind("confusing", "confusing-output.yml", "confusing-output", "The output was hard to understand", "Confusing output", FIELD_IDS),
        Kind(
            "wrong",
            "wrong-result.yml",
            "wrong-result",
            "A result looks wrong (a false alarm, or it missed a problem)",
            "Wrong result",
            FIELD_IDS,
        ),
        Kind("install", "install-problem.yml", "install-problem", "printlint will not install or run", "Install or run problem", FIELD_IDS),
        Kind("idea", "idea.yml", "idea", "An idea or a request", "Idea", ("description", "environment")),
    )
}
PRIVACY_NOTE = (
    "Before you send it:\n"
    "  - Folder paths are cut down to file names. Your user name and computer name are removed.\n"
    "  - Your model file is not uploaded. To share it, drag it into the issue on GitHub (zip it first if GitHub refuses it).\n"
    "  - Nothing is sent until you press \"Create\" on GitHub. You can change or delete any text first.\n"
    "  - GitHub may ask you to sign in (a free account)."
)


# --- cache of the last check -------------------------------------------------------------------------------------


def cache_dir() -> Path:
    """Per-user cache folder: ``$PRINTLINT_CACHE_DIR``, else the OS convention (LOCALAPPDATA, ~/Library/Caches, XDG)."""
    override = os.environ.get(CACHE_ENV)
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "printlint" / "Cache"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "printlint"
    return Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "printlint"


def save_last_check(argv: list[str], output: str) -> None:
    """Keep the text report of the latest ``check`` for ``printlint feedback --last``. Never fails the check."""
    if len(output) > MAX_STORED_OUTPUT_CHARS:
        output = output[:MAX_STORED_OUTPUT_CHARS] + "\n... (cut)\n"
    data = {"version": __version__, "argv": ["printlint", *argv], "output": output}
    try:
        d = cache_dir()
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / (LAST_CHECK_FILE + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, d / LAST_CHECK_FILE)
    except OSError:
        pass


def load_last_check() -> dict[str, Any] | None:
    try:
        data = json.loads((cache_dir() / LAST_CHECK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("output"), str) or not isinstance(data.get("argv"), list):
        return None
    if not all(isinstance(a, str) for a in data["argv"]):
        return None
    return data


def hint_enabled(stream: TextIO, flag_off: bool) -> bool:
    """The feedback hint is for people at a terminal: never when piped or redirected, or when switched off."""
    if flag_off or os.environ.get(HINT_ENV, "").strip() not in ("", "0"):
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


def format_hint() -> str:
    dim = os.environ.get("NO_COLOR") is None and os.environ.get("TERM") != "dumb"
    return f"\x1b[2m{HINT_TEXT}\x1b[0m" if dim else HINT_TEXT


# --- privacy -----------------------------------------------------------------------------------------------------

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# An absolute path: /a/b, ~/a/b, C:\a\b, C:/a/b or \\server\share\b, not preceded by a word character (so ``g/cm^3`` and
# ``height/width`` stay), not the ``//`` of a web URL and not ``+/-`` or a spaced `` / `` in prose. Folder names may hold
# spaces, dots and punctuation (``Jane O'Brien``, ``Smith, John``, ``Prints v1.2 (old)``), so a folder runs to the next
# separator. It may not end in a space, and may not run past a model or text file name followed by a space or
# punctuation, so ``/a/x.stl, score 9/10`` and ``['/a/x.stl', '/b/y.stl']`` keep their prose. Keeps only the last
# component. When unsure it cuts too much, never too little: the user sees every field before submitting.
_FILE_END = r"\.(?:stl|3mf|obj|ply|step|stp|gcode|toml|json|png|jpe?g|txt|log|zip|py|scad|md|csv)(?=[\s,;)\]'\"]|$)"
_DIR = rf"(?:(?!{_FILE_END})[^\n\\/:\"])*[^\s\\/:\"]"
_ABS_PATH_RE = re.compile(
    rf"(?<![\w.~/\\])(?:[A-Za-z]:[\\/]|\\\\|~[\\/]|/(?=[\w~.$@]))(?:{_DIR}[\\/])*([^\s\\/:'\"()\[\],;]*)",
    re.IGNORECASE,
)
_FILE_URI_RE = re.compile(r"\bfile://(?=/|[A-Za-z]:)", re.IGNORECASE)
MIN_IDENTITY_CHARS = 3  # shorter user names ("a", "pi") would rewrite ordinary words in the report


def _identity_words() -> list[str]:
    words: set[str] = set()
    for key in ("USER", "USERNAME", "LOGNAME", "HOSTNAME", "COMPUTERNAME"):
        v = os.environ.get(key)
        if v:
            words.add(v)
    try:
        words.add(Path.home().name)
    except (RuntimeError, OSError):
        pass
    for host in (socket.gethostname(), platform.node()):
        if host:
            words.add(host)
            words.add(host.split(".")[0])
    return sorted((w for w in words if len(w.strip()) >= MIN_IDENTITY_CHARS), key=len, reverse=True)


def _home_variants() -> list[str]:
    try:
        home = str(Path.home())
    except (RuntimeError, OSError):
        return []
    if len(home) <= 1:
        return []
    return sorted({home, home.replace("\\", "/"), home.replace("/", "\\")}, key=len, reverse=True)


def _looks_like_path(arg: str) -> bool:
    return "/" in arg or "\\" in arg or arg.startswith("~")


def _basename(path: str) -> str:
    name = re.split(r"[\\/]", path.rstrip("\\/"))[-1]
    return name or path


@lru_cache(maxsize=1)
def _printlint_flags() -> frozenset[str]:
    """Every ``--option`` of the printlint CLI: kept whole even when a user or computer name is inside (``--max-faces``)."""
    from .cli import build_parser

    parser = build_parser()
    flags = {o for a in parser._actions for o in a.option_strings}
    for action in parser._actions:
        for sub in (getattr(action, "choices", None) or {}).values():
            if isinstance(sub, argparse.ArgumentParser):
                flags.update(o for a in sub._actions for o in a.option_strings)
    return frozenset(f for f in flags if f.startswith("--"))


def _replace_identity(word: re.Pattern[str], repl: str, m: re.Match[str]) -> str:
    token = m.group(0)
    if token.startswith("--"):  # a printlint flag stays; any other ``--name`` is prose (a sign-off) or a file name part
        return token if token in _printlint_flags() else word.sub(repl, token)
    return repl


def scrub_text(text: str, known_paths: list[str] | None = None) -> str:
    """Remove paths and identity from free text: known paths -> file name, home -> ``~``, other absolute paths -> file
    name, then the user name and computer name -> ``<user>`` / ``<computer>``."""
    text = _ANSI_RE.sub("", text)
    for p in sorted(known_paths or [], key=len, reverse=True):
        if _looks_like_path(p):
            try:
                resolved = str(Path(p).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                resolved = ""
            for full in (p, resolved) if len(resolved) > 1 else (p,):
                # Whole paths only: ``/a/x`` must not cut ``/a/x2/b/y.stl`` to ``x2/b/y.stl`` (the regex then skips it).
                text = re.sub(rf"{re.escape(full)}(?![\w\-\\/]|\.[\w\-])", _basename(full).replace("\\", "\\\\"), text)
    for home in _home_variants():
        text = re.sub(re.escape(home), "~", text, flags=re.IGNORECASE)
    text = _FILE_URI_RE.sub("", text)
    text = _ABS_PATH_RE.sub(lambda m: m.group(1) or m.group(0)[:1], text)
    host_words = {socket.gethostname(), platform.node()}
    for word in _identity_words():
        repl = "<computer>" if word in host_words or any(word == h.split(".")[0] for h in host_words if h) else "<user>"
        # Only letters and digits join a name, so ``jdoe_bracket v2.stl`` and ``lxso1_scan (1).stl`` are caught; real
        # printlint flags such as ``--max-faces`` or ``--printer`` are kept whole.
        alone = rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])"
        pattern = re.compile(rf"(?<!\S)--[\w-]+(?=[\s=]|$)|{alone}", re.IGNORECASE)
        text = pattern.sub(partial(_replace_identity, re.compile(alone, re.IGNORECASE), repl), text)
    return text


def scrub_command(argv: list[str]) -> str:
    """Show a command with every path argument cut to its file name (``--brief=/a/b.toml`` too)."""
    out: list[str] = []
    for arg in argv:
        if arg.startswith("--") and "=" in arg:
            opt, val = arg.split("=", 1)
            out.append(f"{opt}={_basename(val)}" if _looks_like_path(val) else arg)
        elif _looks_like_path(arg):
            out.append(_basename(arg))
        else:
            out.append(arg)
    if out and _basename(out[0]).lower().removesuffix(".exe") == "printlint":
        out[0] = "printlint"
    cmd = scrub_text(shlex.join(out), [])
    return cmd if len(cmd) <= MAX_COMMAND_CHARS else cmd[: MAX_COMMAND_CHARS - 4] + " ..."


def _same_report(a: str, b: str) -> bool:
    """Equal after dropping the hint and folding to ASCII (a cp1252 pipe on Windows turns ``≈`` into ``?``)."""
    return strip_hint(a).encode("ascii", "replace") == strip_hint(b).encode("ascii", "replace")


def strip_hint(text: str) -> str:
    """Drop ANSI codes and the check report's own feedback hint from captured output."""
    lines = [ln for ln in _ANSI_RE.sub("", text).splitlines() if ln.strip() != HINT_TEXT]
    return "\n".join(lines).strip("\n")


# --- environment -------------------------------------------------------------------------------------------------


def os_description() -> str:
    machine = platform.machine()
    name: str
    if sys.platform == "darwin":
        name = f"macOS {platform.mac_ver()[0] or platform.release()}"
    elif sys.platform == "win32":
        name = f"Windows {platform.release()} ({platform.version()})"
    elif sys.platform.startswith("linux"):
        distro = ""
        try:
            distro = platform.freedesktop_os_release().get("PRETTY_NAME", "")
        except OSError:
            pass
        return f"{distro} (Linux {platform.release()}, {machine})" if distro else f"Linux {platform.release()} {machine}"
    else:
        name = f"{platform.system()} {platform.release()}"
    return f"{name} {machine}".strip()


def environment_text() -> str:
    return f"printlint {__version__}\nOS: {os_description()}\nPython: {platform.python_version()}"


# --- URL ---------------------------------------------------------------------------------------------------------


@dataclass
class FeedbackLink:
    url: str
    kind: str
    title: str
    fields: dict[str, str]
    trimmed_lines: int = 0
    full_output: str = ""


def _url(kind: Kind, title: str, values: dict[str, str]) -> str:
    query = {"template": kind.template, "title": title}
    query.update({k: v for k, v in values.items() if k in kind.fields and v})
    return f"{NEW_ISSUE_URL}?{urllib.parse.urlencode(query, quote_via=urllib.parse.quote)}"


def _trim_note(n: int) -> str:
    return f"... ({n} more line(s) cut to fit the link. Paste the rest below or attach the file printlint saved.)"


def _encoded_len(text: str) -> int:
    return len(urllib.parse.quote(text, safe=""))


def _fit_encoded(text: str, budget: int) -> str:
    """Cut ``text`` so its URL-encoded form fits ``budget`` (CJK and emoji take 9-12 characters each)."""
    if _encoded_len(text) <= budget:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _encoded_len(text[:mid] + " ...") <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + " ..."


# Encoded-length budgets for the short fields, so the output always keeps most of the link (total stays <= 6000).
DESCRIPTION_BUDGET = 1200
TITLE_BUDGET = 400
COMMAND_BUDGET = 900


def build_link(kind_key: str, description: str = "", command: str = "", output: str = "") -> FeedbackLink:
    """Build the pre-filled issue URL. ``command`` and ``output`` must already be scrubbed; this only fits them."""
    kind = KINDS[kind_key]
    description = _fit_encoded(" ".join(description.split())[:300], DESCRIPTION_BUDGET)
    command = _fit_encoded(command, COMMAND_BUDGET)
    title = _fit_encoded(f"{kind.title}: {description[:80]}" if description else kind.title, TITLE_BUDGET)
    values = {"description": description, "command": command, "output": output, "environment": environment_text()}
    url = _url(kind, title, values)
    if len(url) <= MAX_URL_CHARS or not output or "output" not in kind.fields:
        return FeedbackLink(url, kind.key, title, {k: v for k, v in values.items() if k in kind.fields and v})

    lines = output.splitlines()
    last = lines[-1] if len(lines) > 1 else ""
    head = lines[:-1] if last else lines

    def fitted(n: int) -> str:
        kept = head[:n]
        cut = len(head) - n
        return "\n".join([*kept, _trim_note(cut), *([last] if last else [])])

    lo, hi = 0, len(head)
    while lo < hi:  # largest n whose URL fits
        mid = (lo + hi + 1) // 2
        if len(_url(kind, title, {**values, "output": fitted(mid)})) <= MAX_URL_CHARS:
            lo = mid
        else:
            hi = mid - 1
    trimmed = fitted(lo)
    if len(_url(kind, title, {**values, "output": trimmed})) > MAX_URL_CHARS:  # one huge line: cut characters
        trimmed = _trim_note(len(lines))
    values["output"] = trimmed
    link = FeedbackLink(_url(kind, title, values), kind.key, title, {k: v for k, v in values.items() if k in kind.fields and v})
    link.trimmed_lines = len(head) - lo if trimmed != _trim_note(len(lines)) else len(lines)
    link.full_output = output
    return link


# --- side effects (patched in tests) -----------------------------------------------------------------------------


def can_open_browser() -> bool:
    """False on a Linux/BSD box without a desktop session (ssh, containers), where webbrowser would fall back to a
    text browser inside this terminal."""
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def open_browser(url: str) -> bool:
    if not can_open_browser():
        return False
    try:
        return bool(webbrowser.open(url, new=2))
    except (webbrowser.Error, OSError):
        return False


def copy_to_clipboard(text: str) -> bool:
    """Best effort with the OS tool (clip, pbcopy, wl-copy, xclip, xsel); no network, no new dependency."""
    if sys.platform == "win32":
        cmds: list[tuple[list[str], bytes]] = [(["clip"], ("\ufeff" + text).encode("utf-16-le"))]
    elif sys.platform == "darwin":
        cmds = [(["pbcopy"], text.encode("utf-8"))]
    else:
        data = text.encode("utf-8")
        cmds = [(["wl-copy"], data), (["xclip", "-selection", "clipboard"], data), (["xsel", "--clipboard", "--input"], data)]
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return False
    for cmd, data in cmds:
        if shutil.which(cmd[0]) is None:
            continue
        try:
            proc = subprocess.run(cmd, input=data, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            return True
    return False


_TTY_NAMES = ("/dev/tty", "CONIN$", "CONOUT$")


def _prompt_streams() -> tuple[TextIO, TextIO] | None:
    """Where to ask questions: stdin if it is a terminal, else the terminal itself (stdin may be a pipe), else None."""
    if sys.stdin is not None and sys.stdin.isatty():
        return sys.stdin, sys.stdout
    try:
        if sys.platform == "win32":
            return open("CONIN$", encoding="utf-8"), open("CONOUT$", "w", encoding="utf-8")  # noqa: SIM115
        tty = open("/dev/tty", "r+", encoding="utf-8")  # noqa: SIM115
        return tty, tty
    except OSError:
        return None


STDIN_NOTICE_SECONDS = 3.0


def _stdin_notice() -> None:
    print(
        "Waiting for the text piped into printlint feedback. If a check is still running, let it finish. "
        "If nothing is piped in, press Ctrl+C to stop.",
        file=sys.stderr,
    )
    sys.stderr.flush()


def _read_stdin() -> str:
    stream = sys.stdin
    if stream is None:
        return ""
    try:
        if stream.isatty():
            return ""
        buf = getattr(stream, "buffer", None)
        # An open pipe that never ends (an ssh session without a terminal, a wrapper's inherited stdin) would wait here
        # in silence: say what is happening and how to stop it.
        notice = threading.Timer(STDIN_NOTICE_SECONDS, _stdin_notice)
        notice.daemon = True
        notice.start()
        try:
            raw = buf.read(MAX_STDIN_BYTES) if buf is not None else stream.read(MAX_STDIN_BYTES).encode("utf-8", "replace")
        finally:
            notice.cancel()
    except (OSError, ValueError):
        return ""
    try:
        return str(raw.decode("utf-8"))
    except UnicodeDecodeError:
        import locale

        return str(raw.decode(locale.getpreferredencoding(False) or "utf-8", errors="replace"))


# --- command -----------------------------------------------------------------------------------------------------


def _ask(streams: tuple[TextIO, TextIO], prompt: str) -> str:
    inp, out = streams
    out.write(prompt)
    out.flush()
    line = inp.readline()
    if not line:
        raise EOFError
    return line.strip()


def _ask_kind(streams: tuple[TextIO, TextIO]) -> str:
    keys = list(KINDS)
    menu = "What kind of feedback?\n" + "".join(f"  {i}) {KINDS[k].menu}\n" for i, k in enumerate(keys, 1))
    streams[1].write(menu)
    while True:
        ans = _ask(streams, f"Type 1-{len(keys)} and press Enter [1]: ").lower()
        if not ans:
            return keys[0]
        if ans.isdigit() and 1 <= int(ans) <= len(keys):
            return keys[int(ans) - 1]
        if ans in KINDS:
            return ans


def run(kind: str | None, message: str | None, last: bool, no_open: bool, out: TextIO) -> int:
    """``printlint feedback``. Returns the process exit code."""
    command, output, known_paths = "", "", []
    try:
        piped = "" if last or kind == "idea" else _read_stdin()
    except KeyboardInterrupt:
        print("\nCancelled. Nothing was sent.", file=out)
        return 1
    cached = load_last_check()
    if last:
        if cached is None:
            print(
                "No saved check yet. Run a check first, for example `printlint check part.stl --printer a1`,\n"
                "then run `printlint feedback --last`. Or pipe it: `printlint check part.stl | printlint feedback`.",
                file=sys.stderr,
            )
            return 2
        output, known_paths = cached["output"], cached["argv"]
    elif piped.strip():
        output = piped
        # `printlint check ... | printlint feedback`: check saved the same report, so its command is known too.
        if cached is not None and _same_report(cached["output"], piped):
            output, known_paths = cached["output"], cached["argv"]
    streams = _prompt_streams() if (kind is None or message is None) else None
    try:
        if kind is None:
            kind = _ask_kind(streams) if streams else "confusing"
        if not output and kind != "idea" and streams and cached is not None and not piped.strip():
            shown = scrub_command(cached["argv"])
            ans = _ask(streams, f"Include your last check ({shown}) and its output? [Y/n]: ").lower()
            if ans in ("", "y", "yes"):
                output, known_paths = cached["output"], cached["argv"]
        if message is None:
            message = _ask(streams, "In one line, what happened or what would help? (Enter to skip): ") if streams else ""
    except EOFError:  # Ctrl+D at a prompt: keep what was answered, default the rest
        kind = kind or "confusing"
        message = message or ""
    except KeyboardInterrupt:
        print("\nCancelled. Nothing was sent.", file=out)
        return 1
    finally:
        for s in {id(s): s for s in streams or ()}.values():
            if getattr(s, "name", None) in _TTY_NAMES:  # only the terminal handles opened here
                s.close()
    assert kind is not None
    if known_paths:
        command = scrub_command(known_paths)
    output = scrub_text(strip_hint(output), known_paths)
    link = build_link(kind, scrub_text(message or "", known_paths), command, output)

    print(PRIVACY_NOTE, file=out)
    parts = [f"printlint {__version__}", os_description(), f"Python {platform.python_version()}"]
    if command:
        parts.append(f"the command `{command}`")
    if output:
        parts.append(f"{len(output.splitlines())} line(s) of output")
    print(f"The issue will include: {', '.join(parts)}.", file=out)
    if link.trimmed_lines:
        saved = cache_dir() / FULL_OUTPUT_FILE
        try:
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_text(link.full_output + "\n", encoding="utf-8")
            saved_s = str(saved)
        except OSError:
            saved_s = ""
        copied = copy_to_clipboard(link.full_output)
        msg = f"The output is too long for a link, so {link.trimmed_lines} line(s) were cut."
        if copied:
            msg += " The full output is on your clipboard: paste it into the issue."
        if saved_s:
            msg += f" It is also saved here, to drag into the issue: {saved_s}"
        print(msg, file=out)
    if not no_open and open_browser(link.url):
        print("Opened the issue page in your browser. If nothing appeared, run with --no-open and copy the link.", file=out)
    else:
        if not no_open:
            print("Could not open a browser here. Open this link on any computer:", file=out)
        else:
            print("Open this link to send it:", file=out)
        print(link.url, file=out)
    return 0
