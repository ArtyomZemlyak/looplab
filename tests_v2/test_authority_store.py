"""Contract coverage for authority commits, storage backends, and restore fencing."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import UUID, uuid4

import pytest

from looplab_v2 import create_kernel
from looplab_v2.adapters.authority import (
    DisclosureWatermark, ExecutionReadback, PostgresAuthorityStore, SQLiteAuthorityStore, VaultReadback,
    check_local_filesystem,
)
from looplab_v2.adapters.authority import migrations as authority_migrations, sqlite_store
from looplab_v2.adapters.authority.migrations import (
    AUTHORITY_TABLES, KIND_REGISTRIES, Migration, migrations_for, run_migrations, set_meta,
)
from looplab_v2.adapters.isolation.blind_vault import LockboxLedger, LockboxManifest, TicketState
from looplab_v2.core.policy import KillList
from looplab_v2.packs.trust.alpha_spending import AlphaSpendingLedger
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

    def __init__(self, path, *, connect=None):
        self.path = path
        self.native_connect = connect
        self.fail_commits = []
        self.statements = []
        self.rollbacks = 0

    def connect(self):
        return _PostgresConnection(self)


class _PostgresConnection:
    def __init__(self, harness):
        self.harness = harness
        if harness.native_connect is None:
            self.db = sqlite3.connect(harness.path, isolation_level=None)
            self.db.execute("PRAGMA foreign_keys = ON")
        else:
            self.db = harness.native_connect()

    def cursor(self):
        return _PostgresCursor(self.db.cursor(), self.harness)

    def commit(self):
        if self.harness.fail_commits:
            state = self.harness.fail_commits.pop(0)
            if self.harness.native_connect is not None:
                self.db.execute(f"DO $$ BEGIN RAISE SQLSTATE '{state}'; END $$")
            raise _RetryableDatabaseError(state)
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


def _start(kernel, study_id="study", actor=OWNER, key="start", domain="domain"):
    return kernel.start(c.StartCommand(
        create_spec=c.CreateStudySpec(study_id, "task"), domain=domain,
        protocol=c.ProtocolSpec(eval_contracts=(CONTRACT,)), idempotency_key=key,
    ), actor)


def _event(event_id, *, study="study", namespace="ns", **payload):
    return d.AuthorityEvent(event_id, namespace, "fact.recorded", OWNER.principal_id, payload, study, 1)


def _outbox(action_id, *, kind="deliver", subject="subject"):
    return d.OutboxItem(d.ActionKey(action_id), "ns", "study", kind, subject, {"text": "λ"})


def _launch_effect(action_id, stage):
    grant = d.ExecutionGrant(stage.invocation_key, "request", stage.execution_fence, stage.reservation_ref,
                             stage.boundary, stage.spec)
    return d.OutboxItem(d.ActionKey(action_id), "ns", "study", "launch_stage", stage.invocation_key, {"grant": grant})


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
    assert _pending(store) == (*initial_outbox, launch)
    assert store.acknowledge_outbox(OWNER, launch.key, expected_incarnation=snapshot.store_incarnation_id)
    assert store.acknowledge_outbox(OWNER, launch.key, expected_incarnation=snapshot.store_incarnation_id)
    assert _pending(store) == initial_outbox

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
    initial_outbox = _pending(store)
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
    assert _pending(store) == initial_outbox and existing in initial_outbox
    with _raw(path) as sql:
        assert sql.execute("SELECT COUNT(*) FROM resource_reservations").fetchone() == (0,)
        assert sql.execute("SELECT COUNT(*) FROM guard_kinds WHERE kind_id = 'any-kind'").fetchone() == (0,)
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


def test_restore_fences_lockbox_and_alpha_spend_and_keeps_custody(tmp_path):
    path = tmp_path / "authority.sqlite"
    original = SQLiteAuthorityStore(path, volatile_demo=True)
    _start(create_kernel(original))
    exp, attempt, stage, reservation = _grant_rows(original, state=d.StageState.RUNNING)

    def apply(view, _time):
        view.reserve_resources(stage.invocation_key, reservation, active=True)
        return d.CommitPlan(
            changes=d.AuthorityChanges(experiments=(exp,), attempts=(attempt,), stages=(stage,)),
            outbox=(_launch_effect("old-launch", stage),),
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
    assert not _pending(restored)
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
    with pytest.raises(ProtocolError, match="prior store incarnation"):
        restored.transact(SCOPE, lambda *_: d.CommitPlan(outbox=(_launch_effect("stale-launch", stage),)))
    assert not restored.health().reconciliation_required
    assert restored.snapshot(QUERY, OWNER).stages[0].state is d.StageState.CRASHED
    assert not {item.kind for item in _pending(restored)} & {"launch_stage", "place_stage"}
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
    assert kind in str(error.value) and "persistent local disk" in str(error.value)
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
        3, expand=("CREATE TABLE expanded (value INTEGER)",), backfill=("INSERT INTO expanded VALUES (1)",),
        verify=("SELECT COUNT(*) = 1 FROM expanded",), switch=("ALTER TABLE expanded RENAME TO switched",),
    )
    migrations = (*migrations_for("sqlite"), step)
    assert store.migrate(dry_run=True, migrations=migrations) == (3,)
    assert store.health().healthy
    with _raw(path) as sql:
        assert not sql.execute("SELECT name FROM sqlite_master WHERE name IN ('expanded', 'switched')").fetchall()
    with pytest.raises(ProtocolError, match="failed verification"):
        store.migrate(migrations=(*migrations[:-1], replace(step, verify=("SELECT 0",))))
    assert store.health().healthy
    assert store.migrate(migrations=migrations) == (3,)
    assert store.migrate(migrations=migrations) == ()
    with _raw(path) as sql:
        assert sql.execute("SELECT value FROM switched").fetchall() == [(1,)]
        assert sql.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone() == ("3",)
    assert not store.health().healthy
    with pytest.raises(ProtocolError, match="schema version"):
        store.transact(SCOPE, lambda *_: pytest.fail("An older writer must never run its callback"))


def test_restore_upgrades_v1_backup_and_backfills_dynamic_kinds(tmp_path):
    backup = tmp_path / "v1-backup.sqlite"
    guard = d.Guard("guard", "ns", "domain", "scope", "vendor.guard", "fingerprint")
    with _raw(backup) as sql:
        run_migrations(sql, migrations_for("sqlite")[:1], TIME)
        sql.execute("INSERT INTO namespaces (namespace_id, policy_ref, created_at_utc) VALUES ('ns', '', 'time')")
        sql.execute(
            "INSERT INTO authoritative_guards (guard_id, namespace_id, domain_id, scope_key, guard_kind, fingerprint, "
            "strikes, active, evidence_refs_json, created_at_utc, record_json) VALUES (?, ?, ?, ?, ?, ?, ?, 1, '[]', 'time', ?)",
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


def test_postgres_retries_serialization_and_deadlock_without_repeating_commits(tmp_path):
    harness = _PostgresHarness(tmp_path / "postgres-model.sqlite")
    store = PostgresAuthorityStore(harness.connect, retry_delay_s=0, max_retries=2, clock=lambda: TIME)
    _start(create_kernel(store))
    initial_outbox = _pending(store)
    harness.fail_commits[:] = ["40001", "40P01"]
    callbacks = []

    def apply(view, time):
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


@contextmanager
def _postgres_parity_stores(path):
    """Use a native PostgreSQL test server when a DSN is configured."""
    dsn = os.environ.get("LOOPLAB_TEST_POSTGRES_DSN") or os.environ.get("LOOPLAB_PORT_TEST_POSTGRES_DSN")
    if not dsn:
        original = _PostgresHarness(path / "authority.sqlite")
        restored = _PostgresHarness(path / "restored.sqlite")

        def capture(_store):
            with closing(sqlite3.connect(original.path)) as source, closing(sqlite3.connect(restored.path)) as copy:
                source.backup(copy)

        yield original, restored, capture
        return

    import psycopg

    source_schema = f"ll_authority_{uuid4().hex}"
    restore_schema = f"{source_schema}_restore"
    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute(f"CREATE SCHEMA {source_schema}")
        db.execute(f"CREATE SCHEMA {restore_schema}")
        try:
            original = _PostgresHarness(None, connect=lambda: psycopg.connect(dsn, options=f"-c search_path={source_schema}"))
            restored = _PostgresHarness(None, connect=lambda: psycopg.connect(dsn, options=f"-c search_path={restore_schema}"))

            def capture(store):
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

            yield original, restored, capture
        finally:
            db.execute(f"DROP SCHEMA {restore_schema} CASCADE")
            db.execute(f"DROP SCHEMA {source_schema} CASCADE")


def _authority_parity_sequence(store, capture, restore, inject_serialization_failure, path):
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

        def record_strike(view, _time):
            guard = KillList.strike(view.get_snapshot(QUERY).guards, "ns", "domain", "main",
                                   d.content_digest("intervention"), ref)
            assert guard.active is (number == 3)
            return d.CommitPlan(_receipt(ref), (_event(ref, fact_ref=ref),), d.AuthorityChanges(guards=(guard,)))

        store.transact(SCOPE, record_strike)

    def submit(study, scope, name):
        return kernel.submit(c.SubmitExperiment(study, c.ExperimentPayload(
            name, f"attempt-{name}", "arm", CONTRACT.eval_contract_id, "source", "cfg",
            (d.StageSpec("run", "custom.fit", ("train",)),), intervention="intervention", scope_key=scope,
        ), idempotency_key=name), OWNER)

    blocked = submit("study", "main", "blocked")
    assert blocked.http_status == 422 and blocked.error.code is E.ADMISSION_REFUSED
    assert submit("study", "main", "blocked") == blocked
    unblocked = (submit("study", "other-scope", "other-scope"), submit("other-study", "main", "other-domain"))
    assert all(receipt.error is None for receipt in unblocked)
    with store._transaction(write=True) as sql:
        sql.execute(
            "INSERT INTO exposure_releases (release_id, content_sha256, dataset_name, vault_high_water) "
            "VALUES ('release', 'digest', 'dataset', 'initial'), ('wave-release', 'wave-digest', 'waves', 'initial')",
        )
        sql.execute("INSERT INTO exposure_tickets (ticket_id, release_id, study_id, tier, alpha_allocated, state, "
                    "manifest_digest) VALUES ('ticket', 'release', 'study', 'FINAL_LOCKBOX', 0.025, 'MINTED', 'design')")
    old = store.health().store_incarnation_id
    capture(store)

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

    recovered = restore(old)
    new = recovered.health().store_incarnation_id
    assert old != new and recovered.health().reconciliation_required
    for incarnation in (old, new):
        with pytest.raises(ProtocolError) as fenced:
            recovered.require_disclosure_incarnation(incarnation)
        assert fenced.value.code is E.EXECUTION_UNKNOWN
    assert not _pending(recovered)

    def read_vault(incarnation, release_ids):
        assert release_ids == ("release", "wave-release")
        spent = int(LockboxLedger(vault_path).ticket_state("ticket") is TicketState.PRE_READ_BURNED)
        with _raw(alpha_path) as ledger:
            waves = ledger.execute("SELECT COUNT(*) FROM waves WHERE release_id = 'wave-release'").fetchone()[0]
        return VaultReadback(incarnation, {
            "release": DisclosureWatermark(0, spent, "vault:lockbox"),
            "wave-release": DisclosureWatermark(waves, 0, "vault:waves"),
        }, "vault:ledger")

    def read_compute(incarnation, prior):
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

    prior = recovered.snapshot(QUERY, OWNER).cursor
    retry_plan = d.CommitPlan(_receipt("retry"), (_event("after-recovery"),), outbox=(_outbox("retry-effect"),))
    failures = inject_serialization_failure()
    observed_attempts = []

    def apply(view, _time):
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
    assert recovered.export_events_jsonl(incremental, after=prior, expected_incarnation=new) == 1
    assert incremental.read_bytes() == d.canonical_json(events[-1]) + b"\n"
    return (started, amended, blocked, unblocked, receipt, recovered.snapshot(QUERY, OWNER), recovered.health(),
            _pending(recovered), events, journal.read_bytes(), spend, ticket)


def test_complex_command_sequence_has_sqlite_postgres_parity(tmp_path, monkeypatch):
    monkeypatch.setattr(authority_migrations, "uuid4", lambda: UUID(int=1))
    monkeypatch.setattr(sqlite_store, "uuid4", lambda: UUID(int=2))
    local, cluster = tmp_path / "sqlite", tmp_path / "postgres"
    local.mkdir()
    cluster.mkdir()
    sqlite = SQLiteAuthorityStore(local / "authority.sqlite", volatile_demo=True, clock=lambda: TIME)
    backup = local / "backup.sqlite"

    def restore_sqlite(old):
        assert old == UUID(int=1).hex
        return SQLiteAuthorityStore.restore(backup, local / "restored.sqlite", volatile_demo=True, clock=lambda: TIME)

    expected = _authority_parity_sequence(sqlite, lambda s: s.backup(backup), restore_sqlite, lambda: 0, local)
    with _postgres_parity_stores(cluster) as (original, restored, capture):
        pg = PostgresAuthorityStore(original.connect, clock=lambda: TIME)

        def restore_postgres(old):
            store = PostgresAuthorityStore(restored.connect, retry_delay_s=0, clock=lambda: TIME)
            assert store.fence_restored_snapshot(old) == store.health()
            return store

        def inject():
            restored.fail_commits[:] = ["40001"]
            return 1

        assert _authority_parity_sequence(pg, capture, restore_postgres, inject, cluster) == expected
        assert restored.rollbacks == 1


def test_kernel_grant_and_observation_persist_allocator_custody(tmp_path):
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


def test_mount_probe_uses_most_specific_local_mount(tmp_path, monkeypatch):
    mount = tmp_path.resolve()
    monkeypatch.setattr(sqlite_store, "_mounts", lambda: iter([(Path("/"), "nfs"), (mount, "ext4")]))
    assert SQLiteAuthorityStore(mount / "authority.sqlite").health().healthy


def test_mount_probe_refuses_ambiguous_stacked_mounts(tmp_path, monkeypatch):
    mount = tmp_path.resolve()
    monkeypatch.setattr(sqlite_store, "_mounts", lambda: iter([(mount, "fuse.sshfs"), (mount, "apfs")]))
    with pytest.raises(ProtocolError, match="persistent local disk"):
        check_local_filesystem(mount / "authority.sqlite")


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
    assert not {item.kind for item in _pending(restored)} & {"launch_stage", "place_stage"}
