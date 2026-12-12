"""`printlint feedback`: pre-filled issue links, privacy scrubbing, URL limits, the check hint and the MCP tool."""

from __future__ import annotations

import io
import json
import ntpath
import os
import re
import shlex
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import Any

import pytest
import trimesh

from printlint import feedback, plain
from printlint.cli import main
from printlint.mcp_server import TOOLS, handle_message

ROOT = Path(__file__).resolve().parents[1]
FORMS = ROOT / ".github" / "ISSUE_TEMPLATE"
OWL = ROOT / "tests" / "fixtures" / "blocky_owl" / "blocky_primitive_owl.stl"
_REAL_READ_STDIN = feedback._read_stdin


def _query(url: str) -> dict[str, str]:
    assert url.startswith(feedback.NEW_ISSUE_URL + "?"), url
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query, keep_blank_values=True).items()}


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """No prompts, browser or clipboard from tests; record what would have been opened."""
    opened: list[str] = []
    monkeypatch.setattr(feedback, "_prompt_streams", lambda: None)
    monkeypatch.setattr(feedback, "open_browser", lambda url: opened.append(url) or True)
    monkeypatch.setattr(feedback, "_read_stdin", lambda: "")
    return opened


def _form(name: str) -> tuple[list[str], set[str]]:
    """Labels and field ids of an issue form (a regex read of the small YAML subset the forms use)."""
    text = (FORMS / name).read_text(encoding="utf-8")
    labels = re.search(r"^labels:\s*\[(.*)\]\s*$", text, re.M)
    assert labels, name
    return [s.strip().strip('"') for s in labels.group(1).split(",")], set(re.findall(r"^\s+id:\s*(\S+)\s*$", text, re.M))


@pytest.mark.parametrize("kind", list(feedback.KINDS))
def test_every_kind_targets_a_form_with_its_labels_and_fields(kind: str):
    k = feedback.KINDS[kind]
    labels, ids = _form(k.template)
    assert labels == ["feedback", k.label]
    assert set(k.fields) <= ids, f"{k.template} lacks {set(k.fields) - ids}"
    q = _query(feedback.build_link(kind, "it said P008", "printlint check a.stl", "FAIL x\nPASS").url)
    assert q["template"] == k.template
    assert set(q) - {"template", "title"} <= ids, "every pre-filled field must exist in the form"


def test_old_markdown_template_is_kept():
    assert (FORMS / "print-lesson.md").is_file()


def test_scrub_removes_home_paths_user_and_computer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("USER", "jdoe")
    monkeypatch.setenv("USERNAME", "jdoe")
    monkeypatch.setattr(feedback.socket, "gethostname", lambda: "jdoes-laptop.local")
    monkeypatch.setattr(feedback.platform, "node", lambda: "jdoes-laptop.local")
    home = str(Path.home())
    text = (
        f"config error: {home}/Secret Project/part.stl not found\n"
        "error: C:\\Users\\jdoe\\Desktop\\owl.stl, /mnt/data/jdoe/x/thing.3mf, \\\\nas\\share\\y.stl\n"
        "built on jdoes-laptop by jdoe; density 1.24 g/cm^3, height/width=2.6, see https://example.com/a/b\n"
    )
    out = feedback.scrub_text(text)
    for leak in (home, "Secret", "Desktop", "jdoe", "jdoes-laptop", "/mnt/data", "nas", "share"):
        assert leak not in out, (leak, out)
    for kept in ("part.stl", "owl.stl", "thing.3mf", "y.stl", "g/cm^3", "height/width=2.6", "<user>", "<computer>", "https://example.com/a/b"):
        assert kept in out, (kept, out)


def test_scrub_command_cuts_every_path_to_its_file_name():
    argv = ["/home/jdoe/.local/bin/printlint", "check", "/home/jdoe/My Parts/owl.stl", "--brief=/srv/x/brief.toml", "--profile", "C:\\p\\a.toml", "--printer", "a1"]
    assert feedback.scrub_command(argv) == "printlint check owl.stl --brief=brief.toml --profile a.toml --printer a1"


def test_known_paths_with_spaces_are_cut_in_output():
    p = "/tmp/Jane Smith files/owl part.stl"
    assert feedback.scrub_text(f"config error: {p}: bad mesh", [p]) == "config error: owl part.stl: bad mesh"


def test_long_output_is_trimmed_under_the_url_limit_and_keeps_the_summary():
    lines = [f"WARN P00{i % 9} part.stl: something long happened here with words and numbers {i} (limit 1.0)" for i in range(400)]
    output = "\n".join([*lines, "FAIL  score 1.0/10  (1/11 checks)"])
    link = feedback.build_link("wrong", "too many", "printlint check part.stl", output)
    assert len(link.url) <= feedback.MAX_URL_CHARS
    assert link.trimmed_lines > 0
    got = _query(link.url)["output"]
    assert got.splitlines()[-1] == "FAIL  score 1.0/10  (1/11 checks)"
    assert f"{link.trimmed_lines} more line(s) cut" in got
    assert got.startswith(lines[0])


def test_one_giant_line_still_fits():
    link = feedback.build_link("confusing", "", "", "x" * 50_000)
    assert len(link.url) <= feedback.MAX_URL_CHARS and link.trimmed_lines == 1


def test_short_output_is_not_trimmed_and_environment_is_filled():
    link = feedback.build_link("confusing", "what is P008?", "printlint check a.stl", "WARN P008 a.stl: x\nFAIL  score 9/10")
    q = _query(link.url)
    assert link.trimmed_lines == 0
    assert q["title"] == "Confusing output: what is P008?"
    assert q["description"] == "what is P008?"
    assert q["output"] == "WARN P008 a.stl: x\nFAIL  score 9/10"
    env = q["environment"]
    assert env.startswith(f"printlint {feedback.__version__}\nOS: ") and "Python: " in env


def test_idea_link_carries_no_command_or_output():
    q = _query(feedback.build_link("idea", "support the Bambu H2D", "printlint check a.stl", "FAIL x").url)
    assert "command" not in q and "output" not in q


