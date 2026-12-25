import logging
from logging.handlers import RotatingFileHandler
import os
import plistlib
import sqlite3
from datetime import date, timedelta
from pathlib import Path
import threading
import time

import pytest

from wedge import cli, runtime
from wedge.cli import build_parser, main
from wedge.config import PROJECT_ROOT
from wedge.paper import ScanSummary
from wedge.runtime import (
    LOG_BACKUP_COUNT,
    LOG_MAX_BYTES,
    backup_database,
    flock_with_wait,
    lock_path_for_db,
    non_blocking_flock,
)
from wedge.settle import SettleSummary


def _make_marker_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE marker (value TEXT NOT NULL)")
        conn.execute("INSERT INTO marker (value) VALUES ('copied')")
        conn.commit()
    finally:
        conn.close()


def _enable_explicit_test_file_logging(monkeypatch, log_path: Path) -> None:
    """Make CLI logging write to an explicit temp file during pytest."""

    def _configure(*args, **kwargs):
        return runtime.configure_logging(log_path, *args, **kwargs)

    monkeypatch.setattr(cli, "configure_logging", _configure)


def test_backup_parser_defaults_and_options():
    args = build_parser().parse_args(["backup"])
    assert args.command == "backup"
    assert args.db == "data/wedge.db"
    assert args.backup_dir is None
    assert args.func is cli.cmd_backup

    args = build_parser().parse_args(
        ["backup", "--db", "/tmp/custom.db", "--backup-dir", "/tmp/backups"]
    )
    assert args.db == "/tmp/custom.db"
    assert args.backup_dir == "/tmp/backups"


