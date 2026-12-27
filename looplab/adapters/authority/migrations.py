"""Versioned authority schema and transactional migration phases."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import re
from typing import Any, Protocol
from uuid import uuid4

from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

__all__ = [
    "AUTHORITY_TABLES", "KIND_REGISTRIES", "POSTGRES_DDL", "SQLITE_DDL", "Migration", "Rows", "SQL",
    "get_meta", "migrations_for", "require_schema", "run_migrations", "set_meta",
]


class Rows(Protocol):
    def fetchone(self) -> tuple[Any, ...] | None: ...
    def fetchall(self) -> list[tuple[Any, ...]]: ...


class SQL(Protocol):
    def execute(self, statement: str, parameters: tuple[object, ...] = (), /) -> Rows: ...


_META_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""
_SCHEMA = """
CREATE TABLE namespaces (
    namespace_id        TEXT PRIMARY KEY,
    policy_ref          TEXT NOT NULL,
    problems_json       TEXT NOT NULL DEFAULT '{{}}',
    occurrences_json    TEXT NOT NULL DEFAULT '{{}}',
    created_at_utc      TEXT NOT NULL
);

CREATE TABLE campaigns (
    campaign_id         TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    name                TEXT NOT NULL,
    budget_root_id      TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL
);

CREATE TABLE studies (
    record_json         TEXT NOT NULL,
    study_id            TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    campaign_id         TEXT REFERENCES campaigns(campaign_id),
    domain_id           TEXT NOT NULL,
    task_key            TEXT NOT NULL,
    state               TEXT NOT NULL CHECK (state IN ({StudyState})),
    active_protocol_rev BIGINT NOT NULL DEFAULT 1,
    active_driver_term  BIGINT NOT NULL DEFAULT 0,
    preset_id           TEXT NOT NULL DEFAULT 'classic-ml-fast',
    guidance_dial       TEXT NOT NULL DEFAULT 'freehand' CHECK (guidance_dial IN ('freehand','advisory','strict')),
    created_at_utc      TEXT NOT NULL,
    updated_at_utc      TEXT NOT NULL
);

CREATE INDEX idx_studies_namespace ON studies(namespace_id, study_id);

CREATE TABLE protocol_revisions (
    record_json         TEXT NOT NULL,
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    protocol_rev        BIGINT NOT NULL,
    measurement_digest  TEXT NOT NULL,
    admission_digest    TEXT NOT NULL,
    manifest_blob_ref   TEXT,
    author_principal    TEXT NOT NULL,
    reason              TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL,
    PRIMARY KEY (study_id, protocol_rev)
);

CREATE TABLE driver_leases (
    record_json         TEXT NOT NULL,
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    driver_term         BIGINT NOT NULL,
    holder_principal    TEXT NOT NULL,
    holder_session_id   TEXT NOT NULL,
    acquired_at_utc     TEXT NOT NULL,
    expires_at_utc      TEXT NOT NULL,
    revoked_at_utc      TEXT,
    PRIMARY KEY (study_id, driver_term)
);


CREATE TABLE command_receipts (
    record_json         TEXT NOT NULL,
    principal_id        TEXT NOT NULL,
    scope_id            TEXT NOT NULL,
    command_id          TEXT NOT NULL,
    request_digest      TEXT NOT NULL,
    http_status         INTEGER NOT NULL,
    response_json       TEXT NOT NULL,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    committed_seq       BIGINT NOT NULL,
    created_at_utc      TEXT NOT NULL,
    PRIMARY KEY (principal_id, scope_id, command_id)
);


CREATE TABLE journal_events (
    record_json         TEXT NOT NULL,
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id            TEXT NOT NULL UNIQUE,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    study_id            TEXT REFERENCES studies(study_id),
    event_type          TEXT NOT NULL,
    schema_version      INTEGER NOT NULL,
    authority_class     TEXT NOT NULL CHECK (authority_class IN ('authority','extension')),
    actor_principal     TEXT NOT NULL,
    protocol_rev        BIGINT,
    payload_json        TEXT NOT NULL,
    fact_ref            TEXT,
    visibility_class    TEXT NOT NULL DEFAULT 'normal' CHECK (visibility_class IN ('normal','embargoed','restricted')),
    created_at_utc      TEXT NOT NULL
);
CREATE INDEX idx_journal_namespace_seq ON journal_events(namespace_id, seq);
CREATE INDEX idx_journal_facts ON journal_events(namespace_id, study_id, fact_ref) WHERE fact_ref IS NOT NULL;
CREATE INDEX idx_journal_facts_normal ON journal_events(namespace_id, study_id, fact_ref)
    WHERE fact_ref IS NOT NULL AND visibility_class = 'normal';
