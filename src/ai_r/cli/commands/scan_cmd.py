"""Publication privacy scan CLI."""

import argparse
import json
from pathlib import Path

from ai_r.privacy_scan import scan


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the offline, counts-only publication check."""
    parser = subparsers.add_parser("scan", help="Check local UTF-8 files before publication.")
    parser.add_argument("path", type=Path)
    parser.add_argument("--terms-file", type=Path, help="UTF-8 file of private terms, one per line.")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=_run)


def _run(args: argparse.Namespace) -> int:
    result = scan(args.path, args.terms_file)
    data = {"files_scanned": result.files_scanned, "findings": result.findings,
            "incomplete": result.incomplete}
    if args.json:
        print(json.dumps(data, sort_keys=True))
    else:
        print(f"Files scanned: {result.files_scanned}")
        for label, counts in (("Findings", result.findings), ("Incomplete", result.incomplete)):
            print(f"{label}: {sum(counts.values())}")
            for kind, count in sorted(counts.items()):
                print(f"  {kind}: {count}")
    return result.code
