"""Generate a local build sheet or record one observation."""

import argparse
import sys

from . import build_sheet


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            raise argparse.ArgumentError(self, "record one action per invocation; do not repeat this option")
        setattr(namespace, self.dest, True if self.nargs == 0 else values)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m printlint.assembly",
        description="Create or resume an illustrated, printable sheet. Record at most one action per invocation. No printer control.",
    )
    parser.add_argument("submission", help="directory containing submission.json")
    parser.add_argument("build", help="private build directory outside the submission")
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--counts", action=_Once, nargs=3, metavar=("FILE", "USABLE", "FAILED"), help="set absolute print totals, not increments"
    )
    action.add_argument("--hardware", action=_Once, choices=("ready", "pending"), help="confirm or retract all listed hardware")
    action.add_argument(
        "--fit", action=_Once, choices=("pending", "failed", "assembled"), help="record a physical fit observation or undo it"
    )
    action.add_argument("--restart", action=_Once, nargs=0, help="discard all confirmations and start pending with the current inputs")
    args = parser.parse_args()
    try:
        counts = None
        if args.counts:
            name, good, failed = args.counts
            counts = (name, int(good), int(failed))
        sheet = build_sheet(
            args.submission,
            args.build,
            counts=counts,
            fit=args.fit,
            restart=bool(args.restart),
            hardware=None if args.hardware is None else args.hardware == "ready",
        )
    except (ValueError, OSError) as error:
        parser.error(str(error))
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="backslashreplace")
    print(sheet.path)
    for part in sheet.submission.parts:
        usable, failures = sheet.counts[part.file]
        print(f"{part.file!r}: {usable}/{part.quantity} usable, {failures} failed")
    if sheet.submission.hardware_items:
        print("Hardware:", "ready" if sheet.hardware_ready else "pending")
    print("Fit:", sheet.fit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
