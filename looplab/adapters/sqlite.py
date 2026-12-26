"""Connection policy for local operational journals (never vault or backup databases)."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
import os
import sqlite3
import time
from typing import TypeVar

T = TypeVar("T")


def _is_busy(error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        return True
    text = str(error).lower()
    return "locked" in text or "busy" in text


def retry_sqlite_busy(action: Callable[[], T], *, timeout: float = 15.0) -> T:
    """Retry transient SQLite lock contention up to a bounded deadline."""
    deadline = time.monotonic() + max(0.1, float(timeout))
    delay = 0.005
    while True:
        try:
            return action()
        except sqlite3.OperationalError as error:
            if not _is_busy(error) or time.monotonic() >= deadline:
                raise
            time.sleep(min(delay, max(0.001, deadline - time.monotonic())))
            delay = min(0.05, delay * 1.5)


_SYNC_MODES = frozenset({"OFF", "NORMAL", "FULL", "EXTRA"})


def connect(
    database: str | os.PathLike[str], *, timeout: float = 15, synchronous: str = "FULL", **options: object,
) -> sqlite3.Connection:
    sync_mode = str(synchronous).upper()
    if sync_mode not in _SYNC_MODES:
        raise ValueError(f"Unsupported SQLite synchronous mode: {synchronous!r}")
    busy_ms = max(100, int(float(timeout) * 1000))
    db = sqlite3.connect(database, timeout=timeout, **options)
    try:
        db.execute(f"PRAGMA busy_timeout={busy_ms}")

        def configure() -> None:
            current = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if current not in {"wal", "memory"}:
                mode = str(db.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
                if mode not in {"wal", "memory"}:
                    raise sqlite3.OperationalError("Local journal requires WAL")
            db.execute(f"PRAGMA synchronous={sync_mode}")

        retry_sqlite_busy(configure, timeout=timeout)
        return db
    except BaseException:
        with suppress(sqlite3.Error):
            db.close()
        raise


__all__ = ["connect", "retry_sqlite_busy"]
