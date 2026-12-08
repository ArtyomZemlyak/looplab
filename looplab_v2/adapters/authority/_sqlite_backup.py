"""Online SQLite backup worker. The parent publishes the closed snapshot."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys

from looplab_v2.protocol.errors import ErrorCode, ProtocolError

from .migrations import migrations_for, set_meta
from .sqlite_store import _health


def _backup(source: Path, destination: Path, busy_timeout_ms: int) -> None:
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, isolation_level=None,
                                timeout=busy_timeout_ms / 1000)) as authority,
        closing(sqlite3.connect(destination)) as snapshot,
    ):
        with closing(authority.cursor()) as cursor:
            cursor.execute("BEGIN")
            _health(cursor, len(migrations_for("sqlite")))
        authority.backup(snapshot, pages=128)
        with snapshot, closing(snapshot.cursor()) as cursor:
            if cursor.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The SQLite backup requires a rollback journal")
            cursor.execute("PRAGMA synchronous = FULL")
            set_meta(cursor, "backup_only", "1")


if __name__ == "__main__":
    _backup(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))