CREATE INDEX idx_journal_study_seq ON journal_events(study_id, seq);
CREATE INDEX idx_journal_type_seq  ON journal_events(event_type, seq);


CREATE TABLE blade_kinds (
    kind_id             TEXT PRIMARY KEY,
    schema_ref          TEXT NOT NULL,
    schema_version      INTEGER NOT NULL,
    authority_capable   INTEGER NOT NULL DEFAULT 0 CHECK (authority_capable IN (0, 1))
);

CREATE TABLE blade_revisions (
    blade_id            TEXT NOT NULL,
    version             TEXT NOT NULL,
    kind_id             TEXT NOT NULL REFERENCES blade_kinds(kind_id),
    manifest_digest     TEXT NOT NULL UNIQUE,
    code_digest         TEXT NOT NULL,
    manifest_json       TEXT NOT NULL,
    lifecycle           TEXT NOT NULL CHECK (lifecycle IN ('shadow','advisory','blocking','retired')),
    selftest_passed     INTEGER NOT NULL DEFAULT 0 CHECK (selftest_passed IN (0, 1)),
    installed_by        TEXT NOT NULL,
    installed_at_utc    TEXT NOT NULL,
    PRIMARY KEY (blade_id, version)
);

CREATE TABLE blade_activations (
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    blade_id            TEXT NOT NULL,
    version             TEXT NOT NULL,
    enforcement         TEXT NOT NULL,
    updated_protocol_rev INTEGER NOT NULL,
    updated_at_utc      TEXT NOT NULL,
    PRIMARY KEY (study_id, blade_id),
    FOREIGN KEY (blade_id, version) REFERENCES blade_revisions(blade_id, version)
);


CREATE TABLE cards (
    record_json         TEXT NOT NULL,
    card_id             TEXT PRIMARY KEY,
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    hypothesis_id       TEXT NOT NULL,
    card_rev            INTEGER NOT NULL DEFAULT 1,
    state               TEXT NOT NULL CHECK (state IN ({CardState})),
    depends_on_json     TEXT NOT NULL,
    workspace_ref       TEXT,
    payload_blob_ref    TEXT,
    created_at_utc      TEXT NOT NULL,
    updated_at_utc      TEXT NOT NULL
);

CREATE INDEX idx_cards_study ON cards(study_id, card_id);

CREATE TABLE experiments (
    record_json         TEXT NOT NULL,
    experiment_id       TEXT PRIMARY KEY,
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    card_id             TEXT REFERENCES cards(card_id),
    arm_name            TEXT NOT NULL,
    control_exp_id      TEXT REFERENCES experiments(experiment_id),
    eval_contract_id    TEXT NOT NULL,
    eval_closure_sha256 TEXT NOT NULL,
    protocol_rev        BIGINT NOT NULL,
    inferential_tier    TEXT NOT NULL CHECK (inferential_tier IN ('EXPLORATORY','CONFIRMATORY_WAVE','FINAL_LOCKBOX')),
    wave_id             TEXT,
    created_at_utc      TEXT NOT NULL
);

CREATE INDEX idx_experiments_study ON experiments(study_id, experiment_id);

CREATE TABLE attempts (
    record_json         TEXT NOT NULL,
    attempt_id              TEXT PRIMARY KEY,
    experiment_id           TEXT NOT NULL REFERENCES experiments(experiment_id),
    study_id                TEXT NOT NULL REFERENCES studies(study_id),
    attempt_no              INTEGER NOT NULL,
    attempt_kind            TEXT NOT NULL,
    parent_attempt_id       TEXT REFERENCES attempts(attempt_id),
    source_digest           TEXT NOT NULL,
    applied_config_digest   TEXT NOT NULL,
    provenance_level        TEXT NOT NULL CHECK (provenance_level IN (
        'UNMANAGED_ADOPTED','WRAPPED_OBSERVED','STAGED_VERIFIED','ISOLATED_ATTESTED'
    )),
    execution_outcome       TEXT NOT NULL CHECK (execution_outcome IN ({AttemptState})),
    measurement_validity    TEXT NOT NULL DEFAULT 'NOT_MEASURED' CHECK (measurement_validity IN (
        'NOT_MEASURED','UNVERIFIED_SELF_REPORTED','VALID_OBSERVED','VALID_PROTECTED','INVALIDATED'
    )),
    implementation_status   TEXT NOT NULL DEFAULT 'NOT_CHECKED' CHECK (implementation_status IN (
        'NOT_CHECKED','CLEAN','INERT_PATH','DEFECTIVE_IMPL','LEAKAGE_DETECTED'
    )),
    scientific_verdict      TEXT NOT NULL DEFAULT 'PENDING' CHECK (scientific_verdict IN (
        'PENDING','GO','KILL','INCONCLUSIVE','EXPLORATORY_ONLY','RETRACTED'
    )),
    isolation_attest_json   TEXT NOT NULL,
    metrics_json            TEXT,
    created_at_utc          TEXT NOT NULL,
    updated_at_utc          TEXT NOT NULL,
    UNIQUE (experiment_id, attempt_no)
);

