import sqlite3
from decimal import Decimal

import pytest

from wedge import cli
from wedge.cli import build_parser, main
from wedge.db import (
    connect,
    get_or_create_scan,
    init_db,
    insert_bracket,
    insert_market,
    insert_paper_order,
    insert_scan_row,
    insert_settlement,
)
from wedge.paper import ScanSummary
from wedge.settle import SettleSummary


def test_no_command_exits_with_usage_error(capsys):
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2
    assert "usage: wedge" in capsys.readouterr().err


def test_unknown_command_exits_with_usage_error():
    with pytest.raises(SystemExit) as exc:
        main(["bogus"])
    assert exc.value.code == 2


def test_parser_prog_name():
    assert build_parser().prog == "wedge"


def test_scan_parser_defaults():
    args = build_parser().parse_args(["scan"])
    assert args.command == "scan"
    assert args.db == "data/wedge.db"
    assert args.interval_minutes == 30
    assert args.func is cli.cmd_scan


def test_settle_parser_defaults():
    args = build_parser().parse_args(["settle"])
    assert args.command == "settle"
    assert args.db == "data/wedge.db"
    assert args.func is cli.cmd_settle


def test_settle_parser_accepts_db():
    args = build_parser().parse_args(["settle", "--db", "/tmp/custom.db"])
    assert args.db == "/tmp/custom.db"


def test_report_parser_defaults():
    args = build_parser().parse_args(["report"])
    assert args.command == "report"
    assert args.db == "data/wedge.db"
    assert args.seed == 42
    assert args.func is cli.cmd_report


def test_report_parser_accepts_db_and_seed():
    args = build_parser().parse_args(
        ["report", "--db", "/tmp/custom.db", "--seed", "7"]
    )
    assert args.db == "/tmp/custom.db"
    assert args.seed == 7


def test_scan_parser_accepts_db_and_interval():
    args = build_parser().parse_args(
        ["scan", "--db", "/tmp/custom.db", "--interval-minutes", "15"]
    )
    assert args.db == "/tmp/custom.db"
    assert args.interval_minutes == 15


@pytest.mark.parametrize("bad", ["0", "-5", "abc"])
def test_scan_parser_rejects_non_positive_interval(bad, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["scan", "--interval-minutes", bad])
    assert exc.value.code == 2
    assert "interval-minutes" in capsys.readouterr().err