def _check_owl(capsys: pytest.CaptureFixture[str], *extra: str) -> str:
    assert main(["check", str(OWL), "--printer", "a1", *extra]) == 1
    return capsys.readouterr().out


def _expected_report(report: str, model: Path = OWL) -> str:
    return report.strip().replace(str(model.parent) + os.sep, "")


def test_check_saves_last_report_and_feedback_last_uses_it(capsys: pytest.CaptureFixture[str], _no_side_effects: list[str]):
    report = _check_owl(capsys)
    saved = json.loads((feedback.cache_dir() / feedback.LAST_CHECK_FILE).read_text(encoding="utf-8"))
    assert saved["output"] == _expected_report(report) and "argv" not in saved
    assert str(OWL.parent) not in str(saved)

    assert main(["feedback", "--last", "--kind", "confusing", "-m", "P008 means what?"]) == 0
    out = capsys.readouterr().out
    assert "Your model file is not uploaded" in out and not _no_side_effects
    q = _query(out.strip().splitlines()[-1])
    assert q["command"] == "printlint check blocky_primitive_owl.stl --printer a1"
    assert q["output"] == _expected_report(report)
    assert str(OWL.parent) not in out


def test_json_check_saves_nothing_and_prints_no_hint(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
    feedback.save_last_check(["check", "old.stl"], "old report")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    out = _check_owl(capsys, "--json")
    json.loads(out)
    assert feedback.HINT_TEXT not in out
    assert not (feedback.cache_dir() / feedback.LAST_CHECK_FILE).exists()


def test_feedback_last_without_a_saved_check_explains(capsys: pytest.CaptureFixture[str]):
    assert main(["feedback", "--last", "--kind", "wrong", "-m", "x"]) == 2
    assert "No saved check" in capsys.readouterr().err


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_hint_only_on_a_terminal_and_can_be_switched_off(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    assert feedback.HINT_TEXT not in _check_owl(capsys)  # captured stdout is not a terminal

    monkeypatch.setenv("NO_COLOR", "1")
    tty = _Tty()
    monkeypatch.setattr(sys, "stdout", tty)
    assert main(["check", str(OWL), "--printer", "a1"]) == 1
    assert tty.getvalue().splitlines()[-1] == feedback.HINT_TEXT

    for extra, env in ((["--no-feedback-hint"], None), ([], "1")):
        if env:
            monkeypatch.setenv(feedback.HINT_ENV, env)
        tty = _Tty()
        monkeypatch.setattr(sys, "stdout", tty)
        assert main(["check", str(OWL), "--printer", "a1", *extra]) == 1
        assert feedback.HINT_TEXT not in tty.getvalue()


def test_hint_is_dim_unless_no_color(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    assert feedback.format_hint() == f"\x1b[2m{feedback.HINT_TEXT}\x1b[0m"
    monkeypatch.setenv("NO_COLOR", "")
    assert feedback.format_hint() == feedback.HINT_TEXT


def test_hint_needs_a_problem(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A clean PASS gets no hint even at a terminal."""
    import trimesh

    cube = tmp_path / "cube.stl"
    trimesh.creation.box(extents=(20, 20, 20)).apply_translation((0, 0, 10)).export(cube)
    tty = _Tty()
    monkeypatch.setattr(sys, "stdout", tty)
    assert main(["check", str(cube), "--printer", "a1"]) == 0
    assert "PASS" in tty.getvalue() and feedback.HINT_TEXT not in tty.getvalue()


def test_piped_report_is_used_and_matched_to_the_saved_command(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, _no_side_effects: list[str]
):
    report = _check_owl(capsys)
    monkeypatch.setattr(feedback, "_read_stdin", lambda: report.replace("\n", "\r\n"))
    assert main(["feedback", "--kind", "wrong", "-m", "P003 is a false alarm", "--no-open"]) == 0
    out = capsys.readouterr().out
    assert not _no_side_effects, "--no-open must not open a browser"
    url = out.strip().splitlines()[-1]
    q = _query(url)
    assert q["template"] == "wrong-result.yml"
    assert q["command"] == "printlint check blocky_primitive_owl.stl --printer a1"
    assert q["output"] == _expected_report(report)


def test_piped_text_from_elsewhere_has_no_command(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, _no_side_effects: list[str]):
    monkeypatch.setattr(feedback, "_read_stdin", lambda: "config error: /home/someone/parts/x.stl: no such file\n")
    assert main(["feedback", "--kind", "install", "-m", "x"]) == 0
    assert not _no_side_effects
    q = _query(capsys.readouterr().out.strip().splitlines()[-1])
    assert "command" not in q and q["output"] == "config error: x.stl: no such file"


def test_no_browser_prints_the_link(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feedback, "_prompt_streams", lambda: (io.StringIO("yes\n"), sys.stdout))
    monkeypatch.setattr(feedback, "open_browser", lambda url: False)
    assert main(["feedback", "--kind", "idea", "-m", "more printers"]) == 0
    out = capsys.readouterr().out
    assert "Could not open a browser" in out
    assert _query(out.strip().splitlines()[-1])["template"] == "idea.yml"


def test_headless_linux_does_not_try_a_browser(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feedback.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert not feedback.can_open_browser()
    monkeypatch.setenv("DISPLAY", ":0")
    assert feedback.can_open_browser()


@pytest.mark.parametrize("options", [[], ["--no-open"]])
def test_overflow_never_opens_writes_or_copies_by_default(
    options: list[str],
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, _no_side_effects: list[str]
):
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected external command"))
    big = "\n".join(f"WARN P005 part.stl: overhang number {i} with a fairly long explanation" for i in range(500))
    monkeypatch.setattr(feedback, "_read_stdin", lambda: big)
    assert main(["feedback", "--kind", "wrong", "-m", "x", *options]) == 0
    out = capsys.readouterr().out
    url = out.strip().splitlines()[-1]
    assert len(url) <= feedback.MAX_URL_CHARS and "cut to fit" in _query(url)["output"]
    assert "--save-output" in out and "number 499" not in out
    assert _mcp({"kind": "wrong", "output": big})["structuredContent"]["trimmed_lines"] > 0
    assert not _no_side_effects and not list(feedback.cache_dir().iterdir())


def test_explicit_export_scrubs_full_pipe_and_never_overwrites(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    destination = tmp_path / "report.txt"
    report = "FAIL P005 /srv/Private Prints/part.stl: issue\n" * 500 + "Done"
    monkeypatch.setattr(feedback, "_read_stdin", lambda: report)
    args = ["feedback", "--no-open", "--save-output", str(destination)]
    assert main(args) == 0
    assert destination.read_text(encoding="utf-8") == report.replace("/srv/Private Prints/", "") + "\n"
    monkeypatch.setattr(feedback, "_read_stdin", lambda: "another report")
    assert main(args) == 2 and destination.read_text(encoding="utf-8").endswith("Done\n")


def test_prompts_ask_kind_message_and_offer_the_last_check(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, _no_side_effects: list[str]
):
    report = _check_owl(capsys)
    answers = io.StringIO("9\n2\nyes\nThe overhang is supported by the stem\ny\n")
    shown = io.StringIO()
    monkeypatch.setattr(feedback, "_prompt_streams", lambda: (answers, shown))
    assert main(["feedback"]) == 0
    asked = shown.getvalue()
    assert "What kind of feedback?" in asked and "Include your last check (printlint check blocky_primitive_owl.stl --printer a1)" in asked
    q = _query(_no_side_effects[-1])
    assert q["template"] == "wrong-result.yml"
    assert q["description"] == "The overhang is supported by the stem"
    assert q["output"] == _expected_report(report)


@pytest.mark.parametrize("answer", ["", "\n", "n\n", "maybe\n"])
def test_browser_needs_explicit_yes_even_with_flags(answer: str, monkeypatch: pytest.MonkeyPatch, _no_side_effects: list[str]):
    shown = io.StringIO()
    monkeypatch.setattr(feedback, "_prompt_streams", lambda: (io.StringIO(answer), shown))
    assert feedback.run("idea", "new idea", False, False, shown) == 0
    preview = shown.getvalue()
    assert preview.index("Description: new idea") < preview.index("Opening the link sends") < preview.index("[y/N]")
    assert "public issue" in preview and "Nothing was sent" in preview and not _no_side_effects


def test_eof_at_message_cancels(monkeypatch: pytest.MonkeyPatch, _no_side_effects: list[str]):
    monkeypatch.setattr(feedback, "_prompt_streams", lambda: (io.StringIO(""), io.StringIO()))
    with pytest.raises(EOFError):
        feedback._ask_kind((io.StringIO(""), io.StringIO()))
    assert main(["feedback", "--kind", "idea"]) == 0
    assert not _no_side_effects


def test_cache_dir_follows_os_conventions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv(feedback.CACHE_ENV)
    monkeypatch.setattr(feedback.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert feedback.cache_dir() == tmp_path / "printlint"
    monkeypatch.setattr(feedback.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert feedback.cache_dir() == tmp_path / "printlint" / "Cache"
    monkeypatch.setattr(feedback.sys, "platform", "darwin")
    assert feedback.cache_dir() == Path.home() / "Library" / "Caches" / "printlint"


def test_saved_report_is_capped(capsys: pytest.CaptureFixture[str]):
    feedback.save_last_check(["check", "x.stl"], "y" * (feedback.MAX_STORED_OUTPUT_CHARS * 3))
    data = feedback.load_last_check()
    assert data is not None and len(data.output) <= feedback.MAX_STORED_OUTPUT_CHARS


@pytest.mark.parametrize("folder", ["Private Client Files/", "O'\"'\"'Brien Client/", "Private Client Files\\"])
def test_summary_first_and_fix_paths_survive_overflow(folder: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    summary = "FAIL: 1 problem that will probably make the print fail, 2 things to check."
    finding = "FAIL P005 owl.stl: The underside hangs in the air."
    fix = f"     Fix: Turn the part (printlint orient '{folder}owl.stl' -o '{folder}owl_oriented.stl')."
    report = "\n".join((summary, finding, fix, "WARN P003 owl.stl: small base\n" * 500))
    feedback.save_last_check(["check", folder + "owl.stl"], report)
    cache = (feedback.cache_dir() / feedback.LAST_CHECK_FILE).read_text(encoding="utf-8")
    assert "Client" not in cache
    monkeypatch.setattr(feedback, "_read_stdin", lambda: report)
    for options in ([], ["--last"]):
        assert main(["feedback", "--no-open", *options]) == 0
        preview = capsys.readouterr().out
        url = preview.strip().splitlines()[-1]
        assert len(url) <= feedback.MAX_URL_CHARS and "Client" not in preview
        assert _query(url)["output"].splitlines()[:3] == [summary, finding, fix.replace(folder, "")]


@pytest.mark.parametrize("seat", [False, True])
@pytest.mark.parametrize("folder,quote", [("Kit O'\"'\"'Clock/", "'"), ("Kit O'Clock\\", '"'), ("Kit $O''Clock\\", "'")])
def test_orient_report_paths(folder: str, quote: str, seat: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    output = "part_on_bed.stl" if seat else "part_oriented.stl"
    flags = (" --seat" if seat else "") + " --printer a1mini"
    fix = f"printlint orient {quote}{folder}part.stl{quote}{flags} -o {quote}{folder}{output}{quote}"
    report = f"FAIL P003 part.stl: small base\n     Fix: {fix}\n"
    expected = fix.replace(folder, "")
    feedback.save_last_check(["check", folder + "part.stl"], report)
    cache = feedback.cache_dir() / feedback.LAST_CHECK_FILE
    saved = json.loads(cache.read_text(encoding="utf-8"))
    assert expected in saved["output"] and "Kit" not in saved["output"]
    cache.write_text(json.dumps(dict(saved, output=report)), encoding="utf-8")
    assert main(["feedback", "--no-open"]) == 0
    assert "part.stl" not in capsys.readouterr().out
    for options, piped in [(["--last"], ""), ([], report), ([], report + "other\n")]:
        monkeypatch.setattr(feedback, "_read_stdin", lambda text=piped: text)
        assert main(["feedback", "--no-open", *options]) == 0
        preview = capsys.readouterr().out
        fields = _query(preview.splitlines()[-1])
        assert "Kit" not in preview and expected in fields["output"]
        assert bool(fields.get("command")) == (bool(options) or piped == report)
    draft = _mcp({"output": report})["structuredContent"]
    assert "Kit" not in json.dumps(draft) and expected in _query(draft["url"])["output"]


@pytest.mark.parametrize("seat", [False, True])
@pytest.mark.parametrize("encoding", ["plain", "json", "line"])
def test_feedback_report_formats(tmp_path, monkeypatch, capsys, seat, encoding):
    folder = "Sample\nFolder/" if encoding == "plain" else "Team O'Clock/Folder/"
    target = folder + "part.stl"
    output = folder + ("part_on_bed.stl" if seat else "part_oriented.stl")
    flags = (" --seat" if seat else "") + " --printer a1mini"
    quoted = ["'" + path.replace("'", "'\"'\"'") + "'" for path in (target, output)]
    fix = f"printlint orient {quoted[0]}{flags} -o {quoted[1]}"
    report = f"FAIL P003 part.stl: contact\n     Fix: {fix}\n"
    if encoding != "plain":
        report = json.dumps({"findings": [{"fix": fix}]}, indent=2)
        if encoding == "line":
            report = next(line for line in report.splitlines() if "orient" in line)
    feedback.save_last_check(["check", target], report)
    cache = feedback.cache_dir() / feedback.LAST_CHECK_FILE
    saved = json.loads(cache.read_text(encoding="utf-8"))
    texts = [saved["output"]]
    cache.write_text(json.dumps(dict(saved, output=report)), encoding="utf-8")
    for index, (options, piped) in enumerate([(["--last"], ""), ([], report), ([], report + "\nmore")]):
        monkeypatch.setattr(feedback, "_read_stdin", lambda text=piped: text)
        destination = tmp_path / f"report-{index}.txt"
        assert main(["feedback", "--no-open", "--save-output", str(destination), *options]) == 0
        preview = capsys.readouterr().out
        fields = _query(preview.splitlines()[-1])
        assert bool(fields.get("command")) == (bool(options) or piped == report)
        texts.extend([preview, fields["output"], destination.read_text(encoding="utf-8")])
    draft = _mcp({"output": report})["structuredContent"]
    texts.extend([draft["fields"]["output"], _query(draft["url"])["output"]])
    for text in texts:
        assert not any(word in text for word in ("Sample", "Folder", "Team", "Clock"))
        assert "part.stl" in text and output.split("/")[-1] in text and flags in text


def test_saved_output_scrubs_fixes_beyond_the_preview(tmp_path, monkeypatch, capsys):
    fix = "printlint orient 'Team O'\"'\"'Clock/part.stl' -o 'Team O'\"'\"'Clock/copy.stl'"
    report = json.dumps({"summary": "x" * feedback.MAX_URL_CHARS, "findings": [{"fix": fix}]}, indent=2)
    monkeypatch.setattr(feedback, "_read_stdin", lambda: report)
    destination = tmp_path / "report.txt"
    assert main(["feedback", "--no-open", "--save-output", str(destination)]) == 0
    preview = capsys.readouterr().out
    assert "copy.stl" not in _query(preview.splitlines()[-1])["output"]
    saved = json.loads(destination.read_text(encoding="utf-8"))
    assert saved["findings"][0]["fix"] == "printlint orient 'part.stl' -o 'copy.stl'"


@pytest.mark.parametrize("root", ["C:\\", "\\\\server\\share\\", ""])
def test_feedback_quoted_command_arguments(root):
    target = root + "Team O''Clock\\$Build\\part.stl"
    command = f"printlint check '{target}' --printer a1mini"
    draft = _mcp({"command": command})["structuredContent"]
    assert draft["fields"]["command"] == _query(draft["url"])["command"] == "printlint check part.stl --printer a1mini"


@pytest.mark.parametrize("prefix", ["-", "+", "=", ".", "_", "@", "$"])
def test_windows_relative_paths_in_feedback(prefix, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    target = Path("samples", prefix + "series", "tile.stl")
    target.parent.mkdir(parents=True)
    trimesh.creation.box((20, 20, 8)).apply_translation((0, 0, 8)).export(target)
    with monkeypatch.context() as renderer:
        if os.name != "nt":
            renderer.setattr(plain, "Path", PureWindowsPath)
            renderer.setattr(plain, "os", SimpleNamespace(name="nt", curdir=".", path=ntpath))
        command = f"printlint check {plain._shell_arg(plain.Path(target))} --printer a1mini"
        assert main(["check", str(target), "--printer", "a1mini"]) == 1
    report = capsys.readouterr().out
    folder = str(PureWindowsPath(target.parent)) + "\\"
    assert "FAIL P003" in report and "--seat --printer a1mini -o" in report and report.count(folder) == 2
    expected = report.replace(folder, "").strip()
    cached = json.loads((feedback.cache_dir() / feedback.LAST_CHECK_FILE).read_text(encoding="utf-8"))
    assert cached["command"] == "printlint check tile.stl --printer a1mini"
    for options in ({"command": command}, {}):
        result = _mcp({"output": report, **options})
        draft = result["structuredContent"]
        assert json.loads(result["content"][0]["text"]) == draft
        fields = _query(draft["url"])
        assert fields.get("command") == draft["fields"].get("command") == (cached["command"] if options else None)
        assert fields["output"] == draft["fields"]["output"] == expected
    assert cached["output"] == expected
    for index, (args, piped) in enumerate([(["--last"], ""), ([], report), ([], report + "other\n")]):
        monkeypatch.setattr(feedback, "_read_stdin", lambda text=piped: text)
        saved = tmp_path / f"report-{index}.txt"
        assert main(["feedback", "--no-open", "--save-output", str(saved), *args]) == 0
        preview = capsys.readouterr().out
        fields = _query(preview.splitlines()[-1])
        assert fields.get("command") == (cached["command"] if args or piped == report else None)
        assert "samples" not in preview and "series" not in preview
        assert fields["output"] == saved.read_text(encoding="utf-8").strip() == (piped or report).replace(folder, "").strip()


def test_feedback_keeps_posix_escapes_without_reusing_raw_remedy_words():
    target = r"tile\ \(2\).stl"
    draft = _mcp({"command": f"printlint check {target}", "output": f"Fix: printlint orient {target} -o copy.stl"})["structuredContent"]
    assert draft["fields"]["command"] == "printlint check 'tile (2).stl'"
    assert draft["fields"]["output"] == "Fix: printlint orient 'tile (2).stl' -o copy.stl"


def test_feedback_rejects_ambiguous_unquoted_separators():
    target = r"samples(2)\-series\tile.stl"
    draft = _mcp({"command": f"printlint check {target}", "output": f"Fix: printlint orient {target} -o copy.stl"})["structuredContent"]
    assert draft["fields"]["command"] == "<redacted>"
    assert draft["fields"]["output"] == "Fix: printlint orient <redacted>"


@pytest.mark.parametrize("fragment", ["<redacted>", "'incomplete"])
def test_feedback_drops_ambiguous_command_tails(fragment):
    text = f"FAIL P003 part.stl\nFix: printlint orient {fragment}\nFolder/part.stl' -o 'Folder/out.stl'"
    assert "Folder" not in feedback.scrub_text(text)


def test_cache_scrubs_before_writing_and_rejects_legacy_data(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("USERNAME", "testmaker")
    monkeypatch.setenv("COMPUTERNAME", "deskbox")
    private = str(Path.home() / "Private Clients" / "testmaker_owl.stl")
    feedback.save_last_check(["check", private, "--profile=/Private Clients/deskbox.toml"], f"FAIL: deskbox\n     Fix: printlint orient '{private}'")
    cache = feedback.cache_dir() / feedback.LAST_CHECK_FILE
    raw = cache.read_text(encoding="utf-8")
    for forbidden in ("Private Clients", "testmaker", "deskbox", "argv", str(Path.home())):
        assert forbidden not in raw
    assert "Fix: printlint orient" in raw and "owl.stl" in raw
    if os.name == "posix":
        assert cache.stat().st_mode & 0o077 == 0
    cache.write_text(json.dumps({"version": feedback.__version__, "argv": [private], "output": "old"}), encoding="utf-8")
    assert feedback.load_last_check() is None


def test_pipe_does_not_take_command_from_stale_or_similar_text(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.setattr(feedback.time, "time", lambda: 100.0)
    feedback.save_last_check(["check", "other.stl"], "FAIL: café\n")
    for now, report in [(100.0, "FAIL: cafø\n"), (200.0, "FAIL: café\n")]:
        monkeypatch.setattr(feedback.time, "time", lambda now=now: now)
        monkeypatch.setattr(feedback, "_read_stdin", lambda report=report: report)
        assert main(["feedback", "--no-open"]) == 0
        fields = _query(capsys.readouterr().out.strip().splitlines()[-1])
        assert "command" not in fields and fields["output"] == report.strip()
    monkeypatch.setattr(feedback.time, "time", lambda: 100.0 + 25 * 3600)
    assert main(["feedback", "--last", "--no-open"]) == 2


def _mcp(args: dict[str, Any]) -> dict[str, Any]:
    resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "printlint_feedback", "arguments": args}})
    assert resp is not None
    return resp["result"]


def test_mcp_feedback_returns_a_scrubbed_link_without_opening_anything(monkeypatch: pytest.MonkeyPatch, _no_side_effects: list[str]):
    home = str(Path.home())
    result = _mcp({"kind": "wrong", "message": "false alarm", "command": f"printlint check {home}/x/part.stl", "output": f"FAIL P005 {home}/x/part.stl: y"})
    assert not result["isError"]
    sc = result["structuredContent"]
    assert not _no_side_effects
    assert home not in json.dumps(sc)
    q = _query(sc["url"])
    assert q["template"] == "wrong-result.yml" and q["command"] == "printlint check part.stl"
    schema = next(t for t in TOOLS if t["name"] == "printlint_feedback")["outputSchema"]
    assert set(schema["required"]) <= set(sc)


def test_mcp_feedback_rejects_unknown_kind():
    assert _mcp({"kind": "rant"})["isError"]


def test_pipe_between_real_processes(tmp_path: Path):
    """`printlint check ... | printlint feedback --no-open` with real processes and a real pipe, on every CI OS."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PRINTLINT_CACHE_DIR"] = str(tmp_path / "cache")
    env["PYTHONIOENCODING"] = "utf-8"
    model = tmp_path / "Private Client Files" / "owl.stl"
    model.parent.mkdir()
    shutil.copyfile(OWL, model)
    check = [sys.executable, "-m", "printlint", "check", str(model), "--printer", "a1"]
    draft = [sys.executable, "-m", "printlint", "feedback", "--no-open", "--kind", "confusing", "-m", "pipe test"]
    chk = subprocess.run(check, capture_output=True, env=env, timeout=600)
    assert chk.returncode == 1
    report = chk.stdout.decode().replace("\r\n", "\n").strip()
    assert "FAIL P005" in report and "WARN P003" in report
    expected = _expected_report(report, model)
    cache = (tmp_path / "cache" / feedback.LAST_CHECK_FILE).read_text(encoding="utf-8")
    assert "Private Client Files" not in cache and "argv" not in cache
    last = subprocess.run([*draft, "--last"], capture_output=True, env=env, timeout=120)
    if sys.platform.startswith("linux"):
        replay = subprocess.run(draft, input=chk.stdout, capture_output=True, env=env, timeout=120, check=True)
        replay_fields = _query(replay.stdout.decode().splitlines()[-1])
        assert "command" not in replay_fields and replay_fields["output"] == expected
    with subprocess.Popen(check, stdout=subprocess.PIPE, env=env) as producer:
        pipe = subprocess.run(draft, stdin=producer.stdout, capture_output=True, env=env, timeout=600)
    assert producer.returncode == 1
    for fb in (last, pipe):
        assert fb.returncode == 0, fb.stderr.decode("utf-8", "replace")
        preview = fb.stdout.decode().replace("\r\n", "\n")
        url = preview.strip().splitlines()[-1]
        fields = _query(url)
        assert len(url) <= feedback.MAX_URL_CHARS and "Private Client Files" not in preview
        assert fields["command"] == "printlint check owl.stl --printer a1"
        assert fields["output"] == expected and all(value in preview for value in fields.values() if not value.endswith(".yml"))


# --- review-loop regressions ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("FAIL M000: /srv/Jane Doe Prints/missing.stl: path does not exist", "FAIL M000: missing.stl: path does not exist"),
        ("FAIL M000: C:\\Clients\\Jane Doe\\bracket.stl: path does not exist", "FAIL M000: bracket.stl: path does not exist"),
        ("error: \\\\NAS\\Jane Doe Share\\b.stl", "error: b.stl"),
        ("error: D:\\Work for Jane Doe\\c.stl", "error: c.stl"),
        ("error: /Volumes/Jane Doe Backup/models/part.stl", "error: part.stl"),
        ('printlint check "/tmp/Alice Smith/My Models/nope.stl" --printer a1', 'printlint check "nope.stl" --printer a1'),
        ("see file:///home/alice/secret/x.stl and path:/home/alice/y.stl", "see x.stl and path:y.stl"),
        ("/a/x.stl and /b/y.stl", "x.stl and y.stl"),
        ("see https://github.com/saphid/printlint/issues", "see https://github.com/saphid/printlint/issues"),
        ("FAIL M000: /tmp/Jane O'Brien prints/part.stl: x", "FAIL M000: part.stl: x"),
        ("FAIL M000: /tmp/Projects (Jane Smith)/part.txt: x", "FAIL M000: part.txt: x"),
        ("/data/Smith, John/part.stl; D:\\Prints\\Jane's\\a.stl", "part.stl; a.stl"),
        ("No such file: '/srv/Jane Doe/x.stl'", "No such file: 'x.stl'"),
        ("Nozzle 0.4 / 0.6 mm and bed 256/256", "Nozzle 0.4 / 0.6 mm and bed 256/256"),
        ("check of /mnt/data/part.stl scored 9.17/10 but P005", "check of part.stl scored 9.17/10 but P005"),
        ("Checked /data/x.stl and wrote the report to out/report.md", "Checked x.stl and wrote the report to out/report.md"),
        ("tolerance +/- 0.2 mm on x/y axes", "tolerance +/- 0.2 mm on x/y axes"),
        ("rule P010: overhang (N/A for supports) / see docs/rules.md", "rule P010: overhang (N/A for supports) / see docs/rules.md"),
        ("wrote /tmp/w/Prints (Jane Roe)/o.stl", "wrote o.stl"),
        ("/Users/x/Prints v1.2 final/part.stl", "part.stl"),
        ("/home/x/Thingiverse 2024.11 batch/benchy.stl", "benchy.stl"),
        ("C:\\Users\\Jane\\Projects v2.0 old\\bracket.stl", "bracket.stl"),
        ("Loaded /opt/models/a.stl, score 9/10", "Loaded a.stl, score 9/10"),
        ("Compare (/mnt/x/a.stl) or (/mnt/y/b.stl)", "Compare (a.stl) or (b.stl)"),
        ("['/opt/p/a.stl', '/opt/q/b.gcode.3mf']", "['a.stl', 'b.gcode.3mf']"),
        ("WARN P003 x.stl: slender bed footprint (height/width=2.6, contact=7%) — use a brim (limit 6.0)",
         "WARN P003 x.stl: slender bed footprint (height/width=2.6, contact=7%) — use a brim (limit 6.0)"),
    ],
)
def test_paths_with_spaces_anywhere_keep_only_the_file_name(text: str, want: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feedback, "_identity_words", lambda: [])
    assert feedback.scrub_text(text) == want


def test_identity_inside_file_names_is_removed_but_short_names_are_ignored(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feedback, "_identity_words", lambda: ["jdoe"])
    assert feedback.scrub_text("FAIL M000: jdoe_prints/part-jdoe.stl") == "FAIL M000: <user>_prints/part-<user>.stl"
    assert feedback.scrub_text("jdoe_bracket.stl by jdoe") == "<user>_bracket.stl by <user>"
    assert feedback.scrub_text("jdoe_bracket v2.stl failed; saved to jdoe_prints") == "<user>_bracket v2.stl failed; saved to <user>_prints"
    monkeypatch.setattr(feedback, "_identity_words", lambda: ["max", "printer"])
    for kept in ("config error: --max-faces must be a positive integer", "printlint check owl.stl --printer a1"):
        assert feedback.scrub_text(kept) == kept
    monkeypatch.undo()
    monkeypatch.setenv("USER", "a")
    monkeypatch.setenv("LOGNAME", "a")
    assert "a" not in feedback._identity_words()
    assert "use a brim" in feedback.scrub_text("— use a brim (limit 6.0)")


@pytest.mark.parametrize(
    "args",
    [
        {"kind": "wrong", "message": "印刷" * 150, "command": "printlint check " + "部品" * 240 + ".stl"},
        {"kind": "wrong", "message": "模" * 300, "command": "printlint check " + "模" * 600, "output": "FAIL x\n" * 50},
        {"kind": "idea", "message": "😀" * 300},
        {"kind": "confusing", "message": "😀" * 300, "command": "printlint check " + "😀" * 400, "output": "😀" * 9000},
    ],
)
def test_non_ascii_fields_never_push_the_url_over_the_limit(args: dict[str, Any]):
    sc = _mcp(args)["structuredContent"]
    assert len(sc["url"]) <= feedback.MAX_URL_CHARS, len(sc["url"])
    q = _query(sc["url"])
    assert q["template"] == feedback.KINDS[args["kind"]].template and q["description"]


def test_mcp_command_paths_with_spaces_are_cut_exactly_everywhere(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feedback, "_identity_words", lambda: [])
    p = "/srv/Jane Doe: prints/v1.2 final, old/my part.stl"
    sc = _mcp({"kind": "wrong", "command": f'printlint check "{p}" --brief="/srv/A B/b.toml"', "output": f"FAIL M000: {p}: x", "message": f"{p} is fine"})[
        "structuredContent"
    ]
    assert sc["fields"]["command"] == "printlint check 'my part.stl' --brief=b.toml"
    assert sc["fields"]["output"] == "FAIL M000: my part.stl: x"
    assert sc["fields"]["description"] == "my part.stl is fine"


@pytest.mark.parametrize("directory", [False, True])
def test_mcp_command_words_match_the_cli_cache(tmp_path, monkeypatch, capsys, directory):
    monkeypatch.chdir(tmp_path)
    folder = Path("models")
    folder.mkdir()
    part = folder / "test piece.stl"
    shutil.copyfile(OWL, part)
    flags = ["--printer", "a1mini"]
    if directory:
        Path("settings").mkdir()
        Path("settings/setup.toml").write_text("", encoding="utf-8")
        flags.extend(["--profile", "settings/setup.toml"])
        target = folder.resolve().as_posix()
        spellings = [target.replace(" ", "\\ "), f'"{target}"', "./models"]
        expected = "printlint check models --printer a1mini --profile setup.toml"
    else:
        target = part.as_posix()
        spellings = ['models/"test piece.stl"', "models/'test piece.stl'", '"models"/test\\ piece.stl', 'models/test" piece".stl']
        expected = "printlint check 'test piece.stl' --printer a1mini"
    assert main(["check", target, *flags]) == 1
    report = capsys.readouterr().out
    cached = json.loads((feedback.cache_dir() / feedback.LAST_CHECK_FILE).read_text(encoding="utf-8"))
    assert cached["command"] == expected
    for spelling in spellings:
        command = " ".join(["printlint", "check", spelling, *flags])
        result = _mcp({"command": command, "output": report})
        draft = result["structuredContent"]
        assert json.loads(result["content"][0]["text"]) == draft
        assert draft["fields"]["command"] == _query(draft["url"])["command"] == cached["command"], spelling


@pytest.mark.parametrize("folder", ["C:\\Test Models\\batch\\", r"\\share\job\Test Models\batch", "/data/Test Models/batch"])
def test_unquoted_folder_stops_before_flags(folder):
    command = f"printlint check {folder} --printer a1 --profile settings/setup.toml"
    draft = _mcp({"command": command})["structuredContent"]
    assert draft["fields"]["command"] == _query(draft["url"])["command"] == "printlint check batch --printer a1 --profile setup.toml"


def test_mixed_quoting_in_feedback_remedies():
    fix = '''printlint orient models/"test piece.stl" --printer a1 -o 'new models'/copy.stl'''
    draft = _mcp({"output": json.dumps({"fix": fix})})["structuredContent"]
    expected = "printlint orient 'test piece.stl' --printer a1 -o copy.stl"
    assert json.loads(draft["fields"]["output"]) == json.loads(_query(draft["url"])["output"]) == {"fix": expected}


def test_pasted_remedy_keeps_flags_and_shortens_the_whole_target():
    report = "Fix: printlint orient /data/Test Models/piece.stl --profile=settings/custom.conf -o models/copy.stl"
    draft = _mcp({"output": report})["structuredContent"]
    assert draft["fields"]["output"] == _query(draft["url"])["output"] == "Fix: printlint orient piece.stl --profile=custom.conf -o copy.stl"


def test_powershell_option_and_posix_target_keep_their_own_quoting():
    command = r"printlint check samples/'test ''piece.stl' --profile='C:\Test''s\set''s.conf'"
    draft = _mcp({"command": command})["structuredContent"]
    expected = shlex.join(["printlint", "check", "test piece.stl", "--profile=set's.conf"])
    assert draft["fields"]["command"] == _query(draft["url"])["command"] == expected


@pytest.mark.parametrize("separator", [" ", "="])
def test_profile_before_model_preserves_both_arguments(separator):
    command = rf"printlint check --profile{separator}/settings/setup.toml Test\ -\ Models/part.stl"
    draft = _mcp({"command": command})["structuredContent"]
    assert draft["fields"]["command"] == _query(draft["url"])["command"] == f"printlint check --profile{separator}setup.toml part.stl"


@pytest.mark.parametrize(
    "spelling",
    [
        r'"samples/\"set two\"/test piece.stl"',
        r'"samples/\"set two\""/"test piece.stl"',
        r'--profile="settings/\"set two\"/custom.toml" samples/piece.stl',
        r'samples/"test \"blue piece\".stl"',
        r"samples/test\ piece\ \(3\).stl",
        r"--profile={root}/settings/custom.conf samples/piece.stl",
        r"samples\ set\ -2",
        r"samples\ set\ -draft",
        "samples/'test ''piece.stl'",
    ],
)
def test_posix_feedback_matches_checked_arguments(tmp_path, monkeypatch, capsys, spelling):
    monkeypatch.chdir(tmp_path)
    command = "printlint check " + spelling.format(root=shlex.quote(tmp_path.as_posix())) + " --printer a1mini"
    argv = shlex.split(command)
    if os.name == "nt" and any('"' in arg for arg in argv):
        pytest.skip("Windows filenames cannot contain double quotes")
    for arg in argv[2:-2]:
        if arg.startswith("--profile="):
            profile = Path(arg.partition("=")[2])
            profile.parent.mkdir(parents=True)
            profile.write_text("", encoding="utf-8")
        else:
            part = Path(arg) if arg.endswith(".stl") else Path(arg) / "piece.stl"
            part.parent.mkdir(parents=True)
            shutil.copyfile(OWL, part)
    assert main(argv[1:]) == 1
    report = capsys.readouterr().out
    cache = json.loads((feedback.cache_dir() / feedback.LAST_CHECK_FILE).read_text(encoding="utf-8"))
    result = _mcp({"command": command, "output": report})
    draft = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == draft
    assert draft["fields"]["command"] == _query(draft["url"])["command"] == cache["command"]
    assert draft["fields"]["output"] == _query(draft["url"])["output"] == cache["output"]


@pytest.mark.parametrize(
    "word",
    ['models/"test piece.stl', "two folders/piece.stl", "folder/piece.stl\nother", "part.stl\\", "/one/item /two/item", "piece.stl --profile"],
)
def test_mcp_uncertain_command_is_redacted(word):
    draft = _mcp({"command": "printlint check " + word})["structuredContent"]
    assert draft["fields"]["command"] == _query(draft["url"])["command"] == "<redacted>"


@pytest.mark.parametrize(
    "command",
    [r"printlint check C:\Clients\AcmeCorp\Secret\bracket.stl", r"printlint check \\fileserver\acme-share\bracket.stl",
     r"printlint check C:\Users\jdoe\Acme Models\bracket.stl"],
)
def test_mcp_windows_paths_without_quotes_are_cut(command: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feedback, "_identity_words", lambda: ["jdoe"])
    assert _mcp({"kind": "wrong", "command": command})["structuredContent"]["fields"]["command"] == "printlint check bracket.stl"


@pytest.mark.parametrize(
    ("command", "want"),
    [
        (r"printlint check Acme\ Secret\ Client/bracket.stl", "printlint check bracket.stl"),
        (r"printlint check .\AcmeSecret\bracket.stl --printer a1", "printlint check bracket.stl --printer a1"),
        (r'printlint check "C:\Users\Jane Doe\Acme Models\my part.stl"', "printlint check 'my part.stl'"),
    ],
)
def test_mcp_escaped_and_relative_windows_paths_are_cut(command: str, want: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feedback, "_identity_words", lambda: [])
    sc = _mcp({"kind": "wrong", "command": command, "message": "see Acme Secret Client/bracket.stl"})["structuredContent"]
    assert sc["fields"]["command"] == want
    assert "Acme" not in sc["fields"]["command"] and "Jane" not in urllib.parse.unquote(sc["url"])


def test_known_path_before_a_full_stop_is_cut():
    assert feedback.scrub_text("I checked /srv/Client: Acme/bracket.stl.", ["/srv/Client: Acme/bracket.stl"]) == "I checked bracket.stl."
    assert feedback.scrub_text("/a/x.d/y.stl", ["/a/x"]) == "y.stl"


def test_known_path_is_not_cut_inside_a_longer_path(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feedback, "_identity_words", lambda: [])
    sc = _mcp({"kind": "wrong", "command": "printlint check /srv/proj/x", "output": "/srv/proj/x2/ClientAcme/y.stl: FAIL"})["structuredContent"]
    assert sc["fields"]["output"] == "y.stl: FAIL"


def test_only_real_flags_protect_a_name(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feedback, "_identity_words", lambda: ["jdoe", "max"])
    assert feedback.scrub_text("bracket--jdoe.stl failed") == "bracket--<user>.stl failed"
    assert feedback.scrub_text("Thanks for the tool!\n--jdoe") == "Thanks for the tool!\n--<user>"
    assert feedback.scrub_text("use --max-faces 600000") == "use --max-faces 600000"


def test_scrub_is_linear_on_long_lines():
    import time

    for line in ("a" * 200_000, "/a " * 70_000, "/" + "a " * 100_000, "x.stl, " * 30_000):
        t = time.perf_counter()
        feedback.scrub_text(line)
        assert time.perf_counter() - t < 5, line[:10]


def test_cli_message_is_scrubbed(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, _no_side_effects: list[str]):
    monkeypatch.setattr(feedback, "_identity_words", lambda: ["jdoes-pc", "jdoe"])
    monkeypatch.setattr(feedback.socket, "gethostname", lambda: "jdoes-pc")
    monkeypatch.setattr(feedback.platform, "node", lambda: "jdoes-pc")
    home = str(Path.home())
    assert main(["feedback", "--kind", "idea", "-m", f"it broke on {home}/Acme Secret/part.stl on jdoes-pc for jdoe"]) == 0
    q = _query(capsys.readouterr().out.strip().splitlines()[-1])
    assert q["description"] == "it broke on part.stl on <computer> for <user>"


def test_ctrl_d_at_the_first_prompt_cancels(monkeypatch: pytest.MonkeyPatch, _no_side_effects: list[str]):
    monkeypatch.setattr(feedback, "_prompt_streams", lambda: (io.StringIO(""), io.StringIO()))
    assert main(["feedback"]) == 0 and not _no_side_effects


def test_idea_never_waits_on_an_open_stdin(tmp_path: Path):
    """An inherited stdin pipe that never closes (ssh without a terminal, an agent's subprocess) must not block."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PRINTLINT_CACHE_DIR"] = str(tmp_path)
    cmd = [sys.executable, "-m", "printlint", "feedback", "--kind", "idea", "-m", "add a printer", "--no-open"]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        assert proc.wait(timeout=60) == 0  # stdin is still open
        assert proc.stdout is not None and b"template=idea.yml" in proc.stdout.read()
    finally:
        proc.kill()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def test_ctrl_c_while_waiting_on_stdin_cancels_cleanly(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    def interrupted() -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(feedback, "_read_stdin", interrupted)
    assert main(["feedback", "--kind", "wrong", "-m", "x", "--no-open"]) == 1
    assert "Cancelled. Nothing was sent." in capsys.readouterr().out


def test_waiting_on_stdin_says_how_to_stop(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    import threading

    gate = threading.Event()

    class SlowPipe:
        def isatty(self) -> bool:
            return False

        def read(self, n: int) -> str:
            gate.wait(10)
            return "FAIL x\n"

    monkeypatch.setattr(feedback, "STDIN_NOTICE_SECONDS", 0.05)
    monkeypatch.setattr(feedback.sys, "stdin", SlowPipe())
    threading.Timer(1.0, gate.set).start()
    assert _REAL_READ_STDIN() == "FAIL x\n"
    assert "If a check is still running, let it finish" in capsys.readouterr().err