CREATE INDEX idx_attempts_study ON attempts(study_id, attempt_id);

CREATE TABLE stage_runs (
    record_json         TEXT NOT NULL,
    attempt_id          TEXT NOT NULL REFERENCES attempts(attempt_id),
    stage_id            TEXT NOT NULL,
    run_no              INTEGER NOT NULL DEFAULT 1,
    role                TEXT NOT NULL,
    cache_key           TEXT,
    reused_from_attempt TEXT REFERENCES attempts(attempt_id),
    invocation_key      TEXT NOT NULL UNIQUE,
    execution_fence     BIGINT,
    state               TEXT NOT NULL CHECK (state IN ({StageState})),
    native_handle_json  TEXT,
    output_manifest_ref TEXT,
    checkpoint_ref      TEXT,
    started_at_utc      TEXT,
    finished_at_utc     TEXT,
    PRIMARY KEY (attempt_id, stage_id, run_no)
);


CREATE TABLE resource_reservations (
    reservation_id      TEXT PRIMARY KEY,
    reservation_ref     TEXT NOT NULL,
    pool_id             TEXT NOT NULL,
    resource_id         TEXT NOT NULL,
    invocation_key      TEXT NOT NULL REFERENCES stage_runs(invocation_key),
    execution_fence     BIGINT NOT NULL,
    state               TEXT NOT NULL CHECK (state IN ('RESERVED','ACTIVE','UNKNOWN_HELD','RELEASED')),
    granted_at_utc      TEXT NOT NULL,
    released_at_utc     TEXT,
    release_proof_json  TEXT
);
CREATE INDEX idx_reservation_ref ON resource_reservations(reservation_ref);
CREATE UNIQUE INDEX idx_res_active_exclusive ON resource_reservations(pool_id, resource_id)
    WHERE state IN ('RESERVED','ACTIVE','UNKNOWN_HELD');

