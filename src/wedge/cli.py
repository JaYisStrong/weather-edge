"""wedge command-line entrypoint: scan | settle | report."""

from __future__ import annotations

import argparse
from collections.abc import Sequence


def _stub(name: str, phase: str) -> int:
    print(f"wedge {name}: not implemented yet ({phase})")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    return _stub("scan", "Phase 2+")


def cmd_settle(args: argparse.Namespace) -> int:
    return _stub("settle", "Phase 3+")


def cmd_report(args: argparse.Namespace) -> int:
    return _stub("report", "later phase")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wedge", description="weather-edge CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="scan markets for paper-trade signals")
    p_scan.set_defaults(func=cmd_scan)

    p_settle = sub.add_parser("settle", help="settle open paper positions")
    p_settle.set_defaults(func=cmd_settle)

    p_report = sub.add_parser("report", help="report paper-trading performance")
    p_report.set_defaults(func=cmd_report)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
