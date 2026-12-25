"""Runtime helpers: file logging, non-blocking locks, and SQLite backups.

All helpers in this module use only the Python standard library so the
scheduled CLI can run without additional dependencies.
"""

from __future__ import annotations

import errno
import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wedge import config

if TYPE_CHECKING:
    from wedge.stations import Station

_BACKUP_RE = re.compile(r"^wedge_(\d{4}-\d{2}-\d{2})\.db$")
_MANAGED_HANDLER_ATTR = "_wedge_managed_file_handler"
LOG_MAX_BYTES = 5_000_000
LOG_BACKUP_COUNT = 3
LOCK_WAIT_TIMEOUT_SECONDS = 90.0
LOCK_POLL_INTERVAL_SECONDS = 2.0


def log_struct(log: logging.Logger, level: int, event: str, **fields: Any) -> None:
    """Emit a structured JSON-suffixed log line."""
    log.log(level, "%s %s", event, json.dumps(fields, sort_keys=True, default=str))


def coerce_utc_datetime(now: datetime | str | None) -> datetime:
    """Coerce ``None``, ISO-8601 string, or datetime to an aware UTC datetime."""
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, str):
        raw = now[:-1] + "+00:00" if now.endswith("Z") else now
        dt = datetime.fromisoformat(raw)
    elif isinstance(now, datetime):
        dt = now
    else:
        raise TypeError(f"now must be datetime, str, or None; got {type(now).__name__}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def decode_json_array(raw: Any, field: str) -> list[Any]:
    """Decode a Gamma field that is either a JSON-encoded string or a list."""
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field} is not valid JSON: {raw!r}") from exc
    elif isinstance(raw, list):
        value = raw
    else:
        raise ValueError(
            f"{field} must be JSON string or list, got {type(raw).__name__}"
        )
    if not isinstance(value, list):
        raise ValueError(
            f"{field} must decode to a list, got {type(value).__name__}"
        )
    return value


def metar_hours_needed(
    station: Station,
    target_date_local: str | date,
    now_dt: datetime,
) -> int:
    """Choose enough recent METAR hours to cover the station-local target day."""
    target = (
        date.fromisoformat(target_date_local)
        if isinstance(target_date_local, str)
        else target_date_local
    )
    start_local = datetime.combine(target, dt_time.min, tzinfo=station.zone)
    start_utc = start_local.astimezone(timezone.utc)
    elapsed_hours = (now_dt - start_utc).total_seconds() / 3600.0
    if elapsed_hours <= 0:
        return 24
    return max(24, int(elapsed_hours) + 6)


class _UtcFormatter(logging.Formatter):
    converter = time.gmtime