CREATE TABLE budget_accounts (
    budget_root_id      TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    device_hours_cap    REAL,
    usd_cap             REAL,
    device_hours_spent  REAL NOT NULL DEFAULT 0.0,
    usd_spent           REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE budget_entries (
    entry_id            TEXT PRIMARY KEY,
    budget_root_id      TEXT NOT NULL REFERENCES budget_accounts(budget_root_id),
    subject_id          TEXT NOT NULL,
    kind                TEXT NOT NULL CHECK (kind IN ('RESERVE','SETTLE','RELEASE_UNUSED')),
    device_hours        REAL NOT NULL DEFAULT 0.0,
    usd                 REAL NOT NULL DEFAULT 0.0,
    created_at_utc      TEXT NOT NULL
);

CREATE TABLE exposure_releases (
    release_id          TEXT PRIMARY KEY,
    content_sha256      TEXT NOT NULL UNIQUE,
    dataset_name        TEXT NOT NULL,
    alpha_wave_budget   REAL NOT NULL DEFAULT 0.025,
    alpha_lockbox_budget REAL NOT NULL DEFAULT 0.025,
    waves_consumed      INTEGER NOT NULL DEFAULT 0,
    lockbox_consumed    INTEGER NOT NULL DEFAULT 0,
    vault_high_water    TEXT NOT NULL
);

CREATE TABLE exposure_tickets (
    ticket_id           TEXT PRIMARY KEY,
    release_id          TEXT NOT NULL REFERENCES exposure_releases(release_id),
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    tier                TEXT NOT NULL CHECK (tier IN ('CONFIRMATORY_WAVE','FINAL_LOCKBOX')),
    wave_slot           INTEGER,
    alpha_allocated     REAL NOT NULL,
    state               TEXT NOT NULL CHECK (state IN (
        'MINTED','PRE_READ_BURNED','SCORED','OUTCOME_UNKNOWN','EMBARGOED'
    )),
    manifest_digest     TEXT NOT NULL,
    burned_at_utc       TEXT,
    settled_at_utc      TEXT
);

CREATE TABLE authoritative_guards (
    record_json         TEXT NOT NULL,
    guard_id            TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    domain_id           TEXT NOT NULL,
    scope_key           TEXT NOT NULL,
    guard_kind          TEXT NOT NULL,
    fingerprint         TEXT NOT NULL,
    strikes             INTEGER NOT NULL DEFAULT 1,
    active              INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    evidence_refs_json  TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL
);
CREATE INDEX idx_guards_lookup ON authoritative_guards(namespace_id, domain_id, scope_key, active);

CREATE TABLE obligations (
    record_json         TEXT NOT NULL,
    obligation_id       TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    study_id            TEXT REFERENCES studies(study_id),
    kind                TEXT NOT NULL,
    priority_class      TEXT NOT NULL CHECK (priority_class IN ('must','should','info')),
    state               TEXT NOT NULL CHECK (state IN ({ObligationState})),
    claim_rev           BIGINT NOT NULL DEFAULT 0,
    holder_principal    TEXT,
    lease_expires_utc   TEXT,
    acceptance_mode     TEXT NOT NULL CHECK (acceptance_mode IN (
        'kernel_recompute','schema_readback','wave_manifest','human_approval','blade_receipt'
    )),
    blocks_transition   TEXT,
    input_digest        TEXT NOT NULL,
    context_json        TEXT NOT NULL,
    output_schema_ref   TEXT NOT NULL,
    receipt_json        TEXT,
    coalesce_key        TEXT,
    created_at_utc      TEXT NOT NULL,
    updated_at_utc      TEXT NOT NULL
);
CREATE INDEX idx_obligations_pending ON obligations(study_id, state, priority_class);

CREATE TABLE timer_occurrences (
    schedule_id         TEXT NOT NULL,
    scheduled_instant   TEXT NOT NULL,
    schedule_revision   INTEGER NOT NULL,
    obligation_id       TEXT REFERENCES obligations(obligation_id),
    fired_at_utc        TEXT NOT NULL,
    PRIMARY KEY (schedule_id, scheduled_instant, schedule_revision)
);

CREATE TABLE outbox (
    action_id           TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    study_id            TEXT REFERENCES studies(study_id),
    kind                TEXT NOT NULL,
    subject_id          TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    record_json         TEXT NOT NULL,
    committed_seq       BIGINT NOT NULL,
    store_incarnation_id TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL,
    delivered_at_utc    TEXT,
    quarantined_at_utc  TEXT
);
CREATE INDEX idx_outbox_pending ON outbox(namespace_id, committed_seq, action_id)
    WHERE delivered_at_utc IS NULL AND quarantined_at_utc IS NULL;
"""


def _states(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{state.value}'" for state in enum)


SQLITE_DDL = tuple(statement.strip() for statement in _SCHEMA.format(
    StudyState=_states(d.StudyState), CardState=_states(d.CardState),
    AttemptState=_states(d.AttemptState), StageState=_states(d.StageState),
    ObligationState=_states(d.ObligationState),
).split(";") if statement.strip())
POSTGRES_DDL = tuple(statement.replace(
    "INTEGER PRIMARY KEY AUTOINCREMENT", "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"
).replace(" REAL", " DOUBLE PRECISION") for statement in SQLITE_DDL)
_V1_TABLES = frozenset({"schema_meta"} | set(re.findall(r"CREATE TABLE (\w+)", _SCHEMA)))
KIND_REGISTRIES = {
    "attempts": ("attempt_kind", "attempt_kinds"),
    "stage_runs": ("role", "stage_roles"),
    "authoritative_guards": ("guard_kind", "guard_kinds"),
    "obligations": ("kind", "obligation_kinds"),
}
AUTHORITY_TABLES = _V1_TABLES | {registry for _, registry in KIND_REGISTRIES.values()}


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    expand: tuple[str, ...] = ()
    backfill: tuple[str, ...] = ()
    verify: tuple[str, ...] = ()
    switch: tuple[str, ...] = ()
    retire: tuple[str, ...] = ()


def migrations_for(dialect: str) -> tuple[Migration, ...]:
    ddl = {"sqlite": SQLITE_DDL, "postgres": POSTGRES_DDL}[dialect]
    # The catalog probes also force every referenced table to resolve.
    verify = tuple(f"SELECT COUNT(*) = 0 FROM {table}" for table in sorted(_V1_TABLES - {"schema_meta"}))
    if dialect == "sqlite":
        verify += ("SELECT NOT EXISTS (SELECT 1 FROM pragma_foreign_key_check)",)
    registries = tuple(KIND_REGISTRIES.items())
    kind_constraints = tuple(
        # A virtual FK keeps SQLite's existing tables and their dependent
        # workloads intact. PostgreSQL can constrain the original column.
        f"ALTER TABLE {table} ADD COLUMN registered_kind TEXT GENERATED ALWAYS AS ({column}) "
        f"VIRTUAL REFERENCES {registry}(kind_id)" if dialect == "sqlite" else
        f"ALTER TABLE {table} ADD FOREIGN KEY ({column}) REFERENCES {registry}(kind_id)"
        for table, (column, registry) in registries
    )
    return (
        Migration(1, expand=ddl, verify=verify),
        Migration(
            2,
            expand=tuple(f"CREATE TABLE {registry} (kind_id TEXT PRIMARY KEY NOT NULL)"
                         for _, (_, registry) in registries),
            backfill=tuple(f"INSERT INTO {registry} (kind_id) SELECT DISTINCT {column} FROM {table}"
                           for table, (column, registry) in registries),
            switch=kind_constraints,
            retire=("ALTER TABLE journal_events ALTER COLUMN seq DROP IDENTITY",) if dialect == "postgres" else (),
        ),
        Migration(
            3,
            expand=("ALTER TABLE journal_events ADD COLUMN public_seq BIGINT",),
            backfill=("""
                WITH visible AS (
                    SELECT seq, ROW_NUMBER() OVER (PARTITION BY namespace_id ORDER BY seq) AS position
                    FROM journal_events WHERE visibility_class = 'normal'
                )
                UPDATE journal_events SET public_seq = (
                    SELECT position FROM visible WHERE visible.seq = journal_events.seq
                ) WHERE visibility_class = 'normal'
            """,),
            verify=("SELECT COUNT(*) = 0 FROM journal_events "
                    "WHERE (public_seq IS NULL) = (visibility_class = 'normal')",),
            switch=("CREATE UNIQUE INDEX journal_public_feed ON journal_events (namespace_id, public_seq)",),
        ),
    )


def get_meta(sql: SQL, key: str) -> str | None:
    row = sql.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row is not None else None


def set_meta(sql: SQL, key: str, value: str) -> None:
    sql.execute(
        "INSERT INTO schema_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value),
    )


def require_schema(sql: SQL, expected: int) -> None:
    if get_meta(sql, "schema_version") != str(expected):
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The authority schema version is incompatible")


def run_migrations(sql: SQL, migrations: tuple[Migration, ...], now: datetime) -> tuple[int, ...]:
    """Run inside the caller's exclusive migration transaction.

    The caller rolls back the transaction for a dry run, including schema changes.
    Verification queries must return exactly one truthy scalar.
    """
    versions = tuple(migration.version for migration in migrations)
    if not versions or any(
        type(version) is not int or version != index for index, version in enumerate(versions, 1)
    ):
        raise ValueError("Migrations must be contiguous and start at version 1")
    sql.execute(_META_DDL)
    raw_version = get_meta(sql, "schema_version")
    if raw_version is not None and raw_version not in {str(version) for version in versions}:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The authority schema version is incompatible")
    current = 0 if raw_version is None else int(raw_version)
    if get_meta(sql, "backup_only") == "1":
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Open an authority backup through restore")
    if 0 < current < len(migrations):
        # The same row serializes regular writers and the schema switch.
        sql.execute("UPDATE schema_meta SET value = value WHERE key = ?", ("store_incarnation_id",))
    for migration in migrations[current:]:
        for phase in (migration.expand, migration.backfill):
            for statement in phase:
                sql.execute(statement)
        for statement in migration.verify:
            rows = sql.execute(statement).fetchall()
            if len(rows) != 1 or len(rows[0]) != 1 or not rows[0][0]:
                raise ProtocolError(
                    ErrorCode.EXECUTION_UNKNOWN, f"Authority migration {migration.version} failed verification",
                )
        for statement in migration.switch:
            sql.execute(statement)
        set_meta(sql, "schema_version", str(migration.version))
        for statement in migration.retire:
            sql.execute(statement)
    if current == 0:
        set_meta(sql, "store_incarnation_id", uuid4().hex)
        set_meta(sql, "created_at_utc", now.isoformat())
        set_meta(sql, "reconciliation_required", "0")
    return versions[current:]
