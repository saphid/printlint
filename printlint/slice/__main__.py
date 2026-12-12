"""Run a single local export without modifying the primary CLI."""

import argparse
import json
import sys

from . import SliceError, export_stl


def main() -> int:
    parser = argparse.ArgumentParser(description="Export one grounded STL to a new local job directory. No printer connection.")
    parser.add_argument("source")
    parser.add_argument("destination")
    parser.add_argument("--printer", required=True, help="printlint printer key")
    parser.add_argument("--machine", required=True, help="vendor printer preset name")
    parser.add_argument("--process", required=True, help="vendor print preset name")
    parser.add_argument("--filament", required=True, help="vendor filament preset name")
    parser.add_argument("--timeout-s", type=float, default=120)
    try:
        manifest = export_stl(**vars(parser.parse_args()))
    except SliceError as exc:
        print(f"Slice failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(manifest, indent=2))
    return 0 if manifest["status"] == "verified" else 3


if __name__ == "__main__":
    sys.exit(main())
