"""wedge command-line entrypoint: scan | settle | backup | report."""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from wedge.calibration import compute_report, format_report
from wedge.db import connect, init_db
from wedge.paper import ScanSummary, run_scan
from wedge.runtime import (
    LOCK_POLL_INTERVAL_SECONDS,
    LOCK_WAIT_TIMEOUT_SECONDS,
    backup_database,
    configure_logging,
    flock_with_wait,
    lock_path_for_db,
    non_blocking_flock,
)
from wedge.settle import SettleSummary, run_settlement

logger = logging.getLogger("wedge.cli")


def _log_struct(log: logging.Logger, level: int, event: str, **fields: Any) -> None:
    log.log(level, "%s %s", event, json.dumps(fields, sort_keys=True, default=str))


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


def _log_lock_busy(command: str, args: argparse.Namespace, lock_path: Path) -> None:
    _log_struct(
        logger,
        logging.WARNING,
        "command_lock_busy",
        command=command,
        db=args.db,
        lock_file=str(lock_path),
        detail="another instance is already running",
    )
    print(
        f"wedge {command}: lock busy ({lock_path}); "
        "another instance is already running; exiting"
    )


def cmd_scan(args: argparse.Namespace) -> int:
    _ensure_db_parent(args.db)
    configure_logging()
    lock_path = lock_path_for_db(args.db)
    with non_blocking_flock(lock_path) as acquired:
        if not acquired:
            _log_lock_busy("scan", args, lock_path)
            return 0
        conn = connect(Path(args.db).expanduser() if args.db != ":memory:" else args.db)
        try:
            init_db(conn)
            summary: ScanSummary = run_scan(
                conn,
                interval_minutes=args.interval_minutes,
            )
        finally:
            conn.close()
        _log_struct(
            logger,
            logging.INFO,
            "scan_complete",
            scan_bucket=summary.scan_bucket,
            markets_seen=summary.markets_seen,
            markets_scanned=summary.markets_scanned,
            brackets_logged=summary.brackets_logged,
            fills_updated=summary.fills_updated,
            new_orders_placed=summary.new_orders_placed,
            unsupported_events_skipped=summary.unsupported_events_skipped,
        )
        if summary.markets_seen == 0:
            _log_struct(
                logger,
                logging.WARNING,
                "scan_zero_markets",
                active_markets=0,
                markets_seen=summary.markets_seen,
                scan_bucket=summary.scan_bucket,
                detail="0 active markets",
            )
    print(
        f"wedge scan {summary.scan_bucket}: "
        f"markets seen: {summary.markets_seen}, "
        f"markets scanned: {summary.markets_scanned}, "
        f"brackets logged: {summary.brackets_logged}, "
        f"fills updated: {summary.fills_updated}, "
        f"new orders placed: {summary.new_orders_placed}"
    )
    if summary.markets_seen == 0:
        print("WARNING: wedge scan saw 0 active markets")
    return 0


def _format_pnl(value: Decimal) -> str:
    if value < 0:
        return f"-${-value:.2f}"
    return f"${value:.2f}"


def cmd_settle(args: argparse.Namespace) -> int:
    _ensure_db_parent(args.db)
    configure_logging()
    lock_path = lock_path_for_db(args.db)
    with flock_with_wait(
        lock_path,
        timeout_seconds=LOCK_WAIT_TIMEOUT_SECONDS,
        poll_interval_seconds=LOCK_POLL_INTERVAL_SECONDS,
    ) as acquired:
        if not acquired:
            _log_lock_busy("settle", args, lock_path)
            return 1
        conn = connect(Path(args.db).expanduser() if args.db != ":memory:" else args.db)
        try:
            init_db(conn)
            summary: SettleSummary = run_settlement(conn)
        finally:
            conn.close()
        _log_struct(
            logger,
            logging.INFO,
            "settle_complete",
            markets_checked=summary.markets_checked,
            markets_newly_settled=summary.markets_newly_settled,
            brackets_graded=summary.brackets_graded,
            resolution_mismatches=summary.resolution_mismatches,
            paper_trade_wins=summary.paper_trade_wins,
            paper_trade_losses=summary.paper_trade_losses,
            net_pnl_usd=str(summary.net_pnl_usd),
        )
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


def cmd_backup(args: argparse.Namespace) -> int:
    _ensure_db_parent(args.db)
    configure_logging()
    if args.db == ":memory:" or args.db.startswith("file:"):
        print("wedge backup: cannot back up an in-memory or URI database")
        return 2

    source_path = Path(args.db).expanduser()
    lock_path = lock_path_for_db(args.db)
    with flock_with_wait(
        lock_path,
        timeout_seconds=LOCK_WAIT_TIMEOUT_SECONDS,
        poll_interval_seconds=LOCK_POLL_INTERVAL_SECONDS,
    ) as acquired:
        if not acquired:
            _log_lock_busy("backup", args, lock_path)
            return 1
        conn = connect(source_path)
        try:
            init_db(conn)
        finally:
            conn.close()

        backup_dir_arg = getattr(args, "backup_dir", None)
        backup_dir = (
            Path(backup_dir_arg).expanduser()
            if backup_dir_arg
            else source_path.parent / "backups"
        )
        result = backup_database(source_path, backup_dir)
        _log_struct(
            logger,
            logging.INFO,
            "backup_complete",
            source=str(source_path),
            backup=str(result.backup_path),
            pruned=len(result.pruned),
        )
    print(
        f"wedge backup: snapshot {result.backup_path} "
        f"(pruned {len(result.pruned)} old backups)"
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

    p_backup = sub.add_parser(
        "backup", help="snapshot the SQLite database and prune old backups"
    )
    p_backup.add_argument(
        "--db",
        default="data/wedge.db",
        help="path to SQLite database (default: data/wedge.db)",
    )
    p_backup.add_argument(
        "--backup-dir",
        default=None,
        help="snapshot directory (default: <db parent>/backups)",
    )
    p_backup.set_defaults(func=cmd_backup)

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
