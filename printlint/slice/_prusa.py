"""The single qualified PrusaSlicer installation and vendor preset combination."""

import configparser
import hashlib
import subprocess
from pathlib import Path

ENGINE = Path("/usr/bin/prusa-slicer")
VERSION = "2.7.2"
BUNDLE = Path("/usr/share/PrusaSlicer/profiles/PrusaResearch.ini")
BUNDLE_VERSION = "1.11.12"
BUNDLE_SHA256 = "1639cc2660a756a630a330d99b77e82f1c03029e3309cb52c779c4c2a253fbcf"
MACHINE = "Original Prusa MK4 0.4 nozzle"
PROCESS = "0.20mm QUALITY @MK4 0.4"
FILAMENT = "Prusament PLA @PG"
IDENTITY = {
    "printer_model": "MK4",
    "printer_variant": "0.4",
    "printer_technology": "FFF",
    "nozzle_diameter": "0.4",
    "bed_shape": "0x0,250x0,250x210,0x210",
    "max_print_height": "220",
    "filament_type": "PLA",
    "filament_vendor": "Prusa Polymers",
    "default_filament_profile": f'"{FILAMENT}"',
    "default_print_profile": PROCESS,
    "layer_height": "0.2",
    "perimeters": "2",
    "fill_density": "15%",
    "infill_speed": "120",
    "temperature": "215",
    "first_layer_temperature": "215",
    "bed_temperature": "60",
    "first_layer_bed_temperature": "60",
    "first_layer_extrusion_width": "0.5",
    "external_perimeter_extrusion_width": "0.45",
    "binary_gcode": "0",
}


class SliceError(ValueError):
    """The export did not produce a validated job."""


def require(field: str, observed: object, expected: object) -> None:
    if observed in (None, "", '""', []):
        raise SliceError(f"Unknown {field}: missing or blank evidence")
    if observed != expected:
        raise SliceError(f"{field} mismatch: expected {expected!r}, got {observed!r}")


def verify_identity(settings: dict[str, str]) -> None:
    for key, expected in IDENTITY.items():
        require(key, settings.get(key), expected)
    for key in ("post_process", "octoprint_host", "octoprint_apikey", "serial_port", "print_host"):
        if settings.get(key):
            raise SliceError(f"Unsafe preset: {key} is not permitted")


def resolve_preset(printer: str, machine: str, process: str, filament: str) -> bytes:
    if printer != "mk4":
        raise SliceError("Unqualified printer: use geometry checks or hand the STL to the vendor slicer")
    require("machine preset", machine, MACHINE)
    require("process preset", process, PROCESS)
    require("filament preset", filament, FILAMENT)
    if not BUNDLE.is_file():
        raise SliceError(f"Missing trusted vendor bundle: {BUNDLE}")
    with BUNDLE.open("rb") as source:
        raw = source.read(1024 * 1024 + 1)
    require("vendor bundle SHA-256", hashlib.sha256(raw).hexdigest(), BUNDLE_SHA256)
    bundle = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    bundle.read_string(raw.decode("utf-8"))
    require("vendor bundle version", bundle.get("vendor", "config_version", fallback=None), BUNDLE_VERSION)
    settings: dict[str, str] = {}
    visited: set[str] = set()

    def inherit(kind: str, name: str) -> None:
        section = f"{kind}:{name}"
        if section in visited:
            return
        if section not in bundle:
            raise SliceError(f"Missing vendor preset: {section}")
        visited.add(section)
        fields = dict(bundle[section])
        for parent in fields.pop("inherits", "").split(";"):
            if parent.strip():
                inherit(kind, parent.strip())
        settings.update(fields)

    inherit("printer", machine)
    inherit("print", process)
    inherit("filament", filament)
    settings.pop("compatible_printers_condition", None)
    settings["binary_gcode"] = "0"
    verify_identity(settings)
    return "".join(f"{key} = {value}\n" for key, value in sorted(settings.items())).encode()


def run_slicer(work: Path, model: Path, timeout_s: float) -> str:
    env = {"HOME": str(work), "LC_ALL": "C", "PATH": "/usr/bin:/bin", "TMPDIR": str(work)}
    if not ENGINE.is_file():
        raise SliceError(f"Missing local PrusaSlicer: {ENGINE}")
    try:
        info = subprocess.run(
            [ENGINE, "--help"], cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, check=True, timeout=timeout_s,
        )
        version = info.stdout.partition(b"\n")[0].decode("ascii").partition(" ")[0]
        require("PrusaSlicer version", version.partition("+")[0], f"PrusaSlicer-{VERSION}")
        subprocess.run(
            [ENGINE, "--datadir", "data", "--config-compatibility", "disable", "--load", "preset.ini",
             "--no-binary-gcode", "--export-gcode", "--output", "job.gcode", model.name],
            cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=True, timeout=timeout_s,
        )
        return version
    except subprocess.TimeoutExpired as exc:
        raise SliceError(f"PrusaSlicer timed out after {timeout_s:g} seconds") from exc
    except subprocess.CalledProcessError as exc:
        raise SliceError(f"PrusaSlicer failed with exit code {exc.returncode}") from exc
