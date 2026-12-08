"""PostgreSQL authority using serializable transactions and bounded retries."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import importlib
from time import sleep
from typing import Protocol, TypeVar

from looplab_v2.protocol import dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError

from .migrations import Rows, SQL
from .sqlite_store import _SQLAuthorityStore, _mark_restored, _require_incarnation

__all__ = ["PostgresAuthorityStore", "PostgresConnection", "PostgresCursor"]

_T = TypeVar("_T")
_RETRYABLE = frozenset({"40001", "40P01"})
# A stable signed bigint for LoopLab's schema migration lock.
_MIGRATION_LOCK = 0x4C4F4F504C414232


class PostgresCursor(Rows, Protocol):
    def execute(self, statement: str, parameters: tuple[object, ...] = (), /) -> object: ...
    def close(self) -> None: ...


class PostgresConnection(Protocol):
    def cursor(self) -> PostgresCursor: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def close(self) -> None: ...


_PostgresResource = TypeVar("_PostgresResource", PostgresConnection, PostgresCursor)


@contextmanager
def _closing_postgres(resource: _PostgresResource) -> Iterator[_PostgresResource]:
    """Keep cleanup errors out of SQLSTATE-based transaction retries."""
    try:
        yield resource
    finally:
        try:
            resource.close()
        except Exception as error:  # noqa: BLE001 — DBAPI drivers need not share an exception hierarchy.
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "PostgreSQL authority resource cleanup failed") from error


class _PostgresSQL:
    """Adapt qmark SQL to the format parameter style used by PostgreSQL DBAPI drivers.

    The authority statements use question marks only as bind markers. DDL and
    other statements without arguments go to the driver verbatim.
    """

    def __init__(self, cursor: PostgresCursor) -> None:
        self._cursor = cursor

    def execute(self, statement: str, parameters: tuple[object, ...] = ()) -> Rows:
        if parameters:
            self._cursor.execute(statement.replace("%", "%%").replace("?", "%s"), parameters)
        else:
            self._cursor.execute(statement)
        return self._cursor


def _sqlstate(error: Exception) -> str | None:
    for obj in (error, getattr(error, "diag", None)):
        for name in ("sqlstate", "pgcode"):
            value = getattr(obj, name, None)
            if isinstance(value, str):
                return value
    return None


class PostgresAuthorityStore(_SQLAuthorityStore):
    """Use a fresh DBAPI connection per attempt.

    Pass a connection factory for an existing driver or pool integration, or a
    DSN to use psycopg. The factory supplies a clean non-autocommit connection
    and a cursor returning positional rows. A failed write transaction re-runs
    the pure callback.
    """

    _dialect = "postgres"

    def __init__(
        self, connect: Callable[[], PostgresConnection] | str, *, max_retries: int = 4,
        retry_delay_s: float = 0.01, clock: Callable[[], datetime] | None = None,
        reservation_lookup: Callable[[d.ReservationRef], d.ReservationReceipt | None] | None = None,
    ) -> None:
        if type(max_retries) is not int or max_retries < 0 or not 0 <= retry_delay_s <= 1:
            raise ValueError("Invalid PostgreSQL retry policy")
        if isinstance(connect, str):
            psycopg = importlib.import_module("psycopg")
            self._connect = lambda: psycopg.connect(connect)
        else:
            self._connect = connect
        self._clock = clock
        self._reservation_lookup = reservation_lookup
        self._max_retries = max_retries
        self._retry_delay_s = retry_delay_s
        self.migrate()

    def _now(self, sql: SQL) -> datetime:
        if self._clock is not None:
            return super()._now(sql)
        row = sql.execute("SELECT clock_timestamp()").fetchone()
        if not row or not isinstance(row[0], datetime):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "PostgreSQL authority clock returned an invalid timestamp")
        return row[0].astimezone(timezone.utc)

    def capabilities(self) -> dict[str, bool]:
        return {**super().capabilities(), "restore_fencing": True,
                "physical_release_confirmation": self._reservation_lookup is not None}

    def fence_restored_snapshot(self, expected_incarnation: str) -> d.StoreHealth:
        """Rotate an offline PostgreSQL restore before serving clients.

        Restore the snapshot with the database operator's native tools and keep
        that database isolated from clients until this operation commits.
        """
        def operation(sql: SQL) -> d.StoreHealth:
            health = self._current_health(sql)
            _require_incarnation(health.store_incarnation_id, expected_incarnation)
            _mark_restored(sql, health, self._now(sql))
            return self._current_health(sql)

        return self._run(operation, write=True)

    @contextmanager
    def _transaction(self, *, write: bool, migration: bool = False, dry_run: bool = False) -> Iterator[SQL]:
        with _closing_postgres(self._connect()) as connection, _closing_postgres(connection.cursor()) as cursor:
            sql = _PostgresSQL(cursor)
            try:
                _configure_transaction(sql, write=write, migration=migration)
                yield sql
                if not dry_run:
                    connection.commit()
            except BaseException:  # noqa: BLE001 — Roll back even if a callback is interrupted.
                _rollback(connection)
                raise
            if dry_run:
                _rollback(connection)

    def _run(self, operation: Callable[[SQL], _T], *, write: bool = False) -> _T:
        for attempt in range(self._max_retries + 1):
            try:
                return super()._run(operation, write=write)
            except Exception as error:  # noqa: BLE001 — Only driver errors with retryable SQLSTATEs are retried.
                if _sqlstate(error) not in _RETRYABLE or attempt == self._max_retries:
                    raise
                if self._retry_delay_s:
                    sleep(min(0.25, self._retry_delay_s * 2 ** min(attempt, 8)))
        raise AssertionError("PostgreSQL retry loop exhausted without an outcome")


def _configure_transaction(sql: SQL, *, write: bool, migration: bool) -> None:
    """Acquire the migration or writer fence before reading authority state."""
    if migration:
        sql.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        sql.execute("SELECT pg_advisory_xact_lock(?)", (_MIGRATION_LOCK,))
    else:
        sql.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE" + ("" if write else " READ ONLY"))
        if write:
            # Bump the row version so overlapping snapshots retry before allocating journal sequences.
            sql.execute("UPDATE schema_meta SET value = value WHERE key = ?", ("store_incarnation_id",))
    if write:
        sql.execute("SET LOCAL synchronous_commit = 'on'")


def _rollback(connection: PostgresConnection) -> None:
    """Only allow transaction retries after rollback succeeds."""
    try:
        connection.rollback()
    except Exception as error:  # noqa: BLE001 — DBAPI drivers need not share an exception hierarchy.
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "PostgreSQL authority rollback failed") from error
