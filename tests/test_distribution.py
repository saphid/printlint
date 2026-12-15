"""Source identity and the installation check, including a detached copy run by another Python."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

import pytest

import printlint
from printlint import doctor, feedback, mcp_server, slicer
from printlint.cli import main as cli
from printlint.rules import RULE_CATALOG

ROOT = Path(__file__).resolve().parents[1]
DOCTOR = ROOT / "printlint" / "doctor.py"


def test_development_identity_and_public_install_pins():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = project["version"]
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)\.dev\d+", version)
    assert match and tuple(map(int, match.groups())) > (0, 7, 0)
    assert version == printlint.__version__ == mcp_server.SERVER_INFO["version"]
    assert feedback.environment_text().splitlines()[0] == f"printlint {version}"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    skill = (ROOT / "skills/printlint/SKILL.md").read_text(encoding="utf-8")
    for doc in (readme, skill):
        assert version in doc and "python -m printlint.doctor" in doc
        assert "@v0.7.0" in doc and f"@v{version}" not in doc
    assert "printlint==0.7.0" in readme
    assert "/v0.7.0/skills/printlint/SKILL.md" in readme
    assert "--branch v0.7.0" in readme


def test_wheel_and_sdist_contain_the_same_version_and_check(tmp_path):
    pytest.importorskip("setuptools", minversion="77", reason="requires the project's build backend")
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    shutil.copytree(ROOT / "printlint", tmp_path / "printlint", ignore=shutil.ignore_patterns("__pycache__"))
    # Invoke the declared backend offline, with all build output confined to the temporary copy.
    subprocess.run(
        [sys.executable, "-c", "from setuptools.build_meta import build_sdist, build_wheel; build_sdist('dist'); build_wheel('dist')"],
        cwd=tmp_path,
        check=True,
        timeout=90,
    )
    version = printlint.__version__
    name = f"printlint-{version}"
    with (
        zipfile.ZipFile(tmp_path / "dist" / f"{name}-py3-none-any.whl") as wheel,
        tarfile.open(tmp_path / "dist" / f"{name}.tar.gz") as sdist,
    ):
        for raw in (wheel.read(f"{name}.dist-info/METADATA"), sdist.extractfile(f"{name}/PKG-INFO").read()):
            assert BytesParser().parsebytes(raw)["Version"] == version
        for module in ("_version.py", "doctor.py"):
            path = f"printlint/{module}"
            assert wheel.read(path) == sdist.extractfile(f"{name}/{path}").read() == (ROOT / path).read_bytes()


@pytest.fixture
def installed(monkeypatch):
    """Unit tests never touch a real desktop, even on systems with native Tk."""
    monkeypatch.setattr(doctor.metadata, "version", lambda name: printlint.__version__)
    monkeypatch.setattr(doctor, "_display", lambda: "unavailable")


def test_doctor_uses_actual_cli_rules_and_server(capsys, monkeypatch, installed):
    monkeypatch.setenv("PATH", "")
    assert cli(["rules", "--json"]) == 0
    ids = {r["id"] for r in json.loads(capsys.readouterr().out)["rules"]}
    assert doctor.main(["--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["version"] == report["distribution_version"] == report["mcp_version"] == printlint.__version__
    assert set(report["rules"]) == ids == set(RULE_CATALOG)
    assert {"project", "handoff", "folio-return", "check", "mcp"} <= set(report["commands"])
    assert set(report["tools"]) == {t["name"] for t in mcp_server.TOOLS}
    assert {"editor", "fit_sample", "assembly", "design", "slice"} <= set(report["modules"])
    assert "python -m printlint" in report["advice"]["launcher"]
    assert not report["errors"]


def test_missing_tool_and_stale_metadata_are_identifiable(capsys, monkeypatch, installed):
    monkeypatch.setattr(doctor.metadata, "version", lambda name: "0.7.0")
    monkeypatch.setattr(mcp_server, "TOOLS", [t for t in mcp_server.TOOLS if t["name"] != "printlint_project"])
    assert doctor.main(["--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "project" in report["commands"] and "printlint_project" not in report["tools"]
    assert "printlint_project" in report["errors"]["missing_tools"]
    assert "tools/list" in report["errors"]["missing_tools"]
    assert "reinstall" in report["errors"]["version_mismatch"]


def test_no_tk_cad_or_slicers_keeps_cli_available(capsys, monkeypatch, installed):
    monkeypatch.setitem(sys.modules, "tkinter", None)
    monkeypatch.setitem(sys.modules, "build123d", None)
    monkeypatch.setattr(slicer, "find_slicer", lambda name: None)
    assert doctor.main([]) == 0
    text = capsys.readouterr().out
    assert "python3-tk" in text and ".[cad]" in text and "PrusaSlicer" in text
    assert "printlint_project" in text and "needs Tk" in text
    assert doctor.main(["--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert not report["tk"] and report["display"] == "not_checked"
    assert not report["cad_detected"] and not report["slicers"]
    assert not report["errors"]


def test_no_display_or_remote_address_never_starts_tk(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected subprocess"))
    monkeypatch.delenv("DISPLAY", raising=False)
    assert doctor._display() == "unavailable"
    monkeypatch.setenv("DISPLAY", "private.invalid:0")
    assert doctor._display() == "remote_skipped"


def test_timeout_does_not_claim_the_display_is_missing(monkeypatch):
    def timed_out(*args, **kwargs):
        assert kwargs["timeout"] > 0
        assert "PRIVATE_TOKEN" not in kwargs["env"]
        raise subprocess.TimeoutExpired("private-value", kwargs["timeout"])

    monkeypatch.setattr(doctor.metadata, "version", lambda name: printlint.__version__)
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setenv("PRIVATE_TOKEN", "private-value")
    monkeypatch.setitem(sys.modules, "tkinter", object())
    monkeypatch.setattr(subprocess, "run", timed_out)
    info = doctor.diagnose()
    assert not info.errors and info.display == "probe_failed" and info.editor == "unverified"
    assert "python -m tkinter" in info.advice["display"]
    assert "private-value" not in str(info)


def test_broken_import_preserves_installed_version(monkeypatch, installed):
    monkeypatch.setitem(sys.modules, "printlint.cli", None)
    info = doctor.diagnose()
    assert info.distribution_version == printlint.__version__
    assert "pip check" in info.errors["missing_dependency"]


def test_sensitive_paths_and_errors_stay_private(capsys, monkeypatch, installed, tmp_path):
    private = str(tmp_path / "private-value")
    monkeypatch.setattr(doctor.metadata, "version", lambda name: private)
    monkeypatch.setattr(slicer, "find_slicer", lambda name: (name, sys.executable))
    monkeypatch.setenv("DISPLAY", private)
    monkeypatch.setenv("HOME", private)
    assert doctor.main(["--json"]) == 1
    out, err = capsys.readouterr()
    assert not err and private not in out and sys.executable not in out
    report = json.loads(out)
    assert "metadata" in report["errors"] and set(report["slicers"]) == set(slicer.SLICER_CANDIDATES)

    monkeypatch.setitem(mcp_server.SERVER_INFO, "version", private)
    assert doctor.main([]) == 1
    out, err = capsys.readouterr()
    assert not err and private not in out

    def broken_import(*args):
        raise ImportError(private)

    monkeypatch.setattr(doctor, "import_module", broken_import)
    assert doctor.main([]) == 1
    out, err = capsys.readouterr()
    assert not err and private not in out and "pip check" in out


def test_direct_check_without_package_gives_install_help(tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(DOCTOR), "--json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "DISPLAY": "secret.example.invalid:50", "PRINTLINT_CACHE_DIR": str(tmp_path)},
    )
    assert result.returncode == 1
    assert not result.stderr and "secret" not in result.stdout and str(tmp_path) not in result.stdout
    assert "pip install" in json.loads(result.stdout)["errors"]["not_installed"]
