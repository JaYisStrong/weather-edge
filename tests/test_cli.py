import sqlite3

import pytest

from wedge import cli
from wedge.cli import build_parser, main
from wedge.paper import ScanSummary


@pytest.mark.parametrize("command", ["settle", "report"])
def test_stub_subcommand_runs(command, capsys):
    assert main([command]) == 0
    out = capsys.readouterr().out
    assert f"wedge {command}: not implemented yet" in out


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