def test_scan_exits_cleanly_when_lock_busy(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "nested" / "wedge.db"
    lock_path = lock_path_for_db(db_path)
    log_path = tmp_path / "logs" / "wedge.log"
    monkeypatch.setattr(runtime.config, "LOG_PATH", log_path)
    _enable_explicit_test_file_logging(monkeypatch, log_path)

    def fail_scan(*args, **kwargs):
        raise AssertionError("run_scan should not run while the lock is held")

    monkeypatch.setattr(cli, "run_scan", fail_scan)

    with non_blocking_flock(lock_path) as acquired:
        assert acquired is True
        assert main(["scan", "--db", str(db_path)]) == 0

    out = capsys.readouterr().out
    assert "lock busy" in out
    assert "another instance" in out
    assert not db_path.exists()
    log_text = log_path.read_text(encoding="utf-8")
    assert "command_lock_busy" in log_text
    assert '"command": "scan"' in log_text


@pytest.mark.parametrize("command", ["settle", "backup"])
def test_settle_and_backup_return_nonzero_when_lock_wait_times_out(
    tmp_path, monkeypatch, capsys, command
):
    db_path = tmp_path / "data" / "wedge.db"
    _make_marker_db(db_path)
    lock_path = lock_path_for_db(db_path)
    log_path = tmp_path / "logs" / "wedge.log"
    monkeypatch.setattr(runtime.config, "LOG_PATH", log_path)
    _enable_explicit_test_file_logging(monkeypatch, log_path)
    monkeypatch.setattr(cli, "LOCK_WAIT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(cli, "LOCK_POLL_INTERVAL_SECONDS", 0.01)

    def fail_settle(*args, **kwargs):
        raise AssertionError("run_settlement should not run while lock times out")

    def fail_backup(*args, **kwargs):
        raise AssertionError("backup_database should not run while lock times out")

    monkeypatch.setattr(cli, "run_settlement", fail_settle)
    monkeypatch.setattr(cli, "backup_database", fail_backup)

    with non_blocking_flock(lock_path) as acquired:
        assert acquired is True
        assert main([command, "--db", str(db_path)]) == 1

    out = capsys.readouterr().out
    assert "lock busy" in out
    log_text = log_path.read_text(encoding="utf-8")
    assert "command_lock_busy" in log_text
    assert f'"command": "{command}"' in log_text


def test_flock_with_wait_acquires_after_lock_released(tmp_path):
    lock_path = tmp_path / "wedge.db.lock"
    released = threading.Event()

    def hold_briefly():
        with non_blocking_flock(lock_path) as acquired:
            assert acquired is True
            released.set()
            time.sleep(0.08)

    thread = threading.Thread(target=hold_briefly)
    thread.start()
    released.wait(timeout=1.0)

    try:
        with flock_with_wait(
            lock_path, timeout_seconds=1.0, poll_interval_seconds=0.01
        ) as acquired:
            assert acquired is True
    finally:
        thread.join(timeout=1.0)


def test_settle_waits_for_lock_then_succeeds(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "data" / "wedge.db"
    lock_path = lock_path_for_db(db_path)
    log_path = tmp_path / "logs" / "wedge.log"
    monkeypatch.setattr(runtime.config, "LOG_PATH", log_path)
    _enable_explicit_test_file_logging(monkeypatch, log_path)
    monkeypatch.setattr(cli, "LOCK_WAIT_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(cli, "LOCK_POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(
        cli,
        "run_settlement",
        lambda conn, **kwargs: SettleSummary(graded_at="2026-12-25T17:00:00Z"),
    )

    released = threading.Event()

    def hold_briefly():
        with non_blocking_flock(lock_path) as acquired:
            assert acquired is True
            released.set()
            time.sleep(0.05)

    thread = threading.Thread(target=hold_briefly)
    thread.start()
    released.wait(timeout=1.0)
    try:
        assert main(["settle", "--db", str(db_path)]) == 0
    finally:
        thread.join(timeout=1.0)

    assert "wedge settle:" in capsys.readouterr().out


def test_configure_logging_uses_rotating_file_handler(tmp_path):
    log_path = tmp_path / "logs" / "wedge.log"
    wedge_logger = runtime.configure_logging(log_path)
    managed = [
        h for h in wedge_logger.handlers if getattr(h, "_wedge_managed_file_handler", False)
    ]
    assert len(managed) == 1
    handler = managed[0]
    assert isinstance(handler, RotatingFileHandler)
    assert handler.maxBytes == LOG_MAX_BYTES == 5_000_000
    assert handler.backupCount == LOG_BACKUP_COUNT == 3


def test_scan_zero_markets_logs_warning_to_file_and_caplog(
    tmp_path, monkeypatch, capsys, caplog
):
    db_path = tmp_path / "wedge.db"
    log_path = tmp_path / "logs" / "wedge.log"
    monkeypatch.setattr(runtime.config, "LOG_PATH", log_path)
    _enable_explicit_test_file_logging(monkeypatch, log_path)

    def fake_run_scan(conn, *, interval_minutes=30, **kwargs):
        return ScanSummary(
            scan_bucket="2026-12-22T17:00:00Z",
            scanned_at="2026-12-22T17:00:01Z",
            markets_seen=0,
        )

    monkeypatch.setattr(cli, "run_scan", fake_run_scan)

    with caplog.at_level(logging.WARNING, logger="wedge.cli"):
        assert main(["scan", "--db", str(db_path)]) == 0

    out = capsys.readouterr().out
    assert "markets seen: 0" in out
    assert "0 active markets" in out

    log_text = log_path.read_text(encoding="utf-8")
    assert "WARNING wedge.cli scan_zero_markets" in log_text
    assert '"active_markets": 0' in log_text
    assert any(
        record.levelno == logging.WARNING
        and "scan_zero_markets" in record.getMessage()
        for record in caplog.records
    )


def test_backup_database_creates_snapshot_and_prunes_older_than_14_days(tmp_path):
    source = tmp_path / "wedge.db"
    _make_marker_db(source)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    today = date(2026, 12, 22)
    old = backup_dir / "wedge_2026-12-07.db"  # 15 days old -> prune
    boundary = backup_dir / "wedge_2026-12-08.db"  # 14 days old -> keep
    unrelated = backup_dir / "notes.txt"
    old.write_text("old", encoding="utf-8")
    boundary.write_text("boundary", encoding="utf-8")
    unrelated.write_text("notes", encoding="utf-8")

    result = backup_database(source, backup_dir, day=today)

    assert result.backup_path == backup_dir / "wedge_2026-12-22.db"
    assert result.backup_path.exists()
    assert result.pruned == (old,)
    assert not old.exists()
    assert boundary.exists()
    assert unrelated.exists()

    snap = sqlite3.connect(result.backup_path)
    try:
        rows = snap.execute("SELECT value FROM marker").fetchall()
    finally:
        snap.close()
    assert rows == [("copied",)]


def test_cmd_backup_cli_writes_snapshot_and_prunes_old_files(
    tmp_path, monkeypatch, capsys
):
    db_path = tmp_path / "data" / "wedge.db"
    _make_marker_db(db_path)
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True)

    today = date.today()
    old = backup_dir / f"wedge_{(today - timedelta(days=15)).isoformat()}.db"
    old.write_text("old", encoding="utf-8")
    log_path = tmp_path / "logs" / "wedge.log"
    monkeypatch.setattr(runtime.config, "LOG_PATH", log_path)
    _enable_explicit_test_file_logging(monkeypatch, log_path)

    assert main(["backup", "--db", str(db_path)]) == 0

    out = capsys.readouterr().out
    snapshot = backup_dir / f"wedge_{today.isoformat()}.db"
    assert snapshot.exists()
    assert snapshot.name in out
    assert "pruned 1 old backups" in out
    assert not old.exists()
    assert "backup_complete" in log_path.read_text(encoding="utf-8")

    snap = sqlite3.connect(snapshot)
    try:
        rows = snap.execute("SELECT value FROM marker").fetchall()
    finally:
        snap.close()
    assert rows == [("copied",)]


def test_launchd_plists_and_install_script_match_ops_requirements():
    ops_dir = PROJECT_ROOT / "ops"
    wedge_bin = str(PROJECT_ROOT / ".venv" / "bin" / "wedge")
    project_dir = str(PROJECT_ROOT)

    scan = plistlib.loads(
        (ops_dir / "com.weather-edge.scan.plist").read_bytes()
    )
    assert scan["Label"] == "com.weather-edge.scan"
    assert scan["StartInterval"] == 1800
    assert scan["RunAtLoad"] is True
    assert scan["WorkingDirectory"] == project_dir
    assert scan["ProgramArguments"][0] == wedge_bin
    assert "scan" in scan["ProgramArguments"]

    settle = plistlib.loads(
        (ops_dir / "com.weather-edge.settle.plist").read_bytes()
    )
    assert settle["Label"] == "com.weather-edge.settle"
    assert settle["StartCalendarInterval"] == {"Hour": 17, "Minute": 0}
    assert settle["WorkingDirectory"] == project_dir
    shell_args = settle["ProgramArguments"]
    assert shell_args[:2] == ["/bin/sh", "-c"]
    assert "settle" in shell_args[2]
    assert "backup" in shell_args[2]
    assert "&&" in shell_args[2]
    assert wedge_bin in shell_args[2]

    install_script = ops_dir / "install_launchd.sh"
    script_text = install_script.read_text(encoding="utf-8")
    assert "com.weather-edge.scan" in script_text
    assert "com.weather-edge.settle" in script_text
    assert project_dir in script_text
    assert "launchctl bootstrap" in script_text
    assert os.access(install_script, os.X_OK)
