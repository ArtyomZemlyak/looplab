"""Connection policy for local operational journals (never vault or backup databases)."""

import sqlite3


def connect(database, *, timeout: float = 15, **options) -> sqlite3.Connection:
    db = sqlite3.connect(database, timeout=timeout, **options)
    try:
        mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode not in {"wal", "memory"}:
            raise sqlite3.OperationalError("Local journal requires WAL")
        db.execute("PRAGMA synchronous=FULL")
        return db
    except BaseException:
        db.close()
        raise