def configure_logging(
    log_path: str | Path | None = None,
    *,
    level: int = logging.INFO,
) -> logging.Logger:
    """Attach the structured file handler to the ``wedge`` logger.

    The logger keeps propagating to the root logger so tests and callers can
    still observe records through ``caplog`` or their own handlers. Repeated
    calls reuse a handler for the same path and replace stale managed file
    handlers for different paths.

    Under pytest (``PYTEST_CURRENT_TEST`` set), the default log file handler
    is skipped unless an explicit ``log_path`` is supplied so test records do
    not pollute the production ``logs/wedge.log`` file.
    """
    wedge_logger = logging.getLogger("wedge")
    wedge_logger.setLevel(level)
    wedge_logger.propagate = True
    if log_path is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return wedge_logger

    path = Path(log_path if log_path is not None else config.LOG_PATH).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    resolved = str(path.resolve())

    for handler in list(wedge_logger.handlers):
        if not getattr(handler, _MANAGED_HANDLER_ATTR, False):
            continue
        if (
            isinstance(handler, RotatingFileHandler)
            and handler.baseFilename == resolved
        ):
            return wedge_logger
        wedge_logger.removeHandler(handler)
        handler.close()

    handler = RotatingFileHandler(
        path,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(
        _UtcFormatter(
            "%(asctime)sZ %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    setattr(handler, _MANAGED_HANDLER_ATTR, True)
    wedge_logger.addHandler(handler)
    wedge_logger.propagate = True
    return wedge_logger


def lock_path_for_db(db_path: str | Path) -> Path:
    """Return the lock file path guarding commands against one database."""
    raw = str(db_path)
    if raw == ":memory:":
        return Path(tempfile.gettempdir()) / f"wedge-memory-{os.getpid()}.lock"
    return Path(f"{Path(raw).expanduser()}.lock")


@contextmanager
def non_blocking_flock(lock_path: str | Path) -> Iterator[bool]:
    """Acquire an exclusive non-blocking ``flock`` on ``lock_path``.

    Yields ``True`` when the lock was acquired and ``False`` when another
    process already holds it. The lock file is intentionally left in place:
    unlinking a lock file while another process waits on its inode can break
    mutual exclusion.
    """
    path = Path(lock_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    acquired = False
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
        if acquired:
            try:
                handle.seek(0)
                handle.truncate()
                handle.write(f"{os.getpid()}\n")
                handle.flush()
            except OSError:
                pass
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


@contextmanager
def flock_with_wait(
    lock_path: str | Path,
    *,
    timeout_seconds: float = LOCK_WAIT_TIMEOUT_SECONDS,
    poll_interval_seconds: float = LOCK_POLL_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> Iterator[bool]:
    """Acquire an exclusive ``flock``, polling up to ``timeout_seconds``.

    Yields ``True`` when acquired and ``False`` if the lock remained busy for
    the full timeout window.
    """
    if timeout_seconds < 0:
        raise ValueError("timeout_seconds must be non-negative")
    if poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")

    path = Path(lock_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    acquired = False
    deadline = monotonic() + timeout_seconds
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            sleep(min(poll_interval_seconds, remaining))

        if acquired:
            try:
                handle.seek(0)
                handle.truncate()
                handle.write(f"{os.getpid()}\n")
                handle.flush()
            except OSError:
                pass
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


@dataclass(frozen=True, slots=True)
class BackupResult:
    """Outcome of one SQLite backup and retention pass."""

    backup_path: Path
    pruned: tuple[Path, ...] = ()


def backup_database(
    source_path: str | Path,
    backup_dir: str | Path,
    *,
    day: date | None = None,
    retention_days: int = config.BACKUP_RETENTION_DAYS,
) -> BackupResult:
    """Snapshot a SQLite database and prune snapshots older than retention.

    The snapshot uses SQLite's online backup API and is written to
    ``<backup_dir>/wedge_YYYY-MM-DD.db``. Only files matching that dated
    naming pattern are considered for pruning, based on their embedded date.
    """
    if retention_days < 0:
        raise ValueError("retention_days must be non-negative")

    source = Path(source_path).expanduser()
    if not source.exists():
        raise FileNotFoundError(f"source database does not exist: {source}")

    snapshot_day = day or date.today()
    target_dir = Path(backup_dir).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    backup_path = target_dir / f"wedge_{snapshot_day.isoformat()}.db"
    if source.resolve() == backup_path.resolve():
        raise ValueError("source database cannot also be the backup target")

    source_conn = sqlite3.connect(str(source))
    try:
        dest_conn = sqlite3.connect(str(backup_path))
        try:
            source_conn.backup(dest_conn)
        finally:
            dest_conn.close()
    finally:
        source_conn.close()

    cutoff = snapshot_day - timedelta(days=retention_days)
    pruned: list[Path] = []
    for candidate in sorted(target_dir.iterdir()):
        if not candidate.is_file():
            continue
        match = _BACKUP_RE.match(candidate.name)
        if match is None:
            continue
        try:
            candidate_day = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if candidate_day < cutoff:
            candidate.unlink()
            pruned.append(candidate)

    return BackupResult(backup_path=backup_path, pruned=tuple(pruned))
