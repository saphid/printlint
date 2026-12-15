"""Offline CLI independent of the project's create, resume and job commands."""

import argparse
import json
from pathlib import Path

from ...geometry.build_volume import MAX_VOLUME_BYTES
from ..handoff import _directory, _plain
from . import describe, placement
from ._volumes import NAMES


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            raise argparse.ArgumentError(self, "specify each option only once")
        setattr(namespace, self.dest, values)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m printlint.project.placement", allow_abbrev=False,
        description="Check each print STL separately. No slicing, machine qualification or printer access.",
    )
    commands = parser.add_subparsers(dest="action", required=True)
    create = commands.add_parser("create", allow_abbrev=False, help="check a saved box or Folio in a new folder")
    create.add_argument("source", type=Path, help="existing project, read only")
    create.add_argument("directory", type=Path, help="new folder outside the project")
    bed = create.add_mutually_exclusive_group(required=True)
    bed.add_argument("--volume", action=_Once, choices=NAMES, help="named geometry only")
    bed.add_argument("--volume-file", action=_Once, type=Path, help="v1 UTF-8 JSON, at most 16 KiB")
    create.add_argument("--mode", action=_Once, choices=("fixed", "translate", "yaw"), help="default: yaw")
    verify = commands.add_parser("verify", allow_abbrev=False, help="recheck a portable folder and replay its poses")
    verify.add_argument("directory", type=Path)
    verify.add_argument("--source", type=Path, action=_Once, help="also compare with this existing project")
    for command in (create, verify):
        command.add_argument("--json", action="store_true", help="write the checked record as JSON")
    args = parser.parse_args(argv)
    try:
        if args.action == "verify":
            report = placement(args.directory, source=args.source, verify=True)
        else:
            definition = None
            if args.volume_file is not None:
                _directory(args.volume_file.parent)
                _plain(args.volume_file)
                with args.volume_file.open("rb") as stream:
                    definition = stream.read(MAX_VOLUME_BYTES + 1)
            report = placement(args.directory, source=args.source, volume=args.volume, definition=definition, mode=args.mode)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(describe(report), end="")
    return 0 if report["status"] == "fits" else 1


if __name__ == "__main__":
    raise SystemExit(main())
