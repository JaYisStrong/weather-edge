"""wedge command-line entrypoint: scan | settle | report."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from wedge.calibration import compute_report, format_report
from wedge.db import connect, init_db
from wedge.paper import ScanSummary, run_scan
from wedge.settle import SettleSummary, run_settlement


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a positive integer: {value!r}") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer: {value!r}")
    return parsed


def _ensure_db_parent(db_path: str) -> None:
    if db_path == ":memory:" or db_path.startswith("file:"):
        return
    Path(db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)


def cmd_scan(args: argparse.Namespace) -> int:
    _ensure_db_parent(args.db)
    conn = connect(Path(args.db).expanduser() if args.db != ":memory:" else args.db)
    try:
        init_db(conn)
        summary: ScanSummary = run_scan(
            conn,
            interval_minutes=args.interval_minutes,
        )
    finally:
        conn.close()
    print(
        f"wedge scan {summary.scan_bucket}: "
        f"markets seen: {summary.markets_seen}, "
        f"markets scanned: {summary.markets_scanned}, "
        f"brackets logged: {summary.brackets_logged}, "
        f"fills updated: {summary.fills_updated}, "
        f"new orders placed: {summary.new_orders_placed}"
    )
    return 0


def _format_pnl(value: Decimal) -> str:
    if value < 0:
        return f"-${-value:.2f}"
    return f"${value:.2f}"


def cmd_settle(args: argparse.Namespace) -> int:
    _ensure_db_parent(args.db)
    conn = connect(Path(args.db).expanduser() if args.db != ":memory:" else args.db)
    try:
        init_db(conn)
        summary: SettleSummary = run_settlement(conn)
    finally:
        conn.close()
    print(
        "wedge settle: "
        f"markets checked: {summary.markets_checked}, "
        f"markets newly settled: {summary.markets_newly_settled}, "
        f"brackets graded: {summary.brackets_graded}, "
        f"resolution mismatches: {summary.resolution_mismatches}, "
        f"paper trade wins: {summary.paper_trade_wins}, "
        f"paper trade losses: {summary.paper_trade_losses}, "
        f"net P&L: {_format_pnl(summary.net_pnl_usd)}"
    )
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    _ensure_db_parent(args.db)
    conn = connect(Path(args.db).expanduser() if args.db != ":memory:" else args.db)
    try:
        init_db(conn)
        report = compute_report(conn, seed=args.seed)
    finally:
        conn.close()
    print(format_report(report))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wedge", description="weather-edge CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="scan markets for paper-trade signals")
    p_scan.add_argument(
        "--db",
        default="data/wedge.db",
        help="path to SQLite database (default: data/wedge.db)",
    )
    p_scan.add_argument(
        "--interval-minutes",
        type=_positive_int,
        default=30,
        help="scan bucket interval in minutes (default: 30)",
    )
    p_scan.set_defaults(func=cmd_scan)

    p_settle = sub.add_parser("settle", help="settle open paper positions")
    p_settle.add_argument(
        "--db",
        default="data/wedge.db",
        help="path to SQLite database (default: data/wedge.db)",
    )
    p_settle.set_defaults(func=cmd_settle)

    p_report = sub.add_parser("report", help="report paper-trading performance")
    p_report.add_argument(
        "--db",
        default="data/wedge.db",
        help="path to SQLite database (default: data/wedge.db)",
    )
    p_report.add_argument(
        "--seed",
        type=int,
        default=42,
        help="deterministic bootstrap RNG seed (default: 42)",
    )
    p_report.set_defaults(func=cmd_report)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