def test_cmd_scan_initializes_db_runs_scan_and_prints_summary(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "nested" / "wedge.db"
    captured = {}

    def fake_run_scan(conn, *, interval_minutes=30, **kwargs):
        captured["interval_minutes"] = interval_minutes
        captured["tables"] = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        return ScanSummary(
            scan_bucket="2026-12-21T23:30:00Z",
            scanned_at="2026-12-21T23:47:00Z",
            markets_seen=3,
            markets_scanned=2,
            brackets_logged=22,
            fills_updated=4,
            new_orders_placed=1,
        )

    monkeypatch.setattr(cli, "run_scan", fake_run_scan)

    assert main(["scan", "--db", str(db_path), "--interval-minutes", "15"]) == 0
    out = capsys.readouterr().out
    assert "2026-12-21T23:30:00Z" in out
    assert "markets seen: 3" in out
    assert "markets scanned: 2" in out
    assert "brackets logged: 22" in out
    assert "fills updated: 4" in out
    assert "new orders placed: 1" in out

    assert captured["interval_minutes"] == 15
    assert {"markets", "brackets", "scans", "scan_rows", "paper_orders"} <= captured["tables"]
    assert db_path.exists()
    # schema persisted to disk
    disk_conn = sqlite3.connect(db_path)
    try:
        version = disk_conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == 1
    finally:
        disk_conn.close()


def test_cmd_settle_initializes_db_runs_settlement_and_prints_summary(
    tmp_path, monkeypatch, capsys
):
    db_path = tmp_path / "nested" / "wedge.db"
    captured = {}

    def fake_run_settlement(conn, **kwargs):
        captured["tables"] = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        return SettleSummary(
            graded_at="2026-12-22T12:00:00Z",
            markets_checked=3,
            markets_newly_settled=2,
            brackets_graded=22,
            resolution_mismatches=1,
            paper_trade_wins=1,
            paper_trade_losses=2,
            net_pnl_usd=Decimal("2.75"),
        )

    monkeypatch.setattr(cli, "run_settlement", fake_run_settlement)

    assert main(["settle", "--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "markets checked: 3" in out
    assert "markets newly settled: 2" in out
    assert "brackets graded: 22" in out
    assert "resolution mismatches: 1" in out
    assert "paper trade wins: 1" in out
    assert "paper trade losses: 2" in out
    assert "net P&L: $2.75" in out

    assert {"markets", "brackets", "observations", "settlements", "paper_orders"} <= captured["tables"]
    assert db_path.exists()


def test_cmd_settle_formats_negative_net_pnl(tmp_path, monkeypatch, capsys):
    def fake_run_settlement(conn, **kwargs):
        return SettleSummary(
            graded_at="2026-12-22T12:00:00Z",
            markets_checked=1,
            markets_newly_settled=1,
            brackets_graded=11,
            paper_trade_wins=0,
            paper_trade_losses=1,
            net_pnl_usd=Decimal("-1.05"),
        )

    monkeypatch.setattr(cli, "run_settlement", fake_run_settlement)
    assert main(["settle", "--db", str(tmp_path / "wedge.db")]) == 0
    out = capsys.readouterr().out
    assert "net P&L: -$1.05" in out


def test_cmd_report_empty_db_initializes_and_prints_graceful_scorecard(
    tmp_path, capsys
):
    db_path = tmp_path / "nested" / "wedge.db"

    assert main(["report", "--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "no settled markets" in out
    assert "Settled markets: 0" in out
    assert "Graded scan rows: 0" in out
    assert "Brier score" in out
    assert "Log loss" in out
    assert "Reliability" in out
    assert "Cluster bootstrap" in out
    assert "Paper trading" in out
    assert "Edge buckets" in out
    assert "Diagnostics" in out
    assert "Resolution mismatches: 0" in out
    assert "n/a" in out

    assert db_path.exists()
    disk_conn = sqlite3.connect(db_path)
    try:
        version = disk_conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == 1
    finally:
        disk_conn.close()


def test_cmd_report_passes_seed_and_initializes_schema(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "wedge.db"
    real_compute = cli.compute_report
    captured = {}

    def fake_compute(conn, *, seed=42, **kwargs):
        captured["seed"] = seed
        captured["tables"] = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        return real_compute(conn, seed=seed, **kwargs)

    monkeypatch.setattr(cli, "compute_report", fake_compute)

    assert main(["report", "--db", str(db_path), "--seed", "9"]) == 0
    out = capsys.readouterr().out
    assert "seed=9" in out
    assert captured["seed"] == 9
    assert {
        "markets",
        "brackets",
        "scans",
        "forecast_runs",
        "scan_rows",
        "paper_orders",
        "settlements",
    } <= captured["tables"]


def test_cmd_report_prints_full_scorecard_for_settled_market(tmp_path, capsys):
    db_path = tmp_path / "settled.db"
    conn = connect(db_path)
    try:
        init_db(conn)
        market_id = insert_market(
            conn,
            event_id="cli-report-event",
            city="New York",
            icao="KLGA",
            target_date_local="2026-12-21",
            unit="F",
            rules_text="rules",
            rules_hash="hash",
            resolution_ok=True,
        )
        bracket_id = insert_bracket(
            conn,
            market_id=market_id,
            token_id_yes="cli-report-token",
            label="50°F to 51°F",
            low=50,
            high=51,
            kind="closed",
        )
        scan_id = get_or_create_scan(
            conn,
            market_id=market_id,
            scan_bucket="2026-12-21T22:30:00Z",
            scanned_at="2026-12-21T22:30:00Z",
        )
        row_id = insert_scan_row(
            conn,
            scan_id=scan_id,
            bracket_id=bracket_id,
            p_model=0.8,
            best_bid=Decimal("0.49"),
            best_ask=Decimal("0.51"),
            mid=Decimal("0.50"),
            spread=Decimal("0.02"),
            depth_at_bid=Decimal("10"),
            qualifies=True,
        )
        insert_paper_order(
            conn,
            scan_row_id=row_id,
            limit_price=Decimal("0.50"),
            shares=Decimal("10"),
            status="filled",
            created_at="2026-12-21T22:00:00Z",
            filled_at="2026-12-21T22:30:00Z",
            fill_basis="test",
        )
        insert_settlement(
            conn,
            bracket_id=bracket_id,
            outcome="yes",
            observed_high=50.0,
            graded_at="2026-12-22T12:00:00Z",
        )
    finally:
        conn.close()

    assert main(["report", "--db", str(db_path), "--seed", "5"]) == 0
    out = capsys.readouterr().out
    assert "Settled markets: 1" in out
    assert "Graded scan rows: 1" in out
    assert "Brier score" in out
    assert "seed=5" in out
    assert "Paper trading" in out
    assert "Total orders: 1" in out
    assert "fill rate: 100.00%" in out
    assert "Realized net P&L: $5.00" in out
    assert "Resolution mismatches: 0" in out
