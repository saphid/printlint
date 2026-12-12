"""``printlint feedback``: turn "this confused me / this looks wrong" into a pre-filled GitHub issue link.

Building a link is local. Opening it sends the previewed fields to GitHub. Only the user can post the issue.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import re
import shlex
import socket
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import lru_cache, partial
from pathlib import Path
from typing import TextIO

from ._version import __version__
from .plain import _SAFE_ARG_WIN

REPO_URL = "https://github.com/saphid/printlint"
NEW_ISSUE_URL = f"{REPO_URL}/issues/new"
ISSUE_FORMS_URL = f"{NEW_ISSUE_URL}/choose"
# GitHub answers 500 once a signed-out user's /issues/new URL passes ~6,900 characters (the login redirect carries it);
# stay well below that.
MAX_URL_CHARS = 6000
MAX_COMMAND_CHARS = 500
MAX_STORED_OUTPUT_CHARS = MAX_URL_CHARS
MAX_CACHE_AGE = 24 * 60 * 60
PIPE_MATCH_SECONDS = 60
MAX_STDIN_BYTES = 1_000_000
LAST_CHECK_FILE = "last-check.json"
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
    "Opening the link sends these fields to GitHub, even before sign-in.\n"
    "Only clicking Create on GitHub posts a public issue. You can edit the form there.\n"
    "printlint shortens paths and removes detected user and computer names. Check for private details before opening.\n"
    "Your model file is not uploaded. You can drag it into the issue if you choose."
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


@dataclass(frozen=True)
class SavedCheck:
    command: str
    output: str
    digest: str
    created: float
    version: str = __version__


def _digest(text: str, stream: TextIO) -> str:
    """Bind matching to the same pipe on Linux, where both ends share a stable inode."""
    digest = hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8", "replace"))
    if sys.platform.startswith("linux"):
        try:
            info = os.fstat(stream.fileno())
        except (AttributeError, OSError, ValueError):
            return digest.hexdigest()
        if stat.S_ISFIFO(info.st_mode):
            digest.update(f":{info.st_dev}:{info.st_ino}".encode())
    return digest.hexdigest()


def clear_last_check() -> None:
    try:
        (cache_dir() / LAST_CHECK_FILE).unlink(missing_ok=True)
    except (OSError, RuntimeError):
        pass


def save_last_check(argv: list[str], output: str) -> None:
    """Store only a bounded, scrubbed report and command, never the argument list or raw report."""
    try:
        paths = [arg.partition("=")[2] if arg.startswith("--") else arg for arg in argv]
        clean = scrub_text(strip_hint(output), paths)
        excerpt, _ = _fit_report(clean, lambda text: len(text) <= MAX_STORED_OUTPUT_CHARS)
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        printed = output.encode(encoding, "replace").decode(encoding, "replace")
        data = SavedCheck(scrub_command(["printlint", *argv]), excerpt, _digest(printed, sys.stdout), time.time())
        directory = cache_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False)
        try:
            with temp:
                json.dump(asdict(data), temp)
            os.replace(temp.name, directory / LAST_CHECK_FILE)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    except (OSError, RuntimeError, ValueError):
        pass


def load_last_check(max_age: int = MAX_CACHE_AGE) -> SavedCheck | None:
    try:
        with (cache_dir() / LAST_CHECK_FILE).open("rb") as source:
            data = json.loads(source.read(100_000))
        if not isinstance(data, dict) or data.get("version") != __version__:
            return None
        check = SavedCheck(**data)
        if not isinstance(check.created, float) or not 0 <= time.time() - check.created <= max_age:
            return None
        if not all(isinstance(value, str) for value in (check.output, check.command, check.digest)):
            return None
        if len(check.output) <= MAX_STORED_OUTPUT_CHARS and len(check.command) <= MAX_COMMAND_CHARS:
            command, paths = scrub_external_command(check.command)
            return SavedCheck(command, scrub_text(check.output, paths), check.digest, check.created)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    return None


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
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_ORIENT = re.compile(r"printlint orient ")
_REPORT_FIELD = re.compile(r'(?P<field>"fix"\s*:\s*)(?=")|printlint orient ')
_WINDOWS_ROOT = re.compile(r'(?:--[\w-]+=)?"?(?:[A-Za-z]:\\|\\\\)')
_POWERSHELL_LITERAL = re.compile(r"(--[\w-]+=)?'((?:[^']|'')+)'([).,;]*)")
_PATH_ROOT = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|~[\\/]|/)")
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


def _windows_separators(text: str, start: int) -> bool:
    """Preserve drive and UNC roots and bare relative paths emitted by the Windows renderer."""
    if _WINDOWS_ROOT.match(text, start):
        return True
    bare = _SAFE_ARG_WIN.match(text, start)
    return bool(bare and "/" not in bare[0] and "\\" in bare[0].rstrip("\\"))


def _command_words(text: str, stream: io.StringIO, start: int) -> tuple[list[tuple[str, str]], int]:
    """Pair each logical argument with its spelling, up to the first unquoted newline."""
    stream.seek(start)
    lexer = shlex.shlex(stream, posix=True)
    lexer.commenters = ""
    lexer.whitespace_split = True
    words: list[tuple[str, str]] = []
    while start < len(text) and text[start] not in "\r\n":
        if text[start] in " \t":
            start += 1
            continue
        lexer.escape = "" if _windows_separators(text, start) else "\\"
        value = lexer.get_token()
        if value is None or value.startswith("<redacted>"):
            raise ValueError("incomplete command")
        end = stream.tell()
        if text[end - 1] in lexer.whitespace:
            end -= 1
        token = text[start:end]
        if "\\" in token and "''" in token and (literal := _POWERSHELL_LITERAL.fullmatch(token)):
            value = (literal[1] or "") + literal[2].replace("''", "'") + literal[3]
        if "\\" in token and not _looks_like_path(value) and any(_SAFE_ARG_WIN.match(part) for part in token.split("\\")[1:]):
            raise ValueError("ambiguous path separators")
        words.append((value, token))
        start = end
    return words, start


def _remedy_word(value: str, token: str) -> str:
    if value.startswith("--") and "=" in value:
        flag, _, path = value.partition("=")
        return flag + "=" + shlex.quote(_basename(path))
    quoted = token.rstrip(").,;")
    suffix = token[len(quoted):]
    name = _basename(value.removesuffix(suffix))
    if len(quoted) >= 2 and quoted[0] in "'\"" and quoted[-1] == quoted[0] and quoted[0] not in name:
        return quoted[0] + name + quoted[0] + suffix
    return shlex.quote(name) + suffix


def _scrub_remedies(text: str, *, decoded: bool = False) -> str:
    """Decode JSON fix fields (including standalone lines) before reading their commands."""
    if "printlint orient " not in text:
        return text
    pattern = _ORIENT if decoded else _REPORT_FIELD
    stream = io.StringIO(text)
    chunks: list[str] = []
    start = 0
    while match := pattern.search(text, start):
        chunks.append(text[start:match.end()])
        try:
            if match.lastgroup == "field":
                fix, start = json.JSONDecoder().raw_decode(text, match.end())
                chunks.append(json.dumps(_scrub_remedies(fix, decoded=True)))
            else:
                words, start = _command_words(text, stream, match.end())
                _restore_pasted_target(words, 0)
                chunks.append(" ".join(_remedy_word(*word) for word in words))
        except ValueError:
            return "".join(chunks) + "<redacted>"
    return "".join(chunks) + text[start:]


@lru_cache(maxsize=1)
def _printlint_flags() -> dict[str, bool]:
    """Map CLI flags to whether they consume a value."""
    from .cli import build_parser

    parser = build_parser()
    actions = list(parser._actions)
    for action in parser._actions:
        for sub in (getattr(action, "choices", None) or {}).values():
            if isinstance(sub, argparse.ArgumentParser):
                actions.extend(sub._actions)
    return {flag: action.nargs != 0 for action in actions for flag in action.option_strings}


def _replace_identity(word: re.Pattern[str], repl: str, m: re.Match[str]) -> str:
    token = m.group(0)
    if token.startswith("--"):  # a printlint flag stays; any other ``--name`` is prose (a sign-off) or a file name part
        return token if token in _printlint_flags() else word.sub(repl, token)
    return repl


def scrub_text(text: str, known_paths: list[str] | None = None) -> str:
    """Remove paths and identity from free text: known paths -> file name, home -> ``~``, other absolute paths -> file
    name, then the user name and computer name -> ``<user>`` / ``<computer>``."""
    text = _CONTROL_RE.sub("", _ANSI_RE.sub("", text))
    text = _scrub_remedies(text)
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


def _restore_pasted_target(words: list[tuple[str, str]], index: int) -> None:
    """Only join extra positional words when they form one pasted absolute target."""
    targets: list[int] = []
    flags = _printlint_flags()
    while index < len(words):
        flag, equals, _ = words[index][0].partition("=")
        if flag == "--":
            targets.extend(range(index + 1, len(words)))
            break
        if flag in flags:
            if flags[flag] and not equals:
                index += 1
                if index == len(words) or words[index][0].partition("=")[0] in flags:
                    raise ValueError("missing option value")
        elif flag.startswith("-"):
            raise ValueError("unknown option")
        else:
            targets.append(index)
        index += 1
    if len(targets) > 1:
        first, last = targets[0], targets[-1]
        if last - first + 1 != len(targets) or not _PATH_ROOT.match(words[first][1]):
            raise ValueError("ambiguous target")
        if any(_PATH_ROOT.match(words[pos][0]) for pos in targets[1:]):
            raise ValueError("ambiguous target")
        path = " ".join(value for value, _ in words[first:last + 1])
        words[first:last + 1] = [(path, path)]


def scrub_external_command(raw: str) -> tuple[str, list[str]]:
    """Return a basename-only command and the original paths to remove from other fields."""
    raw = raw.strip()
    try:
        words, end = _command_words(raw, io.StringIO(raw), 0)
        if len(words) >= 2 and words[1][0] in {"check", "inspect", "render", "orient"}:
            _restore_pasted_target(words, 2)
    except ValueError:
        return "<redacted>", []
    if end != len(raw):
        return "<redacted>", []
    args = [value for value, _ in words]
    paths = [arg.partition("=")[2] if arg.startswith("--") else arg for arg in args]
    return scrub_command(args), paths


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


def _url(kind: Kind, title: str, values: dict[str, str]) -> str:
    query = {"template": kind.template, "title": title}
    query.update({k: v for k, v in values.items() if k in kind.fields and v})
    return f"{NEW_ISSUE_URL}?{urllib.parse.urlencode(query, quote_via=urllib.parse.quote)}"


def _trim_note(n: int) -> str:
    return f"... ({n} more line(s) cut to fit the link.)"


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
    environment = _fit_encoded(scrub_text(environment_text()), 900)
    values = {"description": description, "command": command, "output": output, "environment": environment}
    fields = {key: value for key, value in values.items() if key in kind.fields and value}
    cut = 0
    if "output" in fields:
        fields["output"], cut = _fit_report(output, lambda text: len(_url(kind, title, {**fields, "output": text})) <= MAX_URL_CHARS)
    return FeedbackLink(_url(kind, title, fields), kind.key, title, fields, cut)


def _fit_report(output: str, fits: Callable[[str], bool]) -> tuple[str, int]:
    """Keep the leading findings and the summary, whether it comes first or last."""
    if fits(output):
        return output, 0

    lines = output.splitlines()
    last = lines[-1] if len(lines) > 1 and lines[-1].startswith(("PASS", "FAIL")) else ""
    if last and not fits(f"{_trim_note(len(lines))}\n{last}"):
        last = ""
    head = lines[:-1] if last else lines

    def fitted(n: int) -> str:
        kept = head[:n]
        cut = len(head) - n
        return "\n".join([*kept, _trim_note(cut), *([last] if last else [])])

    lo, hi = 0, len(head)
    while lo < hi:  # largest n whose URL fits
        mid = (lo + hi + 1) // 2
        if fits(fitted(mid)):
            lo = mid
        else:
            hi = mid - 1
    return fitted(lo), len(head) - lo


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


def _prompt_streams() -> tuple[TextIO, TextIO] | None:
    if sys.stdin is not None and sys.stdin.isatty() and sys.stdout.isatty():
        return sys.stdin, sys.stdout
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
        if len(ans) == 1 and ans.isdecimal() and 1 <= int(ans) <= len(keys):
            return keys[int(ans) - 1]
        if ans in KINDS:
            return ans


def _report(last: bool, streams: tuple[TextIO, TextIO] | None) -> tuple[str, str]:
    piped = "" if last else _read_stdin()
    if piped.strip():
        cached = load_last_check(PIPE_MATCH_SECONDS)
        if cached and cached.digest == _digest(piped, sys.stdin):
            if len(piped) <= MAX_STORED_OUTPUT_CHARS:
                return cached.command, cached.output
            return cached.command, strip_hint(piped)
        return "", strip_hint(piped)
    if last or streams:
        cached = load_last_check()
        if not cached and last:
            raise ValueError("No saved check from the past 24 hours. Run `printlint check part.stl` first or pipe a check into feedback.")
        if cached:
            prompt = f"Include your last check ({cached.command}) and its output? [y/N]: "
            if last or (streams and _ask(streams, prompt).lower() in ("y", "yes")):
                return cached.command, cached.output
    return "", ""


def _preview(link: FeedbackLink, out: TextIO) -> None:
    print("GitHub issue preview (local):", file=out)
    print(f"Title: {link.title}", file=out)
    for key, value in link.fields.items():
        print(f"{key.capitalize()}: {value}", file=out)
    if link.trimmed_lines:
        print("Long report: review and paste any missing details yourself, or pipe the check again with --save-output FILE.", file=out)
    print(PRIVACY_NOTE, file=out, flush=True)


def run(kind: str | None, message: str | None, last: bool, no_open: bool, out: TextIO, save_output: str | None = None) -> int:
    """Build a local draft. Only an explicit yes after the preview can launch a browser."""
    try:
        streams = None if no_open else _prompt_streams()
        kind = kind or (_ask_kind(streams) if streams else "confusing")
        try:
            command, output = ("", "") if kind == "idea" else _report(last, streams)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        if message is None and streams:
            message = _ask(streams, "In one line, what happened or what would help? (Enter to skip): ")
        output = scrub_text(output)
        link = build_link(kind, scrub_text(message or ""), scrub_text(command), output)
        _preview(link, out)
        if save_output:
            if not output:
                print("No report to save. Pipe a check into feedback or use --last.", file=sys.stderr)
                return 2
            try:
                with open(save_output, "x", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as target:
                    target.write(output + "\n")
            except OSError as exc:
                print(f"Could not save the report: {exc}", file=sys.stderr)
                return 2
            print("Saved the scrubbed report locally. Review it before attaching it yourself.", file=out)
        if streams:
            if _ask(streams, "Send these fields to GitHub by opening the link in your browser? [y/N]: ").lower() not in ("y", "yes"):
                print("Cancelled. Nothing was sent.", file=out)
                return 0
            if open_browser(link.url):
                print("Opened the issue page in your browser. Nothing was posted.", file=out)
                return 0
            print("Could not open a browser here.", file=out)
        print("Open this link only if you want to send the preview to GitHub:", file=out)
        print(link.url, file=out)
        return 0
    except (EOFError, KeyboardInterrupt) as exc:
        print("\nCancelled. Nothing was sent.", file=out)
        return int(isinstance(exc, KeyboardInterrupt))
