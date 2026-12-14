"""Contract coverage for authority commits, storage backends, and restore fencing."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, TypeAlias, cast
from uuid import UUID, uuid4

import pytest

from looplab import create_kernel
from looplab.adapters.authority import (
    DisclosureWatermark, ExecutionReadback, PostgresAuthorityStore, SQLiteAuthorityStore, VaultReadback,
    check_local_filesystem,
)
from looplab.adapters.authority import migrations as authority_migrations, sqlite_store
from looplab.adapters.authority.migrations import (
    AUTHORITY_TABLES, KIND_REGISTRIES, Migration, get_meta, migrations_for, run_migrations, set_meta,
)
from looplab.adapters.authority.postgres_store import PostgresConnection, PostgresCursor
from looplab.adapters.isolation.blind_vault import LockboxLedger, LockboxManifest, TicketState
from looplab.core.policy import KillList
from looplab.core.ports import AuthorityView
from looplab.core.service import KernelService
from looplab.packs.trust.alpha_spending import AlphaSpendingLedger
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode as E, ProtocolError

SCOPE = d.LockScope("ns", ("namespace",))
QUERY = d.AuthorityQuery("ns")
OWNER = d.AccessContext("owner", "ns", "owner-session", "owner")
WORKER = d.AccessContext("worker", "ns", "worker-session", capabilities=("claim", "ack", "read"))
CONTRACT = d.EvalContract("eval", "closure", "release", "score")
TIME = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)

_Store: TypeAlias = SQLiteAuthorityStore | PostgresAuthorityStore
_AuthorityFixture: TypeAlias = tuple[_Store, Path, list[datetime]]


@contextmanager
def _raw(path: Path) -> Iterator[sqlite3.Cursor]:
    with closing(sqlite3.connect(path)) as connection, connection, closing(connection.cursor()) as cursor:
        cursor.execute("PRAGMA foreign_keys = ON")
        yield cursor


class _RetryableDatabaseError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


class _PostgresHarness:
    """DBAPI adapter with transactional SQLite rows and PostgreSQL fault injection."""

    def __init__(
        self, path: Path | None, *, connect: Callable[[], PostgresConnection] | None = None,
    ) -> None:
        self.path = path
        self.native_connect = connect
        self.fail_commits: list[str] = []
        self.statements: list[str] = []
        self.rollbacks = 0
        self.close_error: str | None = None
        self.closed_connections = 0
        self.closed_cursors = 0

    def connect(self) -> "_PostgresConnection":
        return _PostgresConnection(self)


class _PostgresConnection:
    def __init__(self, harness: _PostgresHarness) -> None:
        self.harness = harness
        self.db: sqlite3.Connection | PostgresConnection
        if harness.native_connect is None:
            assert harness.path is not None
            self.db = sqlite3.connect(harness.path, isolation_level=None)
            with closing(self.db.cursor()) as cursor:
                cursor.execute("PRAGMA foreign_keys = ON")
        else:
            self.db = harness.native_connect()

    def cursor(self) -> "_PostgresCursor":
        return _PostgresCursor(self.db.cursor(), self.harness)

    def commit(self) -> None:
        if self.harness.fail_commits:
            state = self.harness.fail_commits.pop(0)
            if self.harness.native_connect is not None:
                with closing(self.db.cursor()) as cursor:
                    cursor.execute(f"DO $$ BEGIN RAISE SQLSTATE '{state}'; END $$")
            raise _RetryableDatabaseError(state)
        self.db.commit()

    def rollback(self) -> None:
        self.harness.rollbacks += 1
        self.db.rollback()

    def close(self) -> None:
        self.db.close()
        self.harness.closed_connections += 1


class _PostgresCursor:
    def __init__(self, cursor: sqlite3.Cursor | PostgresCursor, harness: _PostgresHarness) -> None:
        self.cursor = cursor
        self.harness = harness

    def execute(self, statement: str, parameters: tuple[object, ...] = (), /) -> None:
        self.harness.statements.append(statement)
        if self.harness.native_connect is None:
            if statement.startswith("SET TRANSACTION ISOLATION LEVEL"):
                statement = "BEGIN" if statement.endswith("READ ONLY") else "BEGIN IMMEDIATE"
            if statement.startswith(("SELECT pg_advisory_xact_lock", "SET LOCAL",
                                     "ALTER TABLE journal_events ALTER COLUMN seq DROP IDENTITY")):
                statement, parameters = "SELECT 1", ()
            statement = re.sub(
                r"ADD FOREIGN KEY \((\w+)\)", r"ADD COLUMN registered_kind TEXT GENERATED ALWAYS AS (\1) VIRTUAL",
                statement,
            )
            statement = statement.replace("BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
                                          "INTEGER PRIMARY KEY AUTOINCREMENT").replace("%s", "?")
        self.cursor.execute(statement, parameters)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.cursor.fetchone()

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.cursor.fetchall()

    def close(self) -> None:
        self.cursor.close()
        self.harness.closed_cursors += 1
        if self.harness.close_error is not None:
            state = self.harness.close_error
            self.harness.close_error = None
            raise _RetryableDatabaseError(state)


@pytest.fixture(params=["sqlite", "postgres"])
def authority(request: pytest.FixtureRequest, tmp_path: Path) -> _AuthorityFixture:
    path = tmp_path / "authority.sqlite"
    now = [TIME]
    store: _Store
    if request.param == "sqlite":
        store = SQLiteAuthorityStore(path, volatile_demo=True, clock=lambda: now[0])
    else:
        harness = _PostgresHarness(path)
        store = PostgresAuthorityStore(harness.connect, retry_delay_s=0, clock=lambda: now[0])
    return store, path, now


def _start(
    kernel: KernelService, study_id: str = "study", actor: d.AccessContext = OWNER,
    key: str = "start", domain: str = "domain",
) -> d.CommandReceipt:
    return kernel.start(c.StartCommand(
        create_spec=c.CreateStudySpec(study_id, "task"), domain=domain,
        protocol=c.ProtocolSpec(eval_contracts=(CONTRACT,)), idempotency_key=key,
    ), actor)


def _event(
    event_id: str, *, study: str = "study", namespace: str = "ns", **payload: object,
) -> d.AuthorityEvent:
    return d.AuthorityEvent(event_id, namespace, "fact.recorded", OWNER.principal_id, payload, study, 1)


def _outbox(action_id: str, *, kind: str = "deliver", subject: str = "subject") -> d.OutboxItem:
    return d.OutboxItem(d.ActionKey(action_id), "ns", "study", kind, subject, {"text": "λ"})


def _launch_effect(action_id: str, stage: d.StageRun) -> d.OutboxItem:
    assert stage.execution_fence and stage.reservation_ref and stage.boundary and stage.spec
    grant = d.ExecutionGrant(stage.invocation_key, "request", stage.execution_fence, stage.reservation_ref,
                             stage.boundary, stage.spec)
    return d.OutboxItem(d.ActionKey(action_id), "ns", "study", "launch_stage", stage.invocation_key, {"grant": grant})


def _receipt(key: str, digest: str = "first", **payload: object) -> d.CommandReceipt:
    return d.CommandReceipt(d.CommandKey("owner", "scope", key), digest, payload)


def _pending(store: _Store) -> tuple[d.OutboxItem, ...]:
    return store.pending_outbox(OWNER, expected_incarnation=store.health().store_incarnation_id)


def _grant_rows(
    store: _Store, *, invocation: str = "invoke", suffix: str = "", state: d.StageState = d.StageState.GRANTED,
) -> tuple[d.Experiment, d.Attempt, d.StageRun, d.ReservationReceipt]:
    experiment = d.Experiment("exp" + suffix, "study", "arm", CONTRACT, 1)
    attempt = d.Attempt("try" + suffix, experiment.experiment_id, "study", 1, 1, "source", "cfg",
                        state=d.AttemptState.STARTING)
    spec = d.StageSpec("stage", "vendor.custom", ("execute",), resources=d.ResourceSpec(exclusive=True))
    ref = d.ReservationRef("r" + suffix)
    stage = d.StageRun(attempt.attempt_id, spec.stage_id, 1, spec.role, invocation, state,
                       spec, d.ExecutionFence(store.health().store_incarnation_id, 1), ref, d.BoundaryRef("boundary"))
    plan = d.AllocationPlan(d.PoolRef("pool"), "inventory", ("device-b", "device-a"), spec.resources)
    return experiment, attempt, stage, d.ReservationReceipt(ref, plan)


def test_atomic_plan_commits_entities_receipt_events_reservation_and_outbox(authority: _AuthorityFixture) -> None:
    store, path, _ = authority
    _start(create_kernel(store))
    initial_outbox = _pending(store)
    exp, attempt, stage, reservation = _grant_rows(store)
    card = d.Card("card", "study", "hypothesis", state=d.CardState.ADMITTED)
    exp = replace(exp, card_id=card.card_id)
    envelope = d.TaskEnvelope("obligation", "input", 1, "schema", {"nested": ["value"]})
    ob = d.Obligation(envelope.obligation_id, "ns", "study", "vendor.blade", envelope)
    guard = d.Guard("guard", "ns", "domain", "scope", "vendor.guard", "fingerprint")
    problem = d.Problem("ns", "problem", "criterion")
    occurrence = d.ProblemOccurrence("occurrence", "ns", problem.problem_id, "study", "domain")
    launch = _launch_effect("launch", stage)
    changes = d.AuthorityChanges(cards=(card,), experiments=(exp,), attempts=(attempt,), stages=(stage,),
                                 obligations=(ob,), guards=(guard,), problems=(problem,), occurrences=(occurrence,))
    receipt = _receipt("apply", stage=stage, custom={"$type": "Study", "value": "raw payload"})
    assert stage.execution_fence is not None

    def apply(view: AuthorityView, time: d.AuthorityTime) -> d.CommitPlan:
        assert time.store_incarnation_id == stage.execution_fence.store_incarnation_id
        assert view.get_receipt(receipt.key) is None
        cast(sqlite_store._AuthorityView, view).reserve_resources(stage.invocation_key, reservation)
        return d.CommitPlan(receipt, (_event("applied", fact_ref="proof"),), changes, (launch,))

    committed = store.transact(SCOPE, apply)
    assert committed.receipt == replace(receipt, committed_seq=2)
    assert committed.cursor == d.Cursor(2)
    snapshot = store.snapshot(QUERY, OWNER)
    for field in ("cards", "experiments", "attempts", "stages", "obligations", "guards", "problems", "occurrences"):
        assert getattr(snapshot, field) == getattr(changes, field)
    assert snapshot.fact_refs == ("proof",)
    with _raw(path) as sql:
        assert sql.execute("SELECT resource_id, state FROM resource_reservations ORDER BY resource_id").fetchall() == [
            ("device-a", "RESERVED"), ("device-b", "RESERVED"),
        ]
    assert _pending(store) == (*initial_outbox, launch)
    assert store.acknowledge_outbox(OWNER, launch.key, expected_incarnation=snapshot.store_incarnation_id)
    assert store.acknowledge_outbox(OWNER, launch.key, expected_incarnation=snapshot.store_incarnation_id)
    assert _pending(store) == initial_outbox

    proof = d.ReleaseProof(stage.invocation_key, stage.execution_fence, "runner exit", tree_terminated=True)

    def settle(view: AuthorityView, _time: d.AuthorityTime) -> d.CommitPlan:
        cast(sqlite_store._AuthorityView, view).release_resources(proof)
        return d.CommitPlan(changes=d.AuthorityChanges(stages=(
            replace(stage, state=d.StageState.FAILED, termination_confirmed=True),
        )))

    store.transact(SCOPE, settle)
    with _raw(path) as sql:
        assert sql.execute("SELECT DISTINCT state FROM resource_reservations").fetchall() == [("RELEASED",)]


def test_late_outbox_failure_rolls_back_every_prior_write(authority: _AuthorityFixture) -> None:
    store, path, _ = authority
    _start(create_kernel(store))
    existing = _outbox("duplicate")
    store.transact(SCOPE, lambda *_: d.CommitPlan(outbox=(existing,)))
    initial_outbox = _pending(store)
    exp, attempt, stage, reservation = _grant_rows(store)
    guard = d.Guard("guard", "ns", "domain", "scope", "any-kind", "f")
    receipt = _receipt("rollback")

    def apply(view: AuthorityView, _time: d.AuthorityTime) -> d.CommitPlan:
        cast(sqlite_store._AuthorityView, view).reserve_resources(stage.invocation_key, reservation)
        return d.CommitPlan(
            receipt, (_event("rolled-back", fact_ref="uncommitted"),),
            d.AuthorityChanges(experiments=(exp,), attempts=(attempt,), stages=(stage,), guards=(guard,)),
            (_outbox("also-rolled-back"), existing),
        )

    with pytest.raises(sqlite3.IntegrityError, match="outbox"):
        store.transact(SCOPE, apply)
    snapshot = store.snapshot(QUERY, OWNER)
    assert snapshot.attempts == snapshot.experiments == snapshot.stages == snapshot.guards == snapshot.fact_refs == ()
    assert [row.event_type for row in store.events(None, 10, OWNER).items] == ["study.started"]
    assert _pending(store) == initial_outbox and existing in initial_outbox
    with _raw(path) as sql:
        assert sql.execute("SELECT COUNT(*) FROM resource_reservations").fetchone() == (0,)
        assert sql.execute("SELECT COUNT(*) FROM guard_kinds WHERE kind_id = 'any-kind'").fetchone() == (0,)
        assert sql.execute(
            "SELECT COUNT(*) FROM command_receipts WHERE command_id = ?", ("rollback",),
        ).fetchone() == (0,)


def test_idempotent_retry_replays_original_receipt_and_mismatch_is_409(authority: _AuthorityFixture) -> None:
    store, _, _ = authority
    kernel = create_kernel(store)
    first = _start(kernel)
    assert _start(kernel) == first
    with pytest.raises(ProtocolError) as error:
        _start(kernel, actor=replace(OWNER, session_id="other"))
    assert error.value.code == E.IDEMPOTENCY_PAYLOAD_MISMATCH
    assert error.value.http_status == 409
    assert len(store.events(None, 100, OWNER).items) == 1

    # A caller that skips its preflight still gets the original typed receipt.
    plan = d.CommitPlan(_receipt("new", item=first.response["study"]), (_event("new"),))
    committed = store.transact(SCOPE, lambda *_: plan)
    replayed = store.transact(SCOPE, lambda *_: plan)
    assert replayed.replayed and replayed.receipt == committed.receipt
    assert replayed.receipt.response["item"].state is d.StudyState.OPEN


def test_concurrent_same_key_has_one_event_and_one_receipt(tmp_path: Path) -> None:
    path = tmp_path / "authority.sqlite"
    first, second = SQLiteAuthorityStore(path, volatile_demo=True), SQLiteAuthorityStore(path, volatile_demo=True)

    def send(index: int) -> d.CommandReceipt:
        return _start(create_kernel((first, second)[index % 2]))

    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = tuple(pool.map(send, range(16)))
    assert all(receipt == receipts[0] for receipt in receipts)
    assert len(second.events(None, 100, OWNER).items) == 1


def test_sqlite_write_contention_is_retryable_before_callback(tmp_path: Path) -> None:
    path = tmp_path / "authority.sqlite"
    store = SQLiteAuthorityStore(path, busy_timeout=1, volatile_demo=True)
    with _raw(path) as cursor:
        cursor.execute("BEGIN IMMEDIATE")
        with pytest.raises(ProtocolError, match="lock is busy") as error:
            store.transact(SCOPE, lambda *_: pytest.fail("A blocked writer ran its callback"))
    assert error.value.code is E.RESOURCE_BUSY and error.value.detail.retryable
    assert _start(create_kernel(store)).committed_seq == 1


def test_empty_commit_does_not_create_namespace_or_advance_cursor(authority: _AuthorityFixture) -> None:
    store, path, _ = authority
    assert store.transact(SCOPE, lambda *_: d.CommitPlan()) == d.CommitReceipt(None, d.Cursor(0))
    with _raw(path) as cursor:
        assert cursor.execute("SELECT COUNT(*) FROM namespaces").fetchone() == (0,)
    assert _start(create_kernel(store)).committed_seq == 1
    assert store.transact(SCOPE, lambda *_: d.CommitPlan()) == d.CommitReceipt(None, d.Cursor(1))


@pytest.mark.parametrize("record", ["{", '{"$type":"missing","value":{}}', '{"$type":"AuthorityEvent","value":[]}'])
def test_bad_journal_record_fails_closed_without_publishing(
    authority: _AuthorityFixture, tmp_path: Path, record: str,
) -> None:
    store, path, _ = authority
    _start(create_kernel(store))
    with _raw(path) as cursor:
        stored = cursor.execute("SELECT record_json FROM journal_events WHERE seq = 1").fetchone()
        assert stored is not None
        cursor.execute("UPDATE journal_events SET record_json = ? WHERE seq = 1", (record,))

    with pytest.raises(ProtocolError, match="AuthorityEvent record is malformed") as error:
        store.events(None, 10, OWNER)
    assert error.value.code is E.EXECUTION_UNKNOWN
    destination = tmp_path / "events.jsonl"
    with pytest.raises(ProtocolError, match="AuthorityEvent record is malformed"):
        store.export_events_jsonl(destination)
    assert not destination.exists()
    assert not list(tmp_path.glob(".events.jsonl.*"))

    with _raw(path) as cursor:
        cursor.execute("UPDATE journal_events SET record_json = ? WHERE seq = 1", stored)
    assert store.export_events_jsonl(destination) == 1


def test_kernel_fences_revision_driver_term_and_claim_after_reassignment(authority: _AuthorityFixture) -> None:
    store, _, now = authority
    kernel = create_kernel(store, accept={
        d.AcceptanceMode.SCHEMA_READBACK: lambda ob, payload: d.AcceptanceReceipt(True, "proof"),
    })
    _start(kernel)
    driver = d.AccessContext("driver", "ns", "driver-session", "driver", ("drive", "submit"))
    taken = kernel.start(c.StartCommand(study_id="study", takeover=True), driver)
    term = taken.response["driver"].driver_term
    amended = kernel.submit(c.SubmitAmend("study", c.AmendPayload("revise")), OWNER)
    assert amended.error is None
    old_protocol = kernel.submit(c.SubmitCard(
        "study", c.CardPayload("card", "hypothesis"), protocol_rev=1, driver_term=term,
    ), driver)
    assert old_protocol.http_status == 409 and old_protocol.error.code is E.PROTOCOL_REV_CONFLICT
    assert kernel.start(c.StartCommand(study_id="study", takeover=True), OWNER).error is None
    old_driver = kernel.submit(c.SubmitCard(
        "study", c.CardPayload("card", "hypothesis"), protocol_rev=2, driver_term=term,
    ), driver)
    assert old_driver.http_status == 409 and old_driver.error.code is E.STALE_DRIVER_TERM

    envelope = d.TaskEnvelope("ob", "digest", 2, "schema")
    obligation = d.Obligation("ob", "ns", "study", "verify", envelope)
    store.transact(SCOPE, lambda *_: d.CommitPlan(changes=d.AuthorityChanges(obligations=(obligation,))))
    request = c.NextCommand("study", ("verify",), claim=True)
    old_claim = kernel.next(request, WORKER).response["claim"]
    now[0] += timedelta(seconds=121)
    replacement = replace(WORKER, session_id="replacement")
    new_claim = kernel.next(request, replacement).response["claim"]
    refused = kernel.ack(c.AckCommand("ob", old_claim.claim_rev, "ok", envelope), WORKER)
    assert refused.http_status == 409 and refused.error.code is E.STALE_CLAIM_REV
    accepted = kernel.ack(c.AckCommand("ob", new_claim.claim_rev, "ok", envelope), replacement)
    assert accepted.error is None and accepted.response["obligation"].state is d.ObligationState.SATISFIED
    assert new_claim.claim_rev == old_claim.claim_rev + 1
    assert not store.snapshot(QUERY, OWNER).cards


def test_namespace_visibility_deterministic_export_and_pagination(authority: _AuthorityFixture, tmp_path: Path) -> None:
    store, _, _ = authority
    _start(create_kernel(store))
    other = replace(OWNER, namespace_id="other")
    _start(create_kernel(store), "other-study", actor=other)
    normal = _event("visible", name="café", fact_ref="visible-proof")
    hidden = replace(_event("hidden", fact_ref="sealed-proof"), visibility_class="embargoed")
    store.transact(SCOPE, lambda *_: d.CommitPlan(events=(normal, hidden)))
    first = store.events(None, 1, OWNER)
    assert first.next_cursor == d.Cursor(1)
    second = store.events(first.next_cursor, 1, OWNER)
    assert [row.event_id for row in second.items] == ["visible"]
    assert second.items[0].seq == 2
    assert second.next_cursor is None
    assert [row.seq for row in store.events(None, 10, other).items] == [1]
    snapshot = store.snapshot(QUERY, OWNER)
    assert snapshot.fact_refs == ("visible-proof",) and snapshot.cursor == d.Cursor(2)
    with pytest.raises(ProtocolError) as error:
        store.snapshot(QUERY, other)
    assert error.value.code == E.FORBIDDEN_CAPABILITY

    left, right, restricted, tail, visible_tail = (
        tmp_path / name for name in ("events.jsonl", "again.jsonl", "visible.jsonl", "tail.jsonl", "visible-tail.jsonl")
    )
    assert store.export_events_jsonl(left) == store.export_events_jsonl(right) == 4
    assert left.read_bytes() == right.read_bytes()
    assert store.export_events_jsonl(restricted, OWNER) == 2
    lines = [json.loads(line) for line in left.read_bytes().splitlines()]
    assert [row["seq"] for row in lines] == [1, 2, 3, 4]
    assert [row["event_id"] for row in lines[-2:]] == ["visible", "hidden"]
    assert b"caf\xc3\xa9" in left.read_bytes()
    incarnation = store.health().store_incarnation_id
    assert store.export_events_jsonl(tail, after=d.Cursor(2), expected_incarnation=incarnation) == 2
    assert left.read_bytes().splitlines(keepends=True)[2:] == tail.read_bytes().splitlines(keepends=True)
    assert store.export_events_jsonl(visible_tail, OWNER, after=first.next_cursor) == 1
    assert visible_tail.read_bytes() == d.canonical_json(second.items[0]) + b"\n"
    with pytest.raises(ProtocolError, match="prior store incarnation"):
        store.export_events_jsonl(tmp_path / "stale.jsonl", after=d.Cursor(2), expected_incarnation="prior")
    assert not (tmp_path / "stale.jsonl").exists()


def test_hidden_journal_facts_cannot_finish_or_modify_a_public_projection(authority: _AuthorityFixture):
    store, _, _ = authority
    kernel = create_kernel(store)
    first = _start(kernel)
    event = replace(_event("sealed", fact_ref="hidden"), visibility_class="embargoed")
    store.transact(SCOPE, lambda *_: d.CommitPlan(events=(event,)))
    with pytest.raises(ProtocolError, match="Private events cannot mutate"):
        store.transact(SCOPE, lambda *_: d.CommitPlan(events=(event,), outbox=(_outbox("sealed"),)))
    receipt = kernel.finish(c.FinishCommand("study", "complete", "", ("hidden",)), OWNER)
    assert receipt.error and receipt.committed_seq == first.committed_seq
    assert store.snapshot(QUERY, OWNER).cursor.seq == first.committed_seq
    assert kernel.finish(c.FinishCommand("study", "complete", "", ()), OWNER).committed_seq == 3
    assert [row.seq for row in store.events(None, 10, OWNER).items] == [1, 2, 3]


def test_schema_upgrade_backfills_visibility_and_translates_a_replayed_receipt(authority: _AuthorityFixture):
    store, path, _ = authority
    service = create_kernel(store)
    other = replace(OWNER, namespace_id="other")
    _start(service, "elsewhere", actor=other)
    command = c.StartCommand(create_spec=c.CreateStudySpec("study", "task"), domain="domain", idempotency_key="start")
    receipt = service.start(command, OWNER)
    assert receipt.committed_seq == 1

    with _raw(path) as sql:
        sql.execute("DROP INDEX journal_public_feed")
        sql.execute("ALTER TABLE journal_events DROP COLUMN public_seq")
        sql.execute("UPDATE schema_meta SET value = '2' WHERE key = 'schema_version'")

    assert store.migrate() == (3,)
    assert service.start(command, OWNER) == receipt
    assert [row.seq for row in store.events(None, 10, OWNER).items] == [1]


def _seed_release(path: Path) -> None:
    """Create an unspent release and ticket that will be captured in the backup."""
    with _raw(path) as sql:
        sql.execute("INSERT INTO exposure_releases (release_id, content_sha256, dataset_name, vault_high_water) "
                    "VALUES ('release', 'sha', 'dataset', 'initial')")
        _mint_exposure_ticket(sql)


def _mint_exposure_ticket(sql: authority_migrations.SQL) -> None:
    sql.execute(
        "INSERT INTO exposure_tickets (ticket_id, release_id, study_id, tier, alpha_allocated, state, manifest_digest) "
        "VALUES ('ticket', 'release', 'study', 'FINAL_LOCKBOX', 0.025, 'MINTED', 'design')",
    )


def _spend_after_backup(path: Path, vault_db: Path) -> None:
    """Record spend in both the live authority and the independent vault."""
    with _raw(vault_db) as sql:
        sql.execute("CREATE TABLE spend (release_id TEXT PRIMARY KEY, waves INT, lockbox INT)")
        sql.execute("INSERT INTO spend VALUES ('release', 2, 1)")
    with _raw(path) as sql:
        sql.execute("UPDATE exposure_releases SET waves_consumed = 2, lockbox_consumed = 1")
        sql.execute("UPDATE exposure_tickets SET state = 'PRE_READ_BURNED'")


def test_restore_fences_lockbox_and_alpha_spend_and_keeps_custody(tmp_path: Path) -> None:
    path = tmp_path / "authority.sqlite"
    original = SQLiteAuthorityStore(path, volatile_demo=True)
    _start(create_kernel(original))
    exp, attempt, stage, reservation = _grant_rows(original, state=d.StageState.RUNNING)

    def apply(view: AuthorityView, _time: d.AuthorityTime) -> d.CommitPlan:
        cast(sqlite_store._AuthorityView, view).reserve_resources(stage.invocation_key, reservation, active=True)
        return d.CommitPlan(
            changes=d.AuthorityChanges(experiments=(exp,), attempts=(attempt,), stages=(stage,)),
            outbox=(_launch_effect("old-launch", stage),),
        )

    original.transact(SCOPE, apply)
    _seed_release(path)
    old = original.health().store_incarnation_id
    backup = original.backup(tmp_path / "backup.sqlite")
    with pytest.raises(ProtocolError, match="through restore"):
        SQLiteAuthorityStore(backup, volatile_demo=True)
    vault_db = tmp_path / "independent-vault.sqlite"
    _spend_after_backup(path, vault_db)

    restored_path = tmp_path / "restored.sqlite"
    restored = SQLiteAuthorityStore.restore(backup, restored_path, volatile_demo=True)
    state = restored.health()
    current = state.store_incarnation_id
    assert old != current and state.reconciliation_required
    assert SQLiteAuthorityStore(restored_path, volatile_demo=True).health() == state
    for incarnation in (old, current):
        with pytest.raises(ProtocolError) as error:
            restored.require_disclosure_incarnation(incarnation)
        assert error.value.code is E.EXECUTION_UNKNOWN
    with pytest.raises(ProtocolError, match="prior store incarnation"):
        restored.pending_outbox(OWNER, expected_incarnation=old)
    assert not _pending(restored)
    assert restored.snapshot(QUERY, OWNER).stages[0].state is d.StageState.UNKNOWN
    with _raw(restored_path) as sql:
        assert sql.execute("SELECT state FROM exposure_tickets").fetchone() == ("OUTCOME_UNKNOWN",)
        assert sql.execute("SELECT DISTINCT state FROM resource_reservations").fetchall() == [("UNKNOWN_HELD",)]

    def read_vault(incarnation: str, releases: tuple[str, ...]) -> VaultReadback:
        assert releases == ("release",)
        with _raw(vault_db) as sql:
            counters = sql.execute("SELECT waves, lockbox FROM spend WHERE release_id = ?", releases).fetchone()
        assert counters is not None
        return VaultReadback(incarnation, {"release": DisclosureWatermark(*counters, "vault:watermark")},
                             "vault:ledger")

    def read_runner(incarnation: str, prior: str) -> ExecutionReadback:
        assert prior == old
        assert stage.execution_fence is not None
        proof = d.ReleaseProof(stage.invocation_key, stage.execution_fence, "host:ledger", tree_terminated=True)
        return ExecutionReadback(incarnation, "host:inventory", release_proofs=(proof,))

    with pytest.raises(ProtocolError, match="incomplete"):
        restored.reconcile_restore(
            current, lambda incarnation, _: VaultReadback(incarnation, {}, "vault:ledger"), read_runner,
        )
    with pytest.raises(ProtocolError, match="occupied"):
        restored.reconcile_restore(current, read_vault, lambda incarnation, _: ExecutionReadback(
            incarnation, "host:inventory", occupied_invocations=("created-after-backup",),
        ))
    assert restored.health().reconciliation_required
    with _raw(restored_path) as sql:
        assert sql.execute("SELECT waves_consumed, lockbox_consumed FROM exposure_releases").fetchone() == (0, 0)
    restored.reconcile_restore(current, read_vault, read_runner)
    restored.require_disclosure_incarnation(current)
    with pytest.raises(ProtocolError, match="prior store incarnation"):
        restored.require_disclosure_incarnation(old)
    with pytest.raises(ProtocolError, match="prior store incarnation"):
        restored.transact(SCOPE, lambda *_: d.CommitPlan(outbox=(_launch_effect("stale-launch", stage),)))
    assert not restored.health().reconciliation_required
    assert restored.snapshot(QUERY, OWNER).stages[0].state is d.StageState.CRASHED
    assert not {item.kind for item in _pending(restored)} & {"launch_stage", "place_stage"}
    with _raw(restored_path) as sql:
        spend = sql.execute("SELECT waves_consumed, lockbox_consumed, vault_high_water FROM exposure_releases")
        assert spend.fetchone() == (2, 1, "vault:watermark")
        assert sql.execute("SELECT DISTINCT state FROM resource_reservations").fetchall() == [("RELEASED",)]
        assert sql.execute("SELECT state FROM exposure_tickets").fetchone() == ("OUTCOME_UNKNOWN",)


def test_restoring_pending_snapshot_preserves_oldest_execution_fence(tmp_path: Path) -> None:
    original = SQLiteAuthorityStore(tmp_path / "authority.sqlite", volatile_demo=True)
    old = original.health().store_incarnation_id
    backup = original.backup(tmp_path / "backup.sqlite")
    pending = SQLiteAuthorityStore.restore(backup, tmp_path / "pending.sqlite", volatile_demo=True)
    pending_health = pending.health()
    pending_backup = pending.backup(tmp_path / "pending-backup.sqlite")
    restored = SQLiteAuthorityStore.restore(pending_backup, tmp_path / "restored.sqlite", volatile_demo=True)
    current = restored.health()
    assert len({old, pending_health.store_incarnation_id, current.store_incarnation_id}) == 3
    assert current.reconciliation_required

    def read_execution(incarnation: str, prior: str) -> ExecutionReadback:
        assert prior == old
        return ExecutionReadback(incarnation, "runner:inventory")

    restored.reconcile_restore(
        current.store_incarnation_id, lambda new, _: VaultReadback(new, {}, "vault:ledger"), read_execution,
    )
    restored.require_disclosure_incarnation(current.store_incarnation_id)
    with pytest.raises(ProtocolError, match="prior store incarnation"):
        restored.require_disclosure_incarnation(pending_health.store_incarnation_id)


def test_restore_refuses_pending_backup_without_superseded_identity(tmp_path: Path) -> None:
    original = SQLiteAuthorityStore(tmp_path / "authority.sqlite", volatile_demo=True)
    backup = original.backup(tmp_path / "backup.sqlite")
    pending = SQLiteAuthorityStore.restore(backup, tmp_path / "pending.sqlite", volatile_demo=True)
    damaged = pending.backup(tmp_path / "damaged.sqlite")
    with _raw(damaged) as sql:
        assert get_meta(sql, "restored_from_incarnation_id") == original.health().store_incarnation_id
        sql.execute("DELETE FROM schema_meta WHERE key = 'restored_from_incarnation_id'")

    destination = tmp_path / "restored.sqlite"
    with pytest.raises(ProtocolError, match="superseded authority identity") as error:
        SQLiteAuthorityStore.restore(damaged, destination, volatile_demo=True)
    assert error.value.code is E.EXECUTION_UNKNOWN
    assert not destination.exists()
    assert not list(tmp_path.glob(".restored.sqlite.*"))


@pytest.mark.parametrize("kind", ["fuse.sshfs", "fuse.s3fs", "nfs4", "cifs", "smbfs", "tmpfs", "unknown"])
def test_hot_path_filesystem_refuses_remote_volatile_and_unknown_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    monkeypatch.setattr(sqlite_store, "_mounts", lambda: iter([(Path("/"), "ext4"), (tmp_path.resolve(), kind)]))
    target = tmp_path / "authority.sqlite"
    with pytest.raises(ProtocolError) as error:
        SQLiteAuthorityStore(target)
    assert error.value.code is E.ISOLATION_UNENFORCEABLE
    assert error.value.http_status == 412 and not target.exists()
    assert kind in str(error.value) and "persistent local disk" in str(error.value)
    assert SQLiteAuthorityStore(target, volatile_demo=True).health().healthy


def test_overlay_filesystem_requires_explicit_opt_in_and_still_refuses_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", raising=False)
    monkeypatch.setattr(sqlite_store, "_mounts", lambda: iter([(Path("/"), "overlay")]))
    target = Path("/mock-local/authority.sqlite")
    with pytest.raises(ProtocolError, match="overlay"):
        check_local_filesystem(target)

    monkeypatch.setenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "1")
    check_local_filesystem(target)

    monkeypatch.setattr(
        sqlite_store, "_mounts", lambda: iter([(Path("/"), "overlay"), (target.parent, "fuse.geesefs")]),
    )
    with pytest.raises(ProtocolError, match="fuse.geesefs"):
        check_local_filesystem(target)


def test_missing_mount_information_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def denied() -> Iterator[tuple[Path, str]]:
        raise PermissionError("Mount information unavailable")

    monkeypatch.setattr(sqlite_store, "_mounts", denied)
    with pytest.raises(ProtocolError, match="Cannot verify"):
        check_local_filesystem(tmp_path / "authority.sqlite")


def test_schema_pragmas_dynamic_kinds_and_migration_phases(tmp_path: Path) -> None:
    path = tmp_path / "authority.sqlite"
    store = SQLiteAuthorityStore(path, volatile_demo=True, busy_timeout=317)
    with closing(store._connect()) as sql:
        assert sql.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert sql.execute("PRAGMA synchronous").fetchone() == (2,)
        assert sql.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert sql.execute("PRAGMA busy_timeout").fetchone() == (317,)
        schema = {name for (name,) in sql.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'",
        )}
        assert schema == AUTHORITY_TABLES
        for table, (_, registry) in KIND_REGISTRIES.items():
            assert registry in {row[2] for row in sql.execute(f"PRAGMA foreign_key_list({table})")}
        sql.execute("INSERT INTO blade_kinds VALUES ('new-kind', 'schema', 1, 0)")
        sql.execute("INSERT INTO blade_revisions VALUES ('blade', '1', 'new-kind', 'digest', 'code', '{}', "
                    "'shadow', 1, 'owner', 'time')")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            sql.execute("INSERT INTO blade_revisions VALUES ('blade', '2', 'unregistered', 'new-digest', 'code', "
                        "'{}', 'shadow', 1, 'owner', 'time')")

    step = Migration(
        4, expand=("CREATE TABLE expanded (value INTEGER)",), backfill=("INSERT INTO expanded VALUES (1)",),
        verify=("SELECT COUNT(*) = 1 FROM expanded",), switch=("ALTER TABLE expanded RENAME TO switched",),
    )
    migrations = (*migrations_for("sqlite"), step)
    with pytest.raises(ValueError, match="contiguous"):
        store.migrate(migrations=(replace(migrations[0], version=True), *migrations[1:]))
    assert store.migrate(dry_run=True, migrations=migrations) == (4,)
    assert store.health().healthy
    with _raw(path) as sql:
        assert not sql.execute("SELECT name FROM sqlite_master WHERE name IN ('expanded', 'switched')").fetchall()
    with pytest.raises(ProtocolError, match="failed verification"):
        store.migrate(migrations=(*migrations[:-1], replace(step, verify=("SELECT 0",))))
    assert store.health().healthy
    assert store.migrate(migrations=migrations) == (4,)
    assert store.migrate(migrations=migrations) == ()
    with _raw(path) as sql:
        assert sql.execute("SELECT value FROM switched").fetchall() == [(1,)]
        assert sql.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone() == ("4",)
    assert not store.health().healthy
    with pytest.raises(ProtocolError, match="schema version"):
        store.transact(SCOPE, lambda *_: pytest.fail("An older writer must never run its callback"))


def test_restore_upgrades_v1_backup_and_backfills_dynamic_kinds(tmp_path: Path) -> None:
    backup = tmp_path / "v1-backup.sqlite"
    guard = d.Guard("guard", "ns", "domain", "scope", "vendor.guard", "fingerprint")
    with _raw(backup) as sql:
        run_migrations(sql, migrations_for("sqlite")[:1], TIME)
        sql.execute("INSERT INTO namespaces (namespace_id, policy_ref, created_at_utc) VALUES ('ns', '', 'time')")
        sql.execute(
            "INSERT INTO authoritative_guards (guard_id, namespace_id, domain_id, scope_key, guard_kind, fingerprint, "
            "strikes, active, evidence_refs_json, created_at_utc, record_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1, '[]', 'time', ?)",
            (guard.guard_id, guard.namespace_id, guard.domain_id, guard.scope_key, guard.guard_kind,
             guard.fingerprint, guard.strikes, sqlite_store._record(guard)),
        )
        set_meta(sql, "backup_only", "1")

    destination = tmp_path / "upgraded.sqlite"
    store = SQLiteAuthorityStore.restore(backup, destination, volatile_demo=True, clock=lambda: TIME)
    assert store.health().reconciliation_required
    assert store.snapshot(QUERY, OWNER).guards == (guard,)
    with _raw(destination) as sql:
        assert sql.execute("SELECT kind_id FROM guard_kinds").fetchall() == [("vendor.guard",)]
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            sql.execute("UPDATE authoritative_guards SET guard_kind = 'unregistered'")
    with _raw(backup) as sql:
        assert sql.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone() == ("1",)


def test_postgres_retries_serialization_and_deadlock_without_repeating_commits(tmp_path: Path) -> None:
    harness = _PostgresHarness(tmp_path / "postgres-model.sqlite")
    store = PostgresAuthorityStore(harness.connect, retry_delay_s=0, max_retries=2, clock=lambda: TIME)
    _start(create_kernel(store))
    initial_outbox = _pending(store)
    harness.fail_commits[:] = ["40001", "40P01"]
    callbacks = []

    def apply(view: AuthorityView, _time: d.AuthorityTime) -> d.CommitPlan:
        snapshot = view.get_snapshot(QUERY)
        callbacks.append(snapshot.cursor.seq)
        return d.CommitPlan(_receipt("pg"), (_event("pg-event"),), outbox=(_outbox("pg-outbox"),))

    result = store.transact(SCOPE, apply)
    assert callbacks == [1, 1, 1] and harness.rollbacks == 2
    assert result.receipt.committed_seq == 2 and _pending(store) == (*initial_outbox, _outbox("pg-outbox"))
    assert len(store.events(None, 10, OWNER).items) == 2
    assert "SET TRANSACTION ISOLATION LEVEL SERIALIZABLE" in harness.statements
    assert "UPDATE schema_meta SET value = value WHERE key = %s" in harness.statements
    assert "SELECT pg_advisory_xact_lock(%s)" in harness.statements
    assert any("BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY" in statement for statement in harness.statements)

    harness.fail_commits[:] = ["40001"] * 3
    with pytest.raises(_RetryableDatabaseError, match="40001"):
        store.transact(SCOPE, lambda *_: d.CommitPlan(events=(_event("never-committed"),)))
    assert [event.event_id for event in store.events(d.Cursor(1), 10, OWNER).items] == ["pg-event"]
    assert harness.closed_cursors == harness.closed_connections


def test_postgres_does_not_retry_after_committed_cursor_cleanup_failure(tmp_path: Path) -> None:
    harness = _PostgresHarness(tmp_path / "postgres-model.sqlite")
    store = PostgresAuthorityStore(harness.connect, retry_delay_s=0, clock=lambda: TIME)
    _start(create_kernel(store))
    closed_connections = harness.closed_connections
    harness.close_error = "40001"
    calls = 0

    def apply(_view: AuthorityView, _time: d.AuthorityTime) -> d.CommitPlan:
        nonlocal calls
        calls += 1
        return d.CommitPlan(_receipt("committed"), (_event("committed"),))

    with pytest.raises(ProtocolError, match="resource cleanup failed") as error:
        store.transact(SCOPE, apply)
    assert error.value.code is E.EXECUTION_UNKNOWN
    assert calls == 1 and harness.closed_connections == closed_connections + 1
    assert harness.closed_cursors == harness.closed_connections
    assert [event.event_id for event in store.events(d.Cursor(1), 10, OWNER).items] == ["committed"]


@contextmanager
def _postgres_parity_stores(
    path: Path,
) -> Iterator[tuple[_PostgresHarness, _PostgresHarness, Callable[[PostgresAuthorityStore], None]]]:
    """Use a native PostgreSQL test server when a DSN is configured."""
    dsn = os.environ.get("LOOPLAB_TEST_POSTGRES_DSN") or os.environ.get("LOOPLAB_PORT_TEST_POSTGRES_DSN")
    if not dsn:
        original_path, restored_path = path / "authority.sqlite", path / "restored.sqlite"
        original, restored = _PostgresHarness(original_path), _PostgresHarness(restored_path)

        def capture(_store: PostgresAuthorityStore) -> None:
            with closing(sqlite3.connect(original_path)) as source, closing(sqlite3.connect(restored_path)) as copy:
                source.backup(copy)

        yield original, restored, capture
        return

    import psycopg

    source_schema = f"ll_authority_{uuid4().hex}"
    restore_schema = f"{source_schema}_restore"
    with psycopg.connect(dsn, autocommit=True) as db, db.cursor() as cursor:
        cursor.execute(f"CREATE SCHEMA {source_schema}")
        try:
            cursor.execute(f"CREATE SCHEMA {restore_schema}")
            original = _PostgresHarness(
                None, connect=lambda: psycopg.connect(dsn, options=f"-c search_path={source_schema}"),
            )
            restored = _PostgresHarness(
                None, connect=lambda: psycopg.connect(dsn, options=f"-c search_path={restore_schema}"),
            )

            def capture_native(store: PostgresAuthorityStore) -> None:
                PostgresAuthorityStore(restored.connect, clock=lambda: TIME)
                tables = (
                    "namespaces", "studies", "protocol_revisions", "driver_leases", "attempt_kinds", "stage_roles",
                    "guard_kinds", "authoritative_guards", "experiments", "attempts", "stage_runs", "journal_events",
                    "command_receipts", "exposure_releases", "exposure_tickets", "outbox",
                )
                with store._transaction(write=True) as sql:
                    sql.execute(f"DELETE FROM {restore_schema}.schema_meta")
                    sql.execute(f"INSERT INTO {restore_schema}.schema_meta SELECT * FROM {source_schema}.schema_meta")
                    for table in tables:
                        sql.execute(f"INSERT INTO {restore_schema}.{table} SELECT * FROM {source_schema}.{table}")

            yield original, restored, capture_native
        finally:
            try:
                cursor.execute(f"DROP SCHEMA IF EXISTS {restore_schema} CASCADE")
            finally:
                cursor.execute(f"DROP SCHEMA {source_schema} CASCADE")


def _parity_admissions(
    store: _Store,
) -> tuple[d.CommandReceipt, d.CommandReceipt, d.CommandReceipt, tuple[d.CommandReceipt, ...]]:
    """Apply identical command, guard and admission checks to each backend."""
    kernel = create_kernel(store)
    started = _start(kernel)
    assert _start(kernel) == started
    with pytest.raises(ProtocolError) as mismatch:
        _start(kernel, domain="changed")
    assert mismatch.value.http_status == 409 and mismatch.value.code is E.IDEMPOTENCY_PAYLOAD_MISMATCH
    _start(kernel, "other-study", domain="other-domain")
    amended = kernel.submit(c.SubmitAmend("study", c.AmendPayload("revise"), idempotency_key="amend"), OWNER)
    assert amended.error is None
    assert store.snapshot(d.AuthorityQuery("ns", "study"), OWNER).studies[0].protocol_rev == 2

    for number in range(1, 4):
        ref = f"evidence-{number}"

        def record_strike(
            view: AuthorityView, _time: d.AuthorityTime, *, ref: str = ref, number: int = number,
        ) -> d.CommitPlan:
            guard = KillList.strike(view.get_snapshot(QUERY).guards, "ns", "domain", "main",
                                   d.content_digest("intervention"), ref)
            assert guard.active is (number == 3)
            return d.CommitPlan(_receipt(ref), (_event(ref, fact_ref=ref),), d.AuthorityChanges(guards=(guard,)))

        store.transact(SCOPE, record_strike)

    def submit(study: str, scope: str, name: str) -> d.CommandReceipt:
        return kernel.submit(c.SubmitExperiment(study, c.ExperimentPayload(
            name, f"attempt-{name}", "arm", CONTRACT.eval_contract_id, "source", "cfg",
            (d.StageSpec("run", "custom.fit", ("train",)),), intervention="intervention", scope_key=scope,
        ), idempotency_key=name), OWNER)

    blocked = submit("study", "main", "blocked")
    assert blocked.http_status == 422 and blocked.error.code is E.ADMISSION_REFUSED
    assert submit("study", "main", "blocked") == blocked
    unblocked = (submit("study", "other-scope", "other-scope"), submit("other-study", "main", "other-domain"))
    assert all(receipt.error is None for receipt in unblocked)
    return started, amended, blocked, unblocked


def _seed_parity_releases(store: _Store) -> None:
    """Create the two exposure releases that the parity sequence will reconcile."""
    with store._transaction(write=True) as sql:
        sql.execute(
            "INSERT INTO exposure_releases (release_id, content_sha256, dataset_name, vault_high_water) "
            "VALUES ('release', 'digest', 'dataset', 'initial'), ('wave-release', 'wave-digest', 'waves', 'initial')",
        )
        _mint_exposure_ticket(sql)


def _burn_parity_disclosure(store: _Store, old: str, path: Path) -> tuple[Path, Path]:
    """Spend one lockbox ticket and two alpha waves after the snapshot."""
    vault_path = path / "vault.sqlite"
    vault = LockboxLedger(vault_path, create=True)
    vault.mint("ticket", LockboxManifest("ns", "study", "release", "a" * 64, 1), principal_id="worker:predictor")
    store.require_disclosure_incarnation(old)
    vault._burn("ticket", "prediction-digest")
    assert LockboxLedger(vault_path).ticket_state("ticket") is TicketState.PRE_READ_BURNED
    alpha_path = path / "alpha.sqlite"
    alpha = AlphaSpendingLedger(alpha_path, "preregistered-family")
    alpha.register_release(d.DatasetRelease("development", "b" * 64, "development"), "development", ("development",))
    alpha.register_release(d.DatasetRelease("wave-release", "c" * 64, "waves"), "confirmatory", ("part-1", "part-2"))
    for number in (1, 2):
        wave = f"wave-{number}"
        alpha.open_wave(wave, "wave-release", ("arm",), (f"part-{number}",))
        alpha.settle_slot(wave, "arm", None)
    with store._transaction(write=True) as sql:
        sql.execute("UPDATE exposure_releases SET waves_consumed = 2 WHERE release_id = 'wave-release'")
        sql.execute("UPDATE exposure_releases SET lockbox_consumed = 1 WHERE release_id = 'release'")
        sql.execute("UPDATE exposure_tickets SET state = 'PRE_READ_BURNED'")
    return vault_path, alpha_path


def _parity_reconcile(
    recovered: _Store, old: str, vault_path: Path, alpha_path: Path,
) -> tuple[list[tuple[Any, ...]], tuple[Any, ...]]:
    """Verify the restored fence and advance both ledgers using external readbacks."""
    new = recovered.health().store_incarnation_id
    assert old != new and recovered.health().reconciliation_required
    for incarnation in (old, new):
        with pytest.raises(ProtocolError) as fenced:
            recovered.require_disclosure_incarnation(incarnation)
        assert fenced.value.code is E.EXECUTION_UNKNOWN
    assert not _pending(recovered)

    def read_vault(incarnation: str, release_ids: tuple[str, ...]) -> VaultReadback:
        assert release_ids == ("release", "wave-release")
        spent = int(LockboxLedger(vault_path).ticket_state("ticket") is TicketState.PRE_READ_BURNED)
        with _raw(alpha_path) as ledger:
            row = ledger.execute("SELECT COUNT(*) FROM waves WHERE release_id = 'wave-release'").fetchone()
        assert row is not None
        waves = row[0]
        return VaultReadback(incarnation, {
            "release": DisclosureWatermark(0, spent, "vault:lockbox"),
            "wave-release": DisclosureWatermark(waves, 0, "vault:waves"),
        }, "vault:ledger")

    def read_compute(incarnation: str, prior: str) -> ExecutionReadback:
        assert prior == old
        return ExecutionReadback(incarnation, "runner:inventory")

    recovered.reconcile_restore(new, read_vault, read_compute)
    recovered.require_disclosure_incarnation(new)
    with pytest.raises(ProtocolError, match="prior store incarnation"):
        recovered.require_disclosure_incarnation(old)
    with pytest.raises(ProtocolError) as consumed:
        LockboxLedger(vault_path)._burn("ticket", "second-prediction")
    assert consumed.value.code is E.LOCKBOX_EXHAUSTED
    with recovered._transaction(write=False) as sql:
        spend = sql.execute("SELECT waves_consumed, lockbox_consumed, vault_high_water "
                            "FROM exposure_releases ORDER BY release_id").fetchall()
        ticket = sql.execute("SELECT state FROM exposure_tickets").fetchone()
    assert spend == [(0, 1, "vault:lockbox"), (2, 0, "vault:waves")] and ticket == ("OUTCOME_UNKNOWN",)
    return spend, ticket


def _parity_retry_and_export(
    recovered: _Store, inject_serialization_failure: Callable[[], int], path: Path,
) -> tuple[d.CommitReceipt, tuple[d.AuthorityEvent, ...], bytes]:
    """Check that retry and export preserve the same committed journal."""
    prior = recovered.snapshot(QUERY, OWNER).cursor
    retry_plan = d.CommitPlan(_receipt("retry"), (_event("after-recovery"),), outbox=(_outbox("retry-effect"),))
    failures = inject_serialization_failure()
    observed_attempts = []

    def apply(view: AuthorityView, _time: d.AuthorityTime) -> d.CommitPlan:
        observed_attempts.append(view.get_snapshot(QUERY).cursor)
        return retry_plan

    receipt = recovered.transact(SCOPE, apply)
    assert observed_attempts == [prior] * (1 + failures)
    assert receipt.cursor.seq == prior.seq + 1
    assert recovered.transact(SCOPE, lambda *_: retry_plan) == replace(receipt, replayed=True)
    journal = path / "events.jsonl"
    incremental = path / "incremental.jsonl"
    events = recovered.events(None, 100, OWNER).items
    assert recovered.export_events_jsonl(journal) == len(events)
    current = recovered.health().store_incarnation_id
    assert recovered.export_events_jsonl(incremental, after=prior, expected_incarnation=current) == 1
    assert incremental.read_bytes() == d.canonical_json(events[-1]) + b"\n"
    return receipt, events, journal.read_bytes()


def _authority_parity_sequence(
    store: _Store, capture: Callable[[], object], restore: Callable[[str], _Store],
    inject_serialization_failure: Callable[[], int], path: Path,
) -> tuple[object, ...]:
    """Collect observable results for comparison across backends."""
    admissions = _parity_admissions(store)
    _seed_parity_releases(store)
    old = store.health().store_incarnation_id
    capture()
    vault_path, alpha_path = _burn_parity_disclosure(store, old, path)
    recovered = restore(old)
    disclosures = _parity_reconcile(recovered, old, vault_path, alpha_path)
    journal = _parity_retry_and_export(recovered, inject_serialization_failure, path)
    return admissions, disclosures, journal, recovered.snapshot(QUERY, OWNER), recovered.health(), _pending(recovered)


def test_complex_command_sequence_has_sqlite_postgres_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(authority_migrations, "uuid4", lambda: UUID(int=1))
    monkeypatch.setattr(sqlite_store, "uuid4", lambda: UUID(int=2))
    local, cluster = tmp_path / "sqlite", tmp_path / "postgres"
    local.mkdir()
    cluster.mkdir()
    sqlite = SQLiteAuthorityStore(local / "authority.sqlite", volatile_demo=True, clock=lambda: TIME)
    backup = local / "backup.sqlite"

    def restore_sqlite(old: str) -> SQLiteAuthorityStore:
        assert old == UUID(int=1).hex
        return SQLiteAuthorityStore.restore(backup, local / "restored.sqlite", volatile_demo=True, clock=lambda: TIME)

    expected = _authority_parity_sequence(sqlite, lambda: sqlite.backup(backup), restore_sqlite, lambda: 0, local)
    with _postgres_parity_stores(cluster) as (original, restored, capture):
        pg = PostgresAuthorityStore(original.connect, clock=lambda: TIME)

        def restore_postgres(old: str) -> PostgresAuthorityStore:
            store = PostgresAuthorityStore(restored.connect, retry_delay_s=0, clock=lambda: TIME)
            assert store.fence_restored_snapshot(old) == store.health()
            return store

        def inject() -> int:
            restored.fail_commits[:] = ["40001"]
            return 1

        assert _authority_parity_sequence(pg, lambda: capture(pg), restore_postgres, inject, cluster) == expected
        assert restored.rollbacks == 1


def test_kernel_grant_and_observation_persist_allocator_custody(tmp_path: Path) -> None:
    path = tmp_path / "authority.sqlite"
    receipts = {}
    store = SQLiteAuthorityStore(path, volatile_demo=True, reservation_lookup=receipts.get)
    kernel = create_kernel(store)
    _start(kernel)
    initial_outbox = _pending(store)
    stage_spec = d.StageSpec("execute", "fit", ("runtime",), resources=d.ResourceSpec(exclusive=True))
    request = c.SubmitExperiment("study", c.ExperimentPayload(
        "experiment", "attempt", "arm", CONTRACT.eval_contract_id, "source", "cfg", (stage_spec,),
    ))
    submitted = kernel.submit(request, OWNER)
    assert submitted.error is None
    stage = submitted.response["stages"][0]
    allocator = d.ReservationReceipt(d.ReservationRef("alloc"), d.AllocationPlan(
        d.PoolRef("pool"), "inventory", ("device-a",), stage_spec.resources,
    ))
    place = d.StagePlacement(stage.invocation_key, allocator, d.BoundaryReceipt(d.BoundaryRef("boundary"), "nonce"),
                             d.IsolationAttestation(), store.health().store_incarnation_id, "placement")
    with pytest.raises(ProtocolError, match="allocator's reservation"):
        kernel.grant_stage(place, OWNER)
    assert store.snapshot(QUERY, OWNER).stages[0].state == d.StageState.READY
    assert len(_pending(store)) == len(initial_outbox) + 1
    assert {item.kind for item in _pending(store) if item not in initial_outbox} == {"place_stage"}
    receipts[allocator.ref] = allocator
    grant = kernel.grant_stage(place, OWNER).response["grant"]
    assert grant.reservation == allocator.ref
    with _raw(path) as sql:
        assert sql.execute("SELECT invocation_key, state FROM resource_reservations").fetchone() == (
            stage.invocation_key, "RESERVED",
        )

    native = d.ExecutionRef(stage.invocation_key, "process", "boot")
    for state in (d.StageState.STARTING, d.StageState.RUNNING):
        observed = kernel.observe_stage(d.StageUpdate(d.ExecutionObservation(
            stage.invocation_key, grant.fence, state, native,
        ), state.value), OWNER)
        assert observed.error is None
    proof = d.ReleaseProof(stage.invocation_key, grant.fence, "host:termination", tree_terminated=True)
    observed = kernel.observe_stage(d.StageUpdate(d.ExecutionObservation(
        stage.invocation_key, grant.fence, d.StageState.SUCCEEDED, native, exit_code=0, release_proof=proof,
    ), "complete"), OWNER)
    assert observed.error is None
    assert observed.response["stage"].termination_confirmed
    with _raw(path) as sql:
        assert sql.execute("SELECT state FROM resource_reservations").fetchone() == ("RELEASED",)
    assert any(item.kind == "release_stage" and item.payload["proof"] == proof for item in _pending(store))


def test_mount_probe_uses_most_specific_local_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mount = Path("/mock-local")
    monkeypatch.setattr(sqlite_store, "_mounts", lambda: iter([(Path("/"), "nfs"), (mount, "ext4")]))
    check_local_filesystem(mount / "authority.sqlite")
    assert SQLiteAuthorityStore(tmp_path / "authority.sqlite", volatile_demo=True).health().healthy


def test_mount_probe_refuses_ambiguous_stacked_mounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mount = tmp_path.resolve()
    monkeypatch.setattr(sqlite_store, "_mounts", lambda: iter([(mount, "fuse.sshfs"), (mount, "apfs")]))
    with pytest.raises(ProtocolError, match="persistent local disk"):
        check_local_filesystem(mount / "authority.sqlite")


def test_restore_never_requeues_an_invocation_that_executed_after_backup(tmp_path: Path) -> None:
    original = SQLiteAuthorityStore(tmp_path / "authority.sqlite", volatile_demo=True)
    kernel = create_kernel(original)
    _start(kernel)
    stage_spec = d.StageSpec("fit", "fit", ("runtime",))
    request = c.SubmitExperiment("study", c.ExperimentPayload(
        "experiment", "attempt", "arm", CONTRACT.eval_contract_id, "source", "cfg", (stage_spec,),
    ))
    submitted = kernel.submit(request, OWNER)
    ready = submitted.response["stages"][0]
    backup = original.backup(tmp_path / "backup.sqlite")
    restored = SQLiteAuthorityStore.restore(backup, tmp_path / "restored.sqlite", volatile_demo=True)
    restored.reconcile_restore(
        restored.health().store_incarnation_id,
        lambda new, _: VaultReadback(new, {}, "vault:ledger"),
        lambda new, _: ExecutionReadback(new, "host:inventory", executed_invocations=(ready.invocation_key,)),
    )
    snapshot = restored.snapshot(QUERY, OWNER)
    assert snapshot.attempts[0].state == d.AttemptState.CRASHED
    assert snapshot.stages[0].state == d.StageState.CRASHED
    assert not {item.kind for item in _pending(restored)} & {"launch_stage", "place_stage"}


@pytest.mark.parametrize("release_pending", [False, True])
def test_restore_between_stages_places_only_prediction(tmp_path, release_pending):
    original = SQLiteAuthorityStore(tmp_path / "authority.sqlite", volatile_demo=True)
    kernel = create_kernel(original)
    _start(kernel)
    stages = (d.StageSpec("fit", "fit", ("true",)), d.StageSpec("predict", "predict", ("true",), needs=("fit",)))
    result = kernel.submit(c.SubmitExperiment("study", c.ExperimentPayload(
        "exp", "attempt", "arm", CONTRACT.eval_contract_id, "src", "cfg", stages,
    )), OWNER)
    fit, predict = result.response["stages"]
    fence = d.ExecutionFence(original.health().store_incarnation_id, 1)
    original.transact(SCOPE, lambda *_: d.CommitPlan(changes=d.AuthorityChanges(
        attempts=(replace(result.response["attempt"], state=d.AttemptState.RUNNING),),
        stages=(replace(fit, state=d.StageState.SUCCEEDED, execution_fence=fence, termination_confirmed=True,
                        release_pending=release_pending, output_manifest_ref="verified"),
                replace(predict, state=d.StageState.READY)),
    )))
    restored = SQLiteAuthorityStore.restore(original.backup(tmp_path / "save"), tmp_path / "new", volatile_demo=True)
    proof = d.ReleaseProof(fit.invocation_key, fence, "exit", tree_terminated=True)
    restored.reconcile_restore(
        restored.health().store_incarnation_id, lambda new, _: VaultReadback(new, {}, "vault"),
        lambda new, _: ExecutionReadback(new, "inventory", release_proofs=(proof,) if release_pending else ()),
    )
    snap = restored.snapshot(QUERY, OWNER)
    assert snap.attempts[0].state == d.AttemptState.READY and not snap.reconciliation_required
    assert snap.stages[0].state == d.StageState.SUCCEEDED and not snap.stages[0].release_pending
    assert [item.subject_id for item in _pending(restored) if item.kind == "place_stage"] == [predict.invocation_key]


@pytest.mark.parametrize("cost", [None, 0])
def test_restored_cost_reserve_survives_unknown_charge(tmp_path, cost):
    original = SQLiteAuthorityStore(tmp_path / "authority", volatile_demo=True)
    kernel = create_kernel(original)
    kernel.start(c.StartCommand(create_spec=c.CreateStudySpec("study", "task"), domain="domain",
                                protocol=c.ProtocolSpec(eval_contracts=(CONTRACT,), device_hours_cap=2)), OWNER)
    fit = d.StageSpec("fit", "fit", ("true",), resources=d.ResourceSpec(topology="2gpu"), timeout_s=3600)
    payload = c.ExperimentPayload("e", "a", "arm", "eval", "src", "cfg", (fit,))
    inv = kernel.submit(c.SubmitExperiment("study", payload), OWNER).response["stages"][0].invocation_key
    restored = SQLiteAuthorityStore.restore(original.backup(tmp_path / "save"), tmp_path / "new", volatile_demo=True)
    inc = restored.health().store_incarnation_id
    restored.reconcile_restore(
        inc, lambda new, _: VaultReadback(new, {}, "vault"),
        lambda new, _: ExecutionReadback(new, "inventory", executed_invocations=(inv,),
                                         device_hours_by_invocation={} if cost is None else {inv: cost}),
    )
    assert restored.snapshot(QUERY, OWNER).attempts[0].pending_cost_invocations == (inv,)
    pending = replace(payload, attempt_id="b", experiment_id="b", stages=(replace(fit, timeout_s=1800),))
    assert create_kernel(restored).submit(c.SubmitExperiment("study", pending), OWNER).error.code == E.ADMISSION_REFUSED
    restored.settle_recovery_cost("ns", inc, inv, 1, "runner:bound-time")
    settled = restored.snapshot(QUERY, OWNER).attempts[0]
    assert settled.device_hours_spent == 1 and not settled.pending_cost_invocations
    with pytest.raises(ProtocolError):
        restored.settle_recovery_cost("ns", inc, inv, 1, "runner:bound-time")


def test_bundle_deadline_includes_locked_auxiliary_journal(tmp_path):
    from time import monotonic

    from looplab.adapters.authority.state_backup import backup_state_bundle

    root = tmp_path / "journals"
    root.mkdir()
    SQLiteAuthorityStore(root / "authority.sqlite", volatile_demo=True)
    with closing(sqlite3.connect(root / "waves.sqlite")) as db:
        db.execute("CREATE TABLE sample(id INTEGER)")
        db.execute("BEGIN EXCLUSIVE")
        start = monotonic()
        with pytest.raises(ValueError):
            backup_state_bundle(root, tmp_path / "backup", timeout_s=1, volatile_demo=True)
        assert monotonic() - start < 4
        assert not (tmp_path / "backup" / "LATEST_SNAPSHOT.json").exists()


@pytest.mark.parametrize("cost", [None, 0.0])
def test_restored_cpu_stage_does_not_create_phantom_device_cost_debt(tmp_path, cost):
    original = SQLiteAuthorityStore(tmp_path / "authority", volatile_demo=True)
    kernel = create_kernel(original)
    kernel.start(c.StartCommand(create_spec=c.CreateStudySpec("study", "task"), domain="domain",
                                protocol=c.ProtocolSpec(eval_contracts=(CONTRACT,), device_hours_cap=2)), OWNER)
    prep = d.StageSpec("prep", "prepare", ("true",), resources=d.ResourceSpec(cpu_cores=2), timeout_s=60)
    payload = c.ExperimentPayload("e-cpu", "a-cpu", "arm", "eval", "src", "cfg", (prep,))
    inv = kernel.submit(c.SubmitExperiment("study", payload), OWNER).response["stages"][0].invocation_key
    restored = SQLiteAuthorityStore.restore(original.backup(tmp_path / "save"), tmp_path / "new", volatile_demo=True)
    inc = restored.health().store_incarnation_id
    restored.reconcile_restore(
        inc, lambda new, _: VaultReadback(new, {}, "vault"),
        lambda new, _: ExecutionReadback(new, "inventory", executed_invocations=(inv,),
                                         device_hours_by_invocation={} if cost is None else {inv: cost}),
    )
    attempt = restored.snapshot(QUERY, OWNER).attempts[0]
    assert attempt.state == d.AttemptState.CRASHED and attempt.pending_cost_invocations == ()
    fit = d.StageSpec("fit", "fit", ("true",), resources=d.ResourceSpec(topology="2gpu"), timeout_s=3600)
    next_payload = c.ExperimentPayload("e-gpu", "a-gpu", "arm", "eval", "src2", "cfg2", (fit,))
    admitted = create_kernel(restored).submit(c.SubmitExperiment("study", next_payload), OWNER)
    assert admitted.error is None
