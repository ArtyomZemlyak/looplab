"""Contract coverage for authority commits, storage backends, and restore fencing."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

import pytest

from looplab_v2 import create_kernel
from looplab_v2.adapters.authority import (
    DisclosureWatermark, ExecutionReadback, PostgresAuthorityStore, SQLiteAuthorityStore, VaultReadback,
    check_local_filesystem,
)
from looplab_v2.adapters.authority import sqlite_store
from looplab_v2.adapters.authority.migrations import AUTHORITY_TABLES, Migration, migrations_for
from looplab_v2.protocol import commands as c, dto as d
from looplab_v2.protocol.errors import ErrorCode as E, ProtocolError

SCOPE = d.LockScope("ns", ("namespace",))
QUERY = d.AuthorityQuery("ns")
OWNER = d.AccessContext("owner", "ns", "owner-session", "owner")
WORKER = d.AccessContext("worker", "ns", "worker-session", capabilities=("claim", "ack", "read"))
CONTRACT = d.EvalContract("eval", "closure", "release", "score")
TIME = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


@contextmanager
def _raw(path):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        yield connection


class _RetryableDatabaseError(Exception):
    def __init__(self, sqlstate):
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


class _PostgresHarness:
    """DBAPI adapter with transactional SQLite rows and PostgreSQL fault injection."""

    def __init__(self, path):
        self.path = path
        self.fail_commits = []
        self.statements = []
        self.rollbacks = 0

    def connect(self):
        return _PostgresConnection(self)


class _PostgresConnection:
    def __init__(self, harness):
        self.harness = harness
        self.db = sqlite3.connect(harness.path, isolation_level=None)
        self.db.execute("PRAGMA foreign_keys = ON")

    def cursor(self):
        return _PostgresCursor(self.db.cursor(), self.harness)

    def commit(self):
        if self.harness.fail_commits:
            raise _RetryableDatabaseError(self.harness.fail_commits.pop(0))
        self.db.commit()

    def rollback(self):
        self.harness.rollbacks += 1
        self.db.rollback()

    def close(self):
        self.db.close()


class _PostgresCursor:
    def __init__(self, cursor, harness):
        self.cursor = cursor
        self.harness = harness

    def execute(self, statement, parameters=()):
        self.harness.statements.append(statement)
        if statement.startswith("SET TRANSACTION ISOLATION LEVEL"):
            statement = "BEGIN" if statement.endswith("READ ONLY") else "BEGIN IMMEDIATE"
        if statement.startswith("SELECT pg_advisory_xact_lock"):
            statement, parameters = "SELECT 1", ()
        statement = statement.replace("BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
                                      "INTEGER PRIMARY KEY AUTOINCREMENT").replace("%s", "?")
        self.cursor.execute(statement, parameters)

    def fetchone(self):
        return self.cursor.fetchone()

    def fetchall(self):
        return self.cursor.fetchall()

    def close(self):
        self.cursor.close()


@pytest.fixture(params=["sqlite", "postgres"])
def authority(request, tmp_path):
    path = tmp_path / "authority.sqlite"
    now = [TIME]
    if request.param == "sqlite":
        store = SQLiteAuthorityStore(path, volatile_demo=True, clock=lambda: now[0])
    else:
        harness = _PostgresHarness(path)
        store = PostgresAuthorityStore(harness.connect, retry_delay_s=0, clock=lambda: now[0])
    return store, path, now


def _start(kernel, study_id="study", actor=OWNER, key="start"):
    return kernel.start(c.StartCommand(
        create_spec=c.CreateStudySpec(study_id, "task"), domain="domain",
        protocol=c.ProtocolSpec(eval_contracts=(CONTRACT,)), idempotency_key=key,
    ), actor)


def _event(event_id, *, study="study", namespace="ns", **payload):
    return d.AuthorityEvent(event_id, namespace, "fact.recorded", OWNER.principal_id, payload, study, 1)


def _outbox(action_id, *, kind="deliver", subject="subject"):
    return d.OutboxItem(d.ActionKey(action_id), "ns", "study", kind, subject, {"text": "λ"})


def _receipt(key, digest="first", **payload):
    return d.CommandReceipt(d.CommandKey("owner", "scope", key), digest, payload)


def _pending(store):
    return store.pending_outbox(OWNER, expected_incarnation=store.health().store_incarnation_id)


def _grant_rows(store, *, invocation="invoke", suffix="", state=d.StageState.GRANTED):
    experiment = d.Experiment("exp" + suffix, "study", "arm", CONTRACT, 1)
    attempt = d.Attempt("try" + suffix, experiment.experiment_id, "study", 1, 1, "source", "cfg",
                        state=d.AttemptState.STARTING)
    spec = d.StageSpec("stage", "vendor.custom", ("execute",), resources=d.ResourceSpec(exclusive=True))
    stage = d.StageRun(attempt.attempt_id, spec.stage_id, 1, spec.role, invocation, state,
                       spec, d.ExecutionFence(store.health().store_incarnation_id, 1),
                       d.ReservationRef("r" + suffix), d.BoundaryRef("boundary"))
    plan = d.AllocationPlan(d.PoolRef("pool"), "inventory", ("device-b", "device-a"), spec.resources)
    return experiment, attempt, stage, d.ReservationReceipt(stage.reservation_ref, plan)


def test_atomic_plan_commits_entities_receipt_events_reservation_and_outbox(authority):
    store, path, _ = authority
    _start(create_kernel(store))
    exp, attempt, stage, reservation = _grant_rows(store)
    card = d.Card("card", "study", "hypothesis", state=d.CardState.ADMITTED)
    exp = replace(exp, card_id=card.card_id)
    envelope = d.TaskEnvelope("obligation", "input", 1, "schema", {"nested": ["value"]})
    ob = d.Obligation(envelope.obligation_id, "ns", "study", "vendor.blade", envelope)
    guard = d.Guard("guard", "ns", "domain", "scope", "vendor.guard", "fingerprint")
    problem = d.Problem("ns", "problem", "criterion")
    occurrence = d.ProblemOccurrence("occurrence", "ns", problem.problem_id, "study", "domain")
    launch = _outbox("launch", kind="launch_stage", subject=stage.invocation_key)
    changes = d.AuthorityChanges(cards=(card,), experiments=(exp,), attempts=(attempt,), stages=(stage,),
                                 obligations=(ob,), guards=(guard,), problems=(problem,), occurrences=(occurrence,))
    receipt = _receipt("apply", stage=stage, custom={"$type": "Study", "value": "raw payload"})

    def apply(view, time):
        assert time.store_incarnation_id == stage.execution_fence.store_incarnation_id
        assert view.get_receipt(receipt.key) is None
        view.reserve_resources(stage.invocation_key, reservation)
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
    assert _pending(store) == (launch,)
    assert store.acknowledge_outbox(OWNER, launch.key, expected_incarnation=snapshot.store_incarnation_id)
    assert store.acknowledge_outbox(OWNER, launch.key, expected_incarnation=snapshot.store_incarnation_id)
    assert _pending(store) == ()

    proof = d.ReleaseProof(stage.invocation_key, stage.execution_fence, "runner exit", tree_terminated=True)

    def settle(view, _time):
        view.release_resources(proof)
        return d.CommitPlan(changes=d.AuthorityChanges(stages=(
            replace(stage, state=d.StageState.FAILED, termination_confirmed=True),
        )))

    store.transact(SCOPE, settle)
    with _raw(path) as sql:
        assert sql.execute("SELECT DISTINCT state FROM resource_reservations").fetchall() == [("RELEASED",)]


def test_late_outbox_failure_rolls_back_every_prior_write(authority):
    store, path, _ = authority
    _start(create_kernel(store))
    existing = _outbox("duplicate")
    store.transact(SCOPE, lambda *_: d.CommitPlan(outbox=(existing,)))
    exp, attempt, stage, reservation = _grant_rows(store)
    guard = d.Guard("guard", "ns", "domain", "scope", "any-kind", "f")
    receipt = _receipt("rollback")

    def apply(view, _time):
        view.reserve_resources(stage.invocation_key, reservation)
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
    assert _pending(store) == (existing,)
    with _raw(path) as sql:
        assert sql.execute("SELECT COUNT(*) FROM resource_reservations").fetchone() == (0,)
        assert sql.execute("SELECT COUNT(*) FROM command_receipts WHERE command_id = ?", ("rollback",)).fetchone() == (0,)


def test_idempotent_retry_replays_original_receipt_and_mismatch_is_409(authority):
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


def test_concurrent_same_key_has_one_event_and_one_receipt(tmp_path):
    path = tmp_path / "authority.sqlite"
    first, second = SQLiteAuthorityStore(path, volatile_demo=True), SQLiteAuthorityStore(path, volatile_demo=True)

    def send(index):
        return _start(create_kernel((first, second)[index % 2]))

    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = tuple(pool.map(send, range(16)))
    assert all(receipt == receipts[0] for receipt in receipts)
    assert len(second.events(None, 100, OWNER).items) == 1


def test_kernel_fences_revision_driver_term_and_claim_after_reassignment(authority):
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


def test_namespace_visibility_deterministic_export_and_pagination(authority, tmp_path):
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
    assert second.next_cursor is None
    assert len(store.events(None, 10, other).items) == 1
    assert store.snapshot(QUERY, OWNER).fact_refs == ("visible-proof",)
    with pytest.raises(ProtocolError) as error:
        store.snapshot(QUERY, other)
    assert error.value.code == E.FORBIDDEN_CAPABILITY

    left, right, restricted = (tmp_path / name for name in ("events.jsonl", "again.jsonl", "visible.jsonl"))
    assert store.export_events_jsonl(left) == store.export_events_jsonl(right) == 4
    assert left.read_bytes() == right.read_bytes()
    assert store.export_events_jsonl(restricted, OWNER) == 2
    lines = [json.loads(line) for line in left.read_bytes().splitlines()]
    assert [row["seq"] for row in lines] == [1, 2, 3, 4]
    assert [row["event_id"] for row in lines[-2:]] == ["visible", "hidden"]
    assert b"caf\xc3\xa9" in left.read_bytes()


def test_restore_fences_lockbox_and_alpha_spend_and_keeps_custody(tmp_path):
    path = tmp_path / "authority.sqlite"
    original = SQLiteAuthorityStore(path, volatile_demo=True)
    _start(create_kernel(original))
    exp, attempt, stage, reservation = _grant_rows(original, state=d.StageState.RUNNING)

    def apply(view, _time):
        view.reserve_resources(stage.invocation_key, reservation, active=True)
        return d.CommitPlan(
            changes=d.AuthorityChanges(experiments=(exp,), attempts=(attempt,), stages=(stage,)),
            outbox=(_outbox("old-launch", kind="launch_stage", subject=stage.invocation_key),),
        )

    original.transact(SCOPE, apply)
    with _raw(path) as sql:
        sql.execute("INSERT INTO exposure_releases (release_id, content_sha256, dataset_name, vault_high_water) "
                    "VALUES ('release', 'sha', 'dataset', 'initial')")
        sql.execute("INSERT INTO exposure_tickets (ticket_id, release_id, study_id, tier, alpha_allocated, state, "
                    "manifest_digest) VALUES ('ticket', 'release', 'study', 'FINAL_LOCKBOX', 0.025, 'MINTED', 'design')")
    old = original.health().store_incarnation_id
    backup = original.backup(tmp_path / "backup.sqlite")
    with pytest.raises(ProtocolError, match="through restore"):
        SQLiteAuthorityStore(backup, volatile_demo=True)

    vault_db = tmp_path / "independent-vault.sqlite"
    with _raw(vault_db) as sql:
        sql.execute("CREATE TABLE spend (release_id TEXT PRIMARY KEY, waves INT, lockbox INT)")
        sql.execute("INSERT INTO spend VALUES ('release', 2, 1)")
    with _raw(path) as sql:
        sql.execute("UPDATE exposure_releases SET waves_consumed = 2, lockbox_consumed = 1")
        sql.execute("UPDATE exposure_tickets SET state = 'PRE_READ_BURNED'")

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
    assert _pending(restored) == ()
    assert restored.snapshot(QUERY, OWNER).stages[0].state is d.StageState.UNKNOWN
    with _raw(restored_path) as sql:
        assert sql.execute("SELECT state FROM exposure_tickets").fetchone() == ("OUTCOME_UNKNOWN",)
        assert sql.execute("SELECT DISTINCT state FROM resource_reservations").fetchall() == [("UNKNOWN_HELD",)]

    def read_vault(incarnation, releases):
        assert releases == ("release",)
        with _raw(vault_db) as sql:
            counters = sql.execute("SELECT waves, lockbox FROM spend WHERE release_id = ?", releases).fetchone()
        return VaultReadback(incarnation, {"release": DisclosureWatermark(*counters, "vault:watermark")},
                             "vault:ledger")

    def read_runner(incarnation, prior):
        assert prior == old
        proof = d.ReleaseProof(stage.invocation_key, stage.execution_fence, "host:ledger", tree_terminated=True)
        return ExecutionReadback(incarnation, "host:inventory", release_proofs=(proof,))

    with pytest.raises(ProtocolError, match="incomplete"):
        restored.reconcile_restore(current, lambda incarnation, _: VaultReadback(incarnation, {}, "vault:ledger"), read_runner)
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
    assert not restored.health().reconciliation_required
    assert restored.snapshot(QUERY, OWNER).stages[0].state is d.StageState.CRASHED
    assert _pending(restored) == ()
    with _raw(restored_path) as sql:
        assert sql.execute("SELECT waves_consumed, lockbox_consumed, vault_high_water FROM exposure_releases").fetchone() == (
            2, 1, "vault:watermark",
        )
        assert sql.execute("SELECT DISTINCT state FROM resource_reservations").fetchall() == [("RELEASED",)]
        assert sql.execute("SELECT state FROM exposure_tickets").fetchone() == ("OUTCOME_UNKNOWN",)


@pytest.mark.parametrize("kind", ["fuse.sshfs", "fuse.s3fs", "nfs4", "cifs", "smbfs", "tmpfs", "unknown"])
def test_hot_path_filesystem_refuses_remote_volatile_and_unknown_mounts(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(sqlite_store, "_mounts", lambda: iter([(Path("/"), "ext4"), (tmp_path.resolve(), kind)]))
    target = tmp_path / "authority.sqlite"
    with pytest.raises(ProtocolError) as error:
        SQLiteAuthorityStore(target)
    assert error.value.code is E.ISOLATION_UNENFORCEABLE
    assert error.value.http_status == 412 and not target.exists()
    assert SQLiteAuthorityStore(target, volatile_demo=True).health().healthy


def test_missing_mount_information_fails_closed(tmp_path, monkeypatch):
    def denied():
        raise PermissionError("Mount information unavailable")

    monkeypatch.setattr(sqlite_store, "_mounts", denied)
    with pytest.raises(ProtocolError, match="Cannot verify"):
        check_local_filesystem(tmp_path / "authority.sqlite")


def test_schema_pragmas_dynamic_kinds_and_migration_phases(tmp_path):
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
        assert schema == AUTHORITY_TABLES and len(schema) == 24
        sql.execute("INSERT INTO blade_kinds VALUES ('new-kind', 'schema', 1, 0)")
        sql.execute("INSERT INTO blade_revisions VALUES ('blade', '1', 'new-kind', 'digest', 'code', '{}', "
                    "'shadow', 1, 'owner', 'time')")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            sql.execute("INSERT INTO blade_revisions VALUES ('blade', '2', 'unregistered', 'new-digest', 'code', "
                        "'{}', 'shadow', 1, 'owner', 'time')")

    step = Migration(
        2, expand=("CREATE TABLE expanded (value INTEGER)",), backfill=("INSERT INTO expanded VALUES (1)",),
        verify=("SELECT COUNT(*) = 1 FROM expanded",), switch=("ALTER TABLE expanded RENAME TO switched",),
    )
    migrations = (*migrations_for("sqlite"), step)
    assert store.migrate(dry_run=True, migrations=migrations) == (2,)
    assert store.health().healthy
    with _raw(path) as sql:
        assert not sql.execute("SELECT name FROM sqlite_master WHERE name IN ('expanded', 'switched')").fetchall()
    with pytest.raises(ProtocolError, match="failed verification"):
        store.migrate(migrations=(*migrations[:-1], replace(step, verify=("SELECT 0",))))
    assert store.health().healthy
    assert store.migrate(migrations=migrations) == (2,)
    assert store.migrate(migrations=migrations) == ()
    with _raw(path) as sql:
        assert sql.execute("SELECT value FROM switched").fetchall() == [(1,)]
        assert sql.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone() == ("2",)
    assert not store.health().healthy
    with pytest.raises(ProtocolError, match="schema version"):
        store.transact(SCOPE, lambda *_: pytest.fail("An older writer must never run its callback"))


def test_postgres_retries_serialization_and_deadlock_without_repeating_commits(tmp_path):
    harness = _PostgresHarness(tmp_path / "postgres-model.sqlite")
    store = PostgresAuthorityStore(harness.connect, retry_delay_s=0, max_retries=2, clock=lambda: TIME)
    _start(create_kernel(store))
    harness.fail_commits[:] = ["40001", "40P01"]
    callbacks = []

    def apply(view, time):
        snapshot = view.get_snapshot(QUERY)
        callbacks.append(snapshot.cursor.seq)
        return d.CommitPlan(_receipt("pg"), (_event("pg-event"),), outbox=(_outbox("pg-outbox"),))

    result = store.transact(SCOPE, apply)
    assert callbacks == [1, 1, 1] and harness.rollbacks == 2
    assert result.receipt.committed_seq == 2 and len(_pending(store)) == 1
    assert len(store.events(None, 10, OWNER).items) == 2
    assert "SET TRANSACTION ISOLATION LEVEL SERIALIZABLE" in harness.statements
    assert "UPDATE schema_meta SET value = value WHERE key = %s" in harness.statements
    assert "SELECT pg_advisory_xact_lock(%s)" in harness.statements
    assert any("BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY" in statement for statement in harness.statements)

    harness.fail_commits[:] = ["40001"] * 3
    with pytest.raises(_RetryableDatabaseError, match="40001"):
        store.transact(SCOPE, lambda *_: d.CommitPlan(events=(_event("never-committed"),)))
    assert [event.event_id for event in store.events(d.Cursor(1), 10, OWNER).items] == ["pg-event"]


def test_kernel_grant_and_observation_persist_allocator_custody(tmp_path):
    path = tmp_path / "authority.sqlite"
    receipts = {}
    store = SQLiteAuthorityStore(path, volatile_demo=True, reservation_lookup=receipts.get)
    kernel = create_kernel(store)
    _start(kernel)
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
    assert {item.kind for item in _pending(store)} == {"place_stage"}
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


def test_mount_probe_uses_most_specific_local_mount(tmp_path, monkeypatch):
    mount = tmp_path.resolve()
    monkeypatch.setattr(sqlite_store, "_mounts", lambda: iter([(Path("/"), "nfs"), (mount, "ext4")]))
    assert SQLiteAuthorityStore(mount / "authority.sqlite").health().healthy


def test_restore_never_requeues_an_invocation_that_executed_after_backup(tmp_path):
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
    assert _pending(restored) == ()
