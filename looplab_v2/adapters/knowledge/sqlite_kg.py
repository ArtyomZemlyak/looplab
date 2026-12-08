"""SQLite knowledge projection with namespace-wide identity and ACL-scoped retrieval.

An authority event can carry an entity envelope under `entity`. Its fields are
`entity_id`, `type_id`, `canonical_title`, `summary_text`, `acl_policy_id`, `payload`,
`domain_ids`, `study_ids`, `validity` and `memora_cues`. The ID and type are required.
Named study, problem, question and lesson events accept their fields directly
or a serialized fact under the corresponding subject key. Projection events
can also carry `domain`, `alias`, `edge`, `acl_grant`, `acl_revoke` or
`problem_occurrence`.
Problem transitions take `evidence_ref` and `criteria_met` from the event or entity
payload. `concept_ids` attach observations to global concepts. Process an ordered
namespace stream, including events that have no knowledge projection.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from looplab_v2.core.state_machine import transition_problem
from looplab_v2.protocol import dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError

_SCHEMA = """
-- ============================================================================
-- LOOPLAB 2.0 CROSS-DOMAIN KNOWLEDGE STORE DDL (SQLite + FTS5 + Memora)
-- ============================================================================

CREATE TABLE IF NOT EXISTS projection_watermarks (
    namespace_id        TEXT PRIMARY KEY,
    last_authority_seq  INTEGER NOT NULL,
    updated_at_utc      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS domains (
    domain_id           TEXT NOT NULL,
    namespace_id        TEXT NOT NULL,
    name                TEXT NOT NULL,
    description         TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (namespace_id, domain_id),
    UNIQUE (namespace_id, name)
);

CREATE TABLE IF NOT EXISTS entity_types (
    type_id             TEXT PRIMARY KEY, -- Concept, Problem, Question, Hypothesis, Experiment, Evidence, Lesson, Skill, ...
    schema_ref          TEXT NOT NULL,
    schema_version      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS entities (
    namespace_id        TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    type_id             TEXT NOT NULL REFERENCES entity_types(type_id),
    current_rev         INTEGER NOT NULL DEFAULT 1,
    acl_policy_id       TEXT NOT NULL,
    canonical_title     TEXT NOT NULL,
    summary_text        TEXT NOT NULL DEFAULT '',
    created_event_seq   INTEGER NOT NULL,
    updated_event_seq   INTEGER NOT NULL,
    PRIMARY KEY (namespace_id, entity_id)
);

CREATE TABLE IF NOT EXISTS entity_revisions (
    namespace_id        TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    rev                 INTEGER NOT NULL,
    payload_json        TEXT NOT NULL,
    source_event_seq    INTEGER NOT NULL,
    validity            TEXT NOT NULL,
    PRIMARY KEY (namespace_id, entity_id, rev),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE TABLE IF NOT EXISTS study_memberships (
    namespace_id        TEXT NOT NULL,
    study_id            TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    role                TEXT NOT NULL,
    PRIMARY KEY (namespace_id, study_id, entity_id, role),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_study_entity ON study_memberships(namespace_id, entity_id, study_id, role);

CREATE TABLE IF NOT EXISTS domain_memberships (
    namespace_id        TEXT NOT NULL,
    domain_id           TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    role                TEXT NOT NULL DEFAULT 'primary',
    PRIMARY KEY (namespace_id, domain_id, entity_id),
    FOREIGN KEY (namespace_id, domain_id) REFERENCES domains(namespace_id, domain_id),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_domain_entity ON domain_memberships(namespace_id, entity_id, domain_id);

-- First-Class Global Concepts & Multilingual Aliases
CREATE TABLE IF NOT EXISTS concept_aliases (
    namespace_id        TEXT NOT NULL,
    concept_id          TEXT NOT NULL,
    alias_text          TEXT NOT NULL,
    language            TEXT NOT NULL DEFAULT 'en',
    scope_ref           TEXT NOT NULL DEFAULT '*',
    validity            TEXT NOT NULL DEFAULT 'ACTIVE',
    PRIMARY KEY (namespace_id, concept_id, alias_text, language),
    FOREIGN KEY (namespace_id, concept_id) REFERENCES entities(namespace_id, entity_id)
);

-- First-Class Problem Pattern + Scoped Problem Occurrences
CREATE TABLE IF NOT EXISTS problems (
    namespace_id        TEXT NOT NULL,
    problem_id          TEXT NOT NULL,
    severity            TEXT NOT NULL,
    state               TEXT NOT NULL,
    resolution_criteria TEXT NOT NULL,
    PRIMARY KEY (namespace_id, problem_id),
    FOREIGN KEY (namespace_id, problem_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE TABLE IF NOT EXISTS problem_occurrences (
    occurrence_id       TEXT NOT NULL,
    namespace_id        TEXT NOT NULL,
    problem_id          TEXT NOT NULL,
    study_id            TEXT NOT NULL,
    domain_id           TEXT NOT NULL,
    attempt_id          TEXT,
    experiment_id       TEXT,
    dataset_release     TEXT,
    evidence_ref        TEXT,
    state               TEXT NOT NULL,
    PRIMARY KEY (namespace_id, occurrence_id),
    FOREIGN KEY (namespace_id, domain_id) REFERENCES domains(namespace_id, domain_id),
    FOREIGN KEY (namespace_id, problem_id) REFERENCES problems(namespace_id, problem_id)
);

CREATE INDEX IF NOT EXISTS idx_problem_occurrence ON problem_occurrences(namespace_id, problem_id, domain_id);
CREATE INDEX IF NOT EXISTS idx_occurrence_experiment ON problem_occurrences(namespace_id, experiment_id);

-- 2-Axis Lessons (direction vs implementation — REFUTED_DESIGN_INSTANCE never poisons good directions!)
CREATE TABLE IF NOT EXISTS lessons (
    namespace_id            TEXT NOT NULL,
    lesson_id               TEXT NOT NULL,
    direction_assessment    TEXT NOT NULL,
    implementation_status   TEXT NOT NULL,
    applicability_scope     TEXT NOT NULL, -- JSON: domain, data_regime, scale
    evidence_refs_json      TEXT NOT NULL,
    PRIMARY KEY (namespace_id, lesson_id),
    FOREIGN KEY (namespace_id, lesson_id) REFERENCES entities(namespace_id, entity_id)
);

-- Dynamic Edge Registry + Typed Edges + Evidence Binding
CREATE TABLE IF NOT EXISTS edge_types (
    edge_type_id        TEXT PRIMARY KEY, -- raises, investigates, establishes, tests_mitigation_for, supports_resolution_of, instantiates_concept, ...
    schema_ref          TEXT NOT NULL,
    symmetry            TEXT NOT NULL,
    cycle_policy        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS edge_type_pairs (
    edge_type_id        TEXT NOT NULL REFERENCES edge_types(edge_type_id),
    source_type         TEXT NOT NULL REFERENCES entity_types(type_id),
    target_type         TEXT NOT NULL REFERENCES entity_types(type_id),
    PRIMARY KEY (edge_type_id, source_type, target_type)
);

CREATE TABLE IF NOT EXISTS edges (
    namespace_id        TEXT NOT NULL,
    edge_id             TEXT NOT NULL,
    edge_type_id        TEXT NOT NULL REFERENCES edge_types(edge_type_id),
    source_id           TEXT NOT NULL,
    source_rev          INTEGER NOT NULL,
    target_id           TEXT NOT NULL,
    target_rev          INTEGER NOT NULL,
    assertion_json      TEXT NOT NULL,
    validity            TEXT NOT NULL DEFAULT 'ACTIVE',
    PRIMARY KEY (namespace_id, edge_id),
    FOREIGN KEY (namespace_id, source_id, source_rev)
        REFERENCES entity_revisions(namespace_id, entity_id, rev),
    FOREIGN KEY (namespace_id, target_id, target_rev)
        REFERENCES entity_revisions(namespace_id, entity_id, rev)
);
CREATE INDEX IF NOT EXISTS idx_edges_fwd ON edges(namespace_id, source_id, edge_type_id, validity);
CREATE INDEX IF NOT EXISTS idx_edges_rev ON edges(namespace_id, target_id, edge_type_id, validity);

CREATE TABLE IF NOT EXISTS edge_evidence (
    namespace_id        TEXT NOT NULL,
    edge_id             TEXT NOT NULL,
    evidence_entity_id  TEXT NOT NULL,
    evidence_rev        INTEGER NOT NULL,
    PRIMARY KEY (namespace_id, edge_id, evidence_entity_id, evidence_rev),
    FOREIGN KEY (namespace_id, edge_id) REFERENCES edges(namespace_id, edge_id),
    FOREIGN KEY (namespace_id, evidence_entity_id, evidence_rev)
        REFERENCES entity_revisions(namespace_id, entity_id, rev)
);

-- Pre-retrieval ACLs + Unicode FTS5 + Memora Derived Abstractions + External KB Sync
CREATE TABLE IF NOT EXISTS acl_grants (
    acl_policy_id       TEXT NOT NULL,
    namespace_id        TEXT NOT NULL,
    principal_pattern   TEXT NOT NULL,
    permission          TEXT NOT NULL,
    PRIMARY KEY (namespace_id, acl_policy_id, permission, principal_pattern)
);

CREATE VIRTUAL TABLE IF NOT EXISTS entities_fts USING fts5(
    namespace_id UNINDEXED,
    entity_id UNINDEXED,
    acl_policy_id UNINDEXED,
    title,
    body,
    memora_cues,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS external_sync_links (
    connector_id        TEXT NOT NULL, -- obsidian, confluence_kb, wiki_git, neo4j
    connector_scope     TEXT NOT NULL,
    remote_id           TEXT NOT NULL,
    namespace_id        TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    remote_version      TEXT NOT NULL,
    base_digest         TEXT NOT NULL,
    local_digest        TEXT NOT NULL,
    sync_state          TEXT NOT NULL,
    updated_at_utc      TEXT NOT NULL,
    PRIMARY KEY (connector_scope, namespace_id, remote_id),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);
"""

_ENTITY_TYPES = (
    "Concept", "Problem", "Question", "Hypothesis", "Study", "Card", "Experiment",
    "Attempt", "Evidence", "Lesson", "Skill", "Artifact",
)
_EDGE_TYPES = {
    "raises": ("Problem", "Question"),
    "investigates": ("Question", "Problem"),
    "establishes": ("Evidence", "Problem"),
    "tests_mitigation_for": ("Experiment", "Problem"),
    "supports_resolution_of": ("Evidence", "Problem"),
    "instantiates_concept": ("Experiment", "Concept"),
    "depends_on_evidence": ("Evidence", "Evidence"),
    "depends_on_execution": ("Attempt", "Attempt"),
    "wikilink": ("Concept", "Concept"),
}
_NAMED_FACTS = {
    "study.started": "study",
    "problem.recorded": "problem",
    "problem.transitioned": "problem",
    "question.recorded": "question",
    "lesson.recorded": "lesson",
}
_PROJECTION_FIELDS = (
    "canonical_title", "summary_text", "acl_policy_id", "domain_ids",
    "study_ids", "validity", "memora_cues", "concept_ids",
)
_VALIDITY = {"ACTIVE", "SUPERSEDED", "RETRACTED", "INVALIDATED"}
_IMPLEMENTATIONS = {"VALID_IMPL", "REFUTED_DESIGN_INSTANCE", "INERT_PATH", "LEAKY_IMPL"}
_DIRECTIONS = {"SUPPORTED", "REFUTED", "INCONCLUSIVE", "UNTESTED_DUE_TO_IMPL"}
_PERMISSIONS = {"read", "write", "sync"}
_KB_TYPES = {"Concept", "Lesson", "Problem"}
_TOKENIZER = "unicode61 remove_diacritics 2"
_MATCH_TERMS = re.compile(r"[^\W_]+", re.UNICODE)
_VISIBLE = """
    SELECT e.rowid AS rowid, e.*, r.payload_json, r.validity
    FROM entities AS e
    JOIN entity_revisions AS r
      ON (r.namespace_id, r.entity_id, r.rev) = (e.namespace_id, e.entity_id, e.current_rev)
    WHERE e.namespace_id = :namespace AND r.validity = 'ACTIVE'
      AND EXISTS (
          SELECT 1 FROM acl_grants AS a
          WHERE a.namespace_id = e.namespace_id AND a.acl_policy_id = e.acl_policy_id
            AND a.permission = 'read' AND :principal GLOB a.principal_pattern
      )
"""
_GROUP_AXES = (
    "task_family", "data_regime", "implementation", "fidelity", "endpoint", "control",
    "inferential_tier", "evidence_validity",
)


def _invalid(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.INVALID_REQUEST, message)


def _conflict(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, message)


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise _invalid(f"{field} must be a nonempty string")
    return value


def _strings(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)):
        raise _invalid(f"{field} must be a list of strings")
    return tuple(dict.fromkeys(_text(item, field) for item in value))


def _mapping(value: object, field: str) -> dict[str, Any]:
    value = d.to_wire(value)
    if not isinstance(value, dict) or any(type(key) is not str for key in value):
        raise _invalid(f"{field} must be an object")
    return value


def _json(value: object) -> str:
    return d.canonical_json(value).decode()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _access(namespace: str, access: d.AccessContext) -> None:
    if not access.principal_id or not access.namespace_id:
        raise ProtocolError(ErrorCode.UNAUTHENTICATED, "An authenticated principal is required")
    if namespace != access.namespace_id:
        raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Knowledge namespace is unavailable")


def _page(limit: int, cursor: d.Cursor | None) -> tuple[int, int]:
    offset = 0 if cursor is None else cursor.seq
    if type(limit) is not int or not 1 <= limit <= 1000 or type(offset) is not int or offset < 0:
        raise _invalid("Knowledge pagination requires a positive limit and a nonnegative cursor")
    return limit + 1, offset


class SQLiteKnowledgeStore:
    """A trusted projection writer and an ACL-checked graph/search reader.

    New entities use the namespace's `default` policy unless the event specifies
    a policy. Every policy starts closed. An ACL grant takes `acl_policy_id`,
    `principal_pattern` (SQLite GLOB syntax), and `permission` in its event payload.
    """

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self._lock = RLock()
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA temp_store = MEMORY")
        self._db.executescript(_SCHEMA)
        with self._transaction(write=True) as db:
            db.executemany("INSERT OR IGNORE INTO entity_types VALUES (?, ?, 1)",
                           ((kind, f"looplab.knowledge/{kind}") for kind in _ENTITY_TYPES))
            for kind, pair in _EDGE_TYPES.items():
                policy = "dag_strict" if kind.startswith("depends_on_") else "semantic_allowed"
                db.execute("INSERT OR IGNORE INTO edge_types VALUES (?, ?, 'directed', ?)",
                           (kind, f"looplab.knowledge/{kind}", policy))
                pairs = [pair]
                if kind == "instantiates_concept":
                    pairs = [(source, "Concept") for source in ("Experiment", "Lesson", "Evidence", "Attempt", "Problem")]
                if kind == "wikilink":
                    pairs = [(source, target) for source in sorted(_KB_TYPES) for target in sorted(_KB_TYPES)]
                db.executemany("INSERT OR IGNORE INTO edge_type_pairs VALUES (?, ?, ?)",
                               ((kind, source, target) for source, target in pairs))
        self._db.execute(
            "CREATE VIRTUAL TABLE temp.authorized_fts USING fts5(title, body, cues, "
            f"tokenize='{_TOKENIZER}')"
        )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> SQLiteKnowledgeStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield self._db
                self._db.commit()
            finally:
                if self._db.in_transaction:
                    self._db.rollback()

    def capabilities(self) -> dict[str, bool]:
        return dict.fromkeys(("projection", "graph", "fts5", "pre_retrieval_acl", "cross_domain", "proven_problems"), True)

    def grant_access(
        self, namespace_id: str, principal_pattern: str,
        permissions: Iterable[str] = ("read", "write", "sync"), *, acl_policy_id: str = "default",
    ) -> None:
        """Provision local ACL grants idempotently without advancing projection watermarks."""
        namespace = _text(namespace_id, "namespace_id")
        principal = _text(principal_pattern, "principal_pattern")
        policy = _text(acl_policy_id, "acl_policy_id")
        perms = tuple(permissions)
        if not perms or any(perm not in _PERMISSIONS for perm in perms):
            raise _invalid("ACL permission must be read, write, or sync")
        with self._transaction(write=True) as db:
            db.executemany(
                "INSERT OR IGNORE INTO acl_grants VALUES (?, ?, ?, ?)",
                ((policy, namespace, principal, perm) for perm in perms),
            )

    def register_entity_type(self, type_id: str, schema_ref: str, schema_version: int = 1) -> None:
        _text(type_id, "type_id")
        _text(schema_ref, "schema_ref")
        if type(schema_version) is not int or schema_version < 1:
            raise _invalid("schema_version must be a positive integer")
        with self._transaction(write=True) as db:
            row = db.execute("SELECT * FROM entity_types WHERE type_id = ?", (type_id,)).fetchone()
            if row is not None and (row["schema_ref"] != schema_ref or row["schema_version"] > schema_version):
                raise _conflict("Entity type registration conflicts with its existing schema")
            db.execute("""
                INSERT INTO entity_types VALUES (?, ?, ?) ON CONFLICT(type_id)
                DO UPDATE SET schema_version = excluded.schema_version
            """, (type_id, schema_ref, schema_version))

    def register_edge_type(
        self, edge_type_id: str, schema_ref: str, pairs: tuple[tuple[str, str], ...], *,
        symmetry: str = "directed", cycle_policy: str = "semantic_allowed",
    ) -> None:
        _text(edge_type_id, "edge_type_id")
        _text(schema_ref, "schema_ref")
        if not pairs or symmetry not in {"directed", "symmetric"} or cycle_policy not in {
            "semantic_allowed", "dag_strict",
        } or (symmetry == "symmetric" and cycle_policy == "dag_strict"):
            raise _invalid("Invalid edge registration")
        with self._transaction(write=True) as db:
            existing = db.execute("SELECT * FROM edge_types WHERE edge_type_id = ?", (edge_type_id,)).fetchone()
            if existing is not None and tuple(existing)[1:] != (schema_ref, symmetry, cycle_policy):
                raise _conflict("Edge type registration conflicts with its existing schema")
            db.execute("INSERT OR IGNORE INTO edge_types VALUES (?, ?, ?, ?)",
                       (edge_type_id, schema_ref, symmetry, cycle_policy))
            try:
                db.executemany("INSERT OR IGNORE INTO edge_type_pairs VALUES (?, ?, ?)",
                               ((edge_type_id, source, target) for source, target in pairs))
            except sqlite3.IntegrityError:
                raise _invalid("An edge pair references an unregistered entity type") from None

    @staticmethod
    def _watermark(db: sqlite3.Connection, namespace: str) -> d.ProjectionWatermark:
        row = db.execute("SELECT last_authority_seq FROM projection_watermarks WHERE namespace_id = ?",
                         (namespace,)).fetchone()
        return d.ProjectionWatermark(namespace, row[0] if row else 0)

    def watermark(self, namespace_id: str) -> d.ProjectionWatermark:
        with self._transaction() as db:
            return self._watermark(db, namespace_id)

    def apply(self, batch: d.ProjectionBatch, expected: d.ProjectionWatermark) -> d.ProjectionReceipt:
        namespace = _text(batch.namespace_id, "namespace_id")
        current_seq, target_seq = expected.last_authority_seq, batch.watermark.last_authority_seq
        if expected.namespace_id != namespace or batch.watermark.namespace_id != namespace:
            raise _invalid("Projection batch and watermarks must refer to the same namespace")
        if any(type(seq) is not int or not 0 <= seq < 2**63 for seq in (current_seq, target_seq)):
            raise _invalid("Projection watermarks must be nonnegative SQLite integers")
        with self._transaction(write=True) as db:
            actual = self._watermark(db, namespace)
            if target_seq < actual.last_authority_seq:
                raise _conflict("Projection watermark cannot move backwards")
            if actual != expected:
                raise _conflict("Projection watermark is stale")
            previous = current_seq
            try:
                for event in batch.events:
                    if event.namespace_id != namespace or type(event.seq) is not int or not previous < event.seq <= target_seq:
                        raise _invalid("Projection events must be ordered within the batch watermark and namespace")
                    previous = event.seq
                    if event.visibility_class == "normal":
                        self._project(db, event)
            except sqlite3.IntegrityError:
                raise _invalid("Projection references an unknown or incompatible graph identity") from None
            except (TypeError, ValueError, RecursionError, OverflowError):
                raise _invalid("Projection contains invalid knowledge data") from None
            if target_seq > current_seq:
                db.execute("""
                    INSERT INTO projection_watermarks VALUES (?, ?, ?)
                    ON CONFLICT(namespace_id) DO UPDATE SET
                        last_authority_seq = excluded.last_authority_seq, updated_at_utc = excluded.updated_at_utc
                """, (namespace, target_seq, _now()))
        return d.ProjectionReceipt(batch.watermark, len(batch.events))

    @staticmethod
    def _domain(db: sqlite3.Connection, namespace: str, domain: Mapping[str, Any]) -> None:
        domain_id = _text(domain.get("domain_id"), "domain_id")
        db.execute("""
            INSERT INTO domains (namespace_id, domain_id, name, description) VALUES (?, ?, ?, ?)
            ON CONFLICT(namespace_id, domain_id) DO UPDATE SET
                name = excluded.name, description = excluded.description
        """, (namespace, domain_id, _text(domain.get("name", domain_id), "domain name"), domain.get("description", "")))

    @staticmethod
    def _policy_grant(db: sqlite3.Connection, namespace: str, row: Mapping[str, Any], *, revoke: bool) -> None:
        policy = _text(row.get("acl_policy_id"), "acl_policy_id")
        principal = _text(row.get("principal_pattern"), "principal_pattern")
        permission = row.get("permission")
        if permission not in _PERMISSIONS:
            raise _invalid("Unknown knowledge permission")
        if revoke:
            db.execute("""
                DELETE FROM acl_grants
                WHERE namespace_id = ? AND acl_policy_id = ? AND principal_pattern = ? AND permission = ?
            """, (namespace, policy, principal, permission))
        else:
            db.execute("""
                INSERT OR IGNORE INTO acl_grants (namespace_id, acl_policy_id, principal_pattern, permission)
                VALUES (?, ?, ?, ?)
            """, (namespace, policy, principal, permission))

    @staticmethod
    def _entity(db: sqlite3.Connection, namespace: str, entity_id: str) -> sqlite3.Row | None:
        return db.execute("""
            SELECT e.rowid AS rowid, e.*, r.payload_json, r.validity FROM entities AS e JOIN entity_revisions AS r
                ON (r.namespace_id, r.entity_id, r.rev) = (e.namespace_id, e.entity_id, e.current_rev)
            WHERE e.namespace_id = ? AND e.entity_id = ?
        """, (namespace, entity_id)).fetchone()

    def _project(self, db: sqlite3.Connection, event: d.AuthorityEvent) -> None:
        values = event.payload
        namespace = event.namespace_id
        for action in ("acl_grant", "acl_revoke"):
            if action in values:
                self._policy_grant(db, namespace, _mapping(values[action], action), revoke=action == "acl_revoke")
        domain = values.get("domain")
        if domain is not None and not (event.event_type == "study.started" and isinstance(domain, str)):
            self._domain(db, namespace, _mapping(domain, "domain"))

        entity = _mapping(values["entity"], "entity") if "entity" in values else None
        if entity is None:
            named = _NAMED_FACTS.get(event.event_type)
            for field in ("study", "problem", "question", "experiment", "attempt", "card", "lesson", "concept"):
                record = d.to_wire(values.get(field))
                if not isinstance(record, dict):
                    if field != named:
                        continue
                    record = {key: value for key, value in values.items() if key not in {
                        field, "domain", "problem_occurrence", "alias", "edge", "acl_grant", "acl_revoke",
                        *_PROJECTION_FIELDS,
                    }}
                self._project_entity(db, event, self._fact_entity(event, field, record))
        else:
            self._project_entity(db, event, entity)

        if "problem_occurrence" in values:
            occurrence = _mapping(values["problem_occurrence"], "problem_occurrence")
            if "criteria_met" in values:
                occurrence["criteria_met"] = values["criteria_met"]
            self._occurrence(db, namespace, occurrence)
        if "alias" in values:
            self._alias(db, namespace, _mapping(values["alias"], "alias"))
        if "edge" in values:
            self._edge(db, namespace, _mapping(values["edge"], "edge"))

    @staticmethod
    def _fact_entity(event: d.AuthorityEvent, field: str, record: dict[str, Any]) -> dict[str, Any]:
        if field == "study" and event.event_type == "study.started":
            if event.study_id is not None:
                record.setdefault("study_id", event.study_id)
            if event.protocol_rev is not None:
                record.setdefault("protocol_rev", event.protocol_rev)
            domain = event.payload.get("domain")
            domain_id = event.payload.get("domain_id", domain.get("domain_id") if isinstance(domain, Mapping) else domain)
            if domain_id is not None:
                record.setdefault("domain_id", domain_id)
        entity_id = record.get(f"{field}_id", record.get("entity_id"))
        routing = {key: record[key] for key in _PROJECTION_FIELDS if key in record}
        routing.update({key: event.payload[key] for key in _PROJECTION_FIELDS if key in event.payload})
        if "title" in record or "arm_name" in record:
            routing.setdefault("canonical_title", record.get("title", record.get("arm_name")))
        return dict(entity_id=entity_id, type_id=field.title(), payload=record, **routing)

    def _project_entity(self, db: sqlite3.Connection, event: d.AuthorityEvent, data: dict[str, Any]) -> None:
        namespace = event.namespace_id
        payload = _mapping(data.get("payload", {}), "payload")
        if payload.get("namespace_id", namespace) != namespace:
            raise _invalid("Projection entity belongs to a different namespace")
        entity_id = _text(data.get("entity_id"), "entity_id")
        kind = _text(data.get("type_id"), "type_id")
        if kind == "Problem":
            payload = self._problem(db, namespace, entity_id, payload, event)
        if kind == "Lesson":
            payload = self._lesson_payload(db, namespace, entity_id, payload)
        self._write_entity(db, namespace, event.seq, data, payload)

        if kind == "Problem":
            db.execute("""
                INSERT INTO problems VALUES (?, ?, ?, ?, ?) ON CONFLICT(namespace_id, problem_id)
                DO UPDATE SET severity = excluded.severity, state = excluded.state
            """, (namespace, entity_id, payload["severity"], payload["state"], payload["resolution_criteria"]))
            self._question_links(db, namespace, entity_id, payload["question_ids"], from_problem=True)
        if kind == "Question":
            self._question_links(db, namespace, entity_id, _strings(payload.get("problem_ids", ()), "problem_ids"),
                                 from_problem=False)
        if kind == "Lesson":
            self._lesson(db, namespace, entity_id, payload)
        for concept in _strings(data.get("concept_ids", payload.get("concept_ids", ())), "concept_ids"):
            self._link(db, namespace, entity_id, concept, "instantiates_concept")

        study_fallback = (event.study_id,) if event.study_id else ()
        if isinstance(payload.get("study_id"), str):
            study_fallback = (payload["study_id"],)
        studies = _strings(data.get("study_ids", study_fallback), "study_ids")
        for study in studies:
            db.execute("INSERT OR IGNORE INTO study_memberships VALUES (?, ?, ?, 'member')",
                       (namespace, study, entity_id))
        domains = data.get("domain_ids", payload.get("domain_ids", ()))
        if not domains and "domain_id" in payload:
            domains = (payload["domain_id"],)
        scope = payload.get("applicability_scope", {})
        if not domains and kind == "Lesson" and isinstance(scope, Mapping):
            if (domain := scope.get("domain_id", scope.get("domain"))) is not None:
                domains = (domain,)
        if not domains and kind in {"Card", "Experiment", "Attempt", "Lesson"} and studies and not (
            "domain_ids" in data or "domain_ids" in payload
        ):
            domains = tuple(row[0] for row in db.execute("""
                SELECT DISTINCT m.domain_id FROM domain_memberships AS m
                JOIN entities AS study ON (study.namespace_id, study.entity_id) = (m.namespace_id, m.entity_id)
                JOIN entities AS child ON (child.namespace_id, child.entity_id) = (m.namespace_id, ?)
                WHERE m.namespace_id = ? AND study.type_id = 'Study'
                  AND study.acl_policy_id = child.acl_policy_id AND m.entity_id IN (SELECT value FROM json_each(?))
                ORDER BY m.domain_id
            """, (entity_id, namespace, _json(studies))))
        if "domain_ids" in data or "domain_ids" in payload:
            db.execute("DELETE FROM domain_memberships WHERE namespace_id = ? AND entity_id = ?",
                       (namespace, entity_id))
        for domain in _strings(domains, "domain_ids"):
            db.execute("INSERT OR IGNORE INTO domains (namespace_id, domain_id, name) VALUES (?, ?, ?)",
                       (namespace, domain, domain))
            db.execute("INSERT OR IGNORE INTO domain_memberships VALUES (?, ?, ?, 'primary')",
                       (namespace, domain, entity_id))

    def _write_entity(
        self, db: sqlite3.Connection, namespace: str, seq: int, data: Mapping[str, Any], payload: Mapping[str, Any],
    ) -> None:
        entity_id, kind = data["entity_id"], data["type_id"]
        old = self._entity(db, namespace, entity_id)
        if old is not None and old["type_id"] != kind:
            raise _conflict("An entity cannot change its registered type")
        rev = 1 if old is None else old["current_rev"] + 1
        title = _text(data.get("canonical_title", old["canonical_title"] if old else entity_id), "canonical_title")
        body = data.get("summary_text", old["summary_text"] if old else "")
        if not isinstance(body, str):
            raise _invalid("summary_text must be a string")
        policy = _text(data.get("acl_policy_id", old["acl_policy_id"] if old else "default"), "acl_policy_id")
        validity = data.get("validity", "ACTIVE")
        if validity not in _VALIDITY:
            raise _invalid("Unknown revision validity")
        prior_fts = db.execute("""
            SELECT memora_cues FROM entities_fts WHERE rowid = ?
        """, (old["rowid"],)).fetchone() if old else None
        cues = data.get("memora_cues", prior_fts[0] if prior_fts is not None else "")
        if not isinstance(cues, str):
            raise _invalid("memora_cues must be a string")
        db.execute("""
            INSERT INTO entities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(namespace_id, entity_id) DO UPDATE SET current_rev = excluded.current_rev,
                acl_policy_id = excluded.acl_policy_id, canonical_title = excluded.canonical_title,
                summary_text = excluded.summary_text, updated_event_seq = excluded.updated_event_seq
        """, (namespace, entity_id, kind, rev, policy, title, body, seq, seq))
        if old:
            db.execute("""
                UPDATE entity_revisions SET validity = 'SUPERSEDED'
                WHERE namespace_id = ? AND entity_id = ? AND rev = ? AND validity = 'ACTIVE'
            """, (namespace, entity_id, rev - 1))
        db.execute("INSERT INTO entity_revisions VALUES (?, ?, ?, ?, ?, ?)",
                   (namespace, entity_id, rev, _json(payload), seq, validity))
        rowid = db.execute("SELECT rowid FROM entities WHERE namespace_id = ? AND entity_id = ?",
                           (namespace, entity_id)).fetchone()[0]
        db.execute("DELETE FROM entities_fts WHERE rowid = ?", (rowid,))
        if validity == "ACTIVE":
            db.execute("""
                INSERT INTO entities_fts(rowid, namespace_id, entity_id, acl_policy_id, title, body, memora_cues)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (rowid, namespace, entity_id, policy, title, body, cues))

    def _problem(
        self, db: sqlite3.Connection, namespace: str, entity_id: str, payload: dict[str, Any],
        event: d.AuthorityEvent,
    ) -> dict[str, Any]:
        row = self._entity(db, namespace, entity_id)
        old = json.loads(row["payload_json"]) if row else {}
        severity = payload.get("severity", old.get("severity", "medium"))
        if severity not in {"low", "medium", "high", "critical"}:
            raise _invalid("Unknown problem severity")
        criteria = _text(payload.get("resolution_criteria", old.get("resolution_criteria")), "resolution_criteria")
        if old and criteria != old.get("resolution_criteria"):
            raise _conflict("A problem's predeclared resolution criteria cannot be replaced")
        state = d.ProblemState(payload.get("state", old.get("state", d.ProblemState.SUSPECTED)))
        current = d.ProblemState(old.get("state", d.ProblemState.SUSPECTED))
        refs = _strings(old.get("evidence_refs", ()), "evidence_refs")
        declared_refs = _strings(payload.get("evidence_refs", ()), "evidence_refs")
        questions = _strings(payload.get("question_ids", old.get("question_ids", ())), "question_ids")
        problem = d.Problem(namespace, entity_id, criteria, severity, current, refs, questions)
        if state != current:
            evidence = event.payload.get("evidence_ref", payload.get("evidence_ref"))
            if evidence is None and (event.event_type.startswith("problem.") or "problem" in event.payload):
                evidence = next((ref for ref in reversed(declared_refs) if ref not in refs), None)
            if evidence is not None:
                evidence = _text(evidence, "evidence_ref")
            if row is None:
                raise _invalid("A problem must be recorded as SUSPECTED before advancing")
            problem = transition_problem(
                problem, state, evidence_ref=evidence,
                criteria_met=event.payload.get("criteria_met", payload.get("criteria_met")) is True,
            )
        if row is None or event.event_type in {"problem.recorded", "problem.transitioned"}:
            problem = d.Problem(namespace, entity_id, criteria, severity, state,
                                tuple(dict.fromkeys((*problem.evidence_refs, *declared_refs))), questions)
        details = {**old, **payload, **_mapping(problem, "problem")}
        details.pop("evidence_ref", None)
        details.pop("criteria_met", None)
        return details

    def _occurrence(self, db: sqlite3.Connection, namespace: str, data: Mapping[str, Any]) -> None:
        if data.get("namespace_id", namespace) != namespace:
            raise _invalid("Problem occurrence belongs to a different namespace")
        occurrence = _text(data.get("occurrence_id"), "occurrence_id")
        old = db.execute("SELECT * FROM problem_occurrences WHERE namespace_id = ? AND occurrence_id = ?",
                         (namespace, occurrence)).fetchone()
        problem, study, domain = (
            _text(data.get(field, old[field] if old else None), field)
            for field in ("problem_id", "study_id", "domain_id")
        )
        state = d.ProblemState(data.get("state", old["state"] if old else d.ProblemState.SUSPECTED))
        if state not in {d.ProblemState.SUSPECTED, d.ProblemState.PROVEN, d.ProblemState.PARTIALLY_MITIGATED,
                         d.ProblemState.RESOLVED, d.ProblemState.RETRACTED}:
            raise _invalid("Unknown problem occurrence state")
        evidence = data.get("evidence_ref")
        if "evidence_ref" not in data and old and state == old["state"]:
            evidence = old["evidence_ref"]
        if state != d.ProblemState.SUSPECTED:
            evidence = _text(evidence, "evidence_ref")
        links = tuple(data.get(field, old[field] if old else None)
                      for field in ("attempt_id", "experiment_id", "dataset_release"))
        for ref in links:
            if ref is not None:
                _text(ref, "occurrence reference")
        if old and (problem, study, domain, *links) != (
            old["problem_id"], old["study_id"], old["domain_id"], old["attempt_id"],
            old["experiment_id"], old["dataset_release"],
        ):
            raise _conflict("A problem occurrence cannot change its observation scope")
        if old and old["state"] != state:
            parent = db.execute("SELECT resolution_criteria FROM problems WHERE namespace_id = ? AND problem_id = ?",
                                (namespace, problem)).fetchone()
            transition_problem(
                d.Problem(namespace, problem, parent[0], state=d.ProblemState(old["state"])), state,
                evidence_ref=evidence, criteria_met=data.get("criteria_met") is True,
            )
        db.execute("INSERT OR IGNORE INTO domains (namespace_id, domain_id, name) VALUES (?, ?, ?)",
                   (namespace, domain, domain))
        db.execute("""
            INSERT INTO problem_occurrences (namespace_id, occurrence_id, problem_id, study_id, domain_id,
                    attempt_id, experiment_id, dataset_release, evidence_ref, state)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(namespace_id, occurrence_id) DO UPDATE SET
                evidence_ref = excluded.evidence_ref, state = excluded.state
        """, (namespace, occurrence, problem, study, domain, *links, evidence, state))

    @staticmethod
    def _lesson_payload(
        db: sqlite3.Connection, namespace: str, entity_id: str, data: dict[str, Any],
    ) -> dict[str, Any]:
        old = db.execute("SELECT * FROM lessons WHERE namespace_id = ? AND lesson_id = ?",
                         (namespace, entity_id)).fetchone()
        direction = data.get("direction_assessment", old["direction_assessment"] if old else "INCONCLUSIVE")
        implementation = data.get("implementation_status", old["implementation_status"] if old else "VALID_IMPL")
        if direction not in _DIRECTIONS or implementation not in _IMPLEMENTATIONS:
            raise _invalid("Unknown lesson assessment")
        if implementation != "VALID_IMPL":
            prior_direction = old["direction_assessment"] if old else None
            if direction in {"SUPPORTED", "REFUTED"} and direction != prior_direction:
                raise _invalid("A defective implementation cannot establish a scientific direction verdict")
            if prior_direction in {"SUPPORTED", "REFUTED"}:
                direction = prior_direction
        scope = data.get("applicability_scope", json.loads(old["applicability_scope"]) if old else {})
        previous_refs = json.loads(old["evidence_refs_json"]) if old else []
        refs = _strings(data.get("evidence_refs", previous_refs), "evidence_refs")
        if implementation != "VALID_IMPL" and old and direction in {"SUPPORTED", "REFUTED"}:
            scope = json.loads(old["applicability_scope"])
            refs = tuple(dict.fromkeys((*previous_refs, *refs)))
        return {**data, "direction_assessment": direction, "implementation_status": implementation,
                "applicability_scope": _mapping(scope, "applicability_scope"), "evidence_refs": refs}

    @staticmethod
    def _lesson(db: sqlite3.Connection, namespace: str, entity_id: str, payload: Mapping[str, Any]) -> None:
        db.execute("""
            INSERT INTO lessons VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(namespace_id, lesson_id)
            DO UPDATE SET direction_assessment = excluded.direction_assessment,
                implementation_status = excluded.implementation_status,
                applicability_scope = excluded.applicability_scope, evidence_refs_json = excluded.evidence_refs_json
        """, (namespace, entity_id, payload["direction_assessment"], payload["implementation_status"],
              _json(payload["applicability_scope"]), _json(payload["evidence_refs"])))

    def _alias(self, db: sqlite3.Connection, namespace: str, data: Mapping[str, Any]) -> None:
        concept = _text(data.get("concept_id"), "concept_id")
        row = self._entity(db, namespace, concept)
        if row is None or row["type_id"] != "Concept":
            raise _invalid("Aliases must belong to a concept")
        validity = data.get("validity", "ACTIVE")
        if validity not in _VALIDITY:
            raise _invalid("Unknown alias validity")
        db.execute("""
            INSERT INTO concept_aliases VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(namespace_id, concept_id, alias_text, language) DO UPDATE SET
                scope_ref = excluded.scope_ref, validity = excluded.validity
        """, (namespace, concept, _text(data.get("alias_text"), "alias_text"),
              _text(data.get("language", "en"), "language"), _text(data.get("scope_ref", "*"), "scope_ref"), validity))

    def _question_links(
        self, db: sqlite3.Connection, namespace: str, entity_id: str, linked_ids: tuple[str, ...], *,
        from_problem: bool,
    ) -> None:
        other_type, field = ("Question", "problem_ids") if from_problem else ("Problem", "question_ids")
        declared_elsewhere = db.execute("""
            SELECT e.entity_id FROM entities AS e JOIN entity_revisions AS r
              ON (e.namespace_id, e.entity_id, e.current_rev) = (r.namespace_id, r.entity_id, r.rev)
            WHERE e.namespace_id = ? AND e.type_id = ? AND EXISTS (
                SELECT 1 FROM json_each(r.payload_json, ?) AS ref WHERE ref.value = ?
            )
        """, (namespace, other_type, f"$.{field}", entity_id))
        links = set(linked_ids).union(row[0] for row in declared_elsewhere)
        forward, reverse = ("raises", "investigates") if from_problem else ("investigates", "raises")
        old_links = db.execute("""
            SELECT edge_id, target_id FROM edges WHERE namespace_id = ? AND source_id = ?
            AND edge_type_id = ? AND validity = 'ACTIVE'
        """, (namespace, entity_id, forward)).fetchall()
        for edge in old_links:
            target = edge["target_id"]
            if target not in links and edge["edge_id"] == d.content_digest((forward, entity_id, target)):
                db.execute("""
                    UPDATE edges SET validity = 'RETRACTED' WHERE namespace_id = ? AND edge_id IN (?, ?)
                """, (namespace, edge["edge_id"], d.content_digest((reverse, target, entity_id))))
        for linked_id in sorted(links):
            if self._entity(db, namespace, linked_id) is not None:
                self._link(db, namespace, entity_id, linked_id, forward)
                self._link(db, namespace, linked_id, entity_id, reverse)

    def _link(self, db: sqlite3.Connection, namespace: str, source: str, target: str, kind: str) -> None:
        self._edge(db, namespace, {
            "edge_id": d.content_digest((kind, source, target)), "edge_type_id": kind,
            "source_id": source, "target_id": target,
        })

    def _edge(self, db: sqlite3.Connection, namespace: str, data: Mapping[str, Any]) -> None:
        edge_id, kind, source, target = (
            _text(data.get(field), field) for field in ("edge_id", "edge_type_id", "source_id", "target_id")
        )
        source_row, target_row = self._entity(db, namespace, source), self._entity(db, namespace, target)
        registered = db.execute("SELECT * FROM edge_types WHERE edge_type_id = ?", (kind,)).fetchone()
        if registered is None or source_row is None or target_row is None:
            raise _invalid("Unknown edge type or endpoint")
        pair = (source_row["type_id"], target_row["type_id"])
        allowed = db.execute("""
            SELECT source_type, target_type FROM edge_type_pairs WHERE edge_type_id = ?
        """, (kind,)).fetchall()
        allowed_pairs = {tuple(row) for row in allowed}
        if pair not in allowed_pairs and not (registered["symmetry"] == "symmetric" and pair[::-1] in allowed_pairs):
            raise _invalid("Edge type does not allow these endpoint types")
        validity = data.get("validity", "ACTIVE")
        if validity not in {"ACTIVE", "RETRACTED", "SUPERSEDED"}:
            raise _invalid("Unknown edge validity")
        if registered["symmetry"] == "symmetric" and target < source:
            source, target = target, source
            source_row, target_row = target_row, source_row
            source_rev = data.get("target_rev", source_row["current_rev"])
            target_rev = data.get("source_rev", target_row["current_rev"])
        else:
            source_rev = data.get("source_rev", source_row["current_rev"])
            target_rev = data.get("target_rev", target_row["current_rev"])
        previous = db.execute("""
            SELECT edge_type_id, source_id, target_id FROM edges WHERE namespace_id = ? AND edge_id = ?
        """, (namespace, edge_id)).fetchone()
        if previous is not None and tuple(previous) != (kind, source, target):
            raise _conflict("An edge cannot change its type or endpoints")
        if registered["cycle_policy"] == "dag_strict" and validity == "ACTIVE":
            cycle = db.execute("""
                WITH RECURSIVE reach(entity_id) AS (
                    SELECT ? UNION
                    SELECT e.target_id FROM reach JOIN edges AS e ON e.source_id = reach.entity_id
                      JOIN edge_types AS t USING (edge_type_id)
                    WHERE e.namespace_id = ? AND e.validity = 'ACTIVE' AND t.cycle_policy = 'dag_strict'
                ) SELECT 1 FROM reach WHERE entity_id = ?
            """, (target, namespace, source)).fetchone()
            if cycle:
                raise _invalid("The edge would create a dependency cycle")
        db.execute("""
            INSERT INTO edges VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(namespace_id, edge_id) DO UPDATE SET source_rev = excluded.source_rev,
                target_rev = excluded.target_rev, assertion_json = excluded.assertion_json, validity = excluded.validity
        """, (namespace, edge_id, kind, source, source_rev, target, target_rev,
              _json(_mapping(data.get("assertion", {}), "assertion")), validity))
        if "evidence" in data:
            evidence = data["evidence"]
            if not isinstance(evidence, (list, tuple)):
                raise _invalid("Edge evidence must be a list")
            db.execute("DELETE FROM edge_evidence WHERE namespace_id = ? AND edge_id = ?", (namespace, edge_id))
            for item in evidence:
                record = _mapping(item, "edge evidence")
                entity_id = _text(record.get("entity_id"), "evidence entity_id")
                row = self._entity(db, namespace, entity_id)
                if row is None or row["type_id"] != "Evidence":
                    raise _invalid("Edge evidence must reference an Evidence entity")
                db.execute("INSERT INTO edge_evidence VALUES (?, ?, ?, ?)",
                           (namespace, edge_id, entity_id, record.get("rev", row["current_rev"])))

    def query(self, query: d.GraphQuery, access: d.AccessContext) -> d.GraphPage:
        return self._graph(query, access, proven_only=False)

    def proven_problems(self, query: d.GraphQuery, access: d.AccessContext) -> d.GraphPage:
        """Return open proven or partially mitigated patterns with their scoped occurrences."""
        return self._graph(query, access, proven_only=True)

    def query_cross_domain_concept(
        self, concept_slug: str, principal: d.AccessContext, *, domain_ids: tuple[str, ...] = (),
        limit: int | None = None, cursor: d.Cursor | None = None,
    ) -> d.GraphPage:
        """Return linked arms, lessons, and open proven problems in the principal's namespace.

        A concept matches its entity ID or its declared payload slug. A problem
        can be linked directly or through an occurrence of a linked experiment.
        With no limit, the result covers all readable domains in one query.
        """
        _access(principal.namespace_id, principal)
        slug = _text(concept_slug, "concept_slug")
        domains = _strings(domain_ids, "domain_ids")
        if limit is None and cursor is not None:
            raise _invalid("A concept query cursor requires a limit")
        count, offset = (-1, 0) if limit is None else _page(limit, cursor)
        params = dict(namespace=principal.namespace_id, principal=principal.principal_id, slug=slug,
                      domains=_json(domains), count=count, offset=offset, limit=-1 if limit is None else limit)
        with self._transaction() as db:
            rows = db.execute(f"""
                WITH visible AS MATERIALIZED ({_VISIBLE}),
                concepts AS (
                    SELECT entity_id FROM visible WHERE type_id = 'Concept'
                      AND (entity_id = :slug OR json_extract(payload_json, '$.slug') = :slug)
                ),
                linked AS MATERIALIZED (
                    {_VISIBLE_EDGES}
                      AND e.edge_type_id = 'instantiates_concept' AND e.target_id IN (SELECT entity_id FROM concepts)
                ),
                related(entity_id) AS (
                    SELECT source_id FROM linked
                    UNION
                    SELECT p.problem_id FROM linked AS link
                    JOIN problem_occurrences AS p
                      ON (p.namespace_id, p.experiment_id) = (link.namespace_id, link.source_id)
                    JOIN visible AS v ON v.entity_id = p.problem_id
                    WHERE p.state IN ('PROVEN', 'PARTIALLY_MITIGATED')
                      AND link.source_id IN (SELECT entity_id FROM visible WHERE type_id = 'Experiment')
                      AND (:domains = '[]' OR p.domain_id IN (SELECT value FROM json_each(:domains)))
                      AND {_OCCURRENCE_VISIBLE}
                ),
                selected AS MATERIALIZED (
                    SELECT v.* FROM related JOIN visible AS v USING (entity_id)
                    WHERE (
                        v.type_id IN ('Experiment', 'Lesson') OR EXISTS (
                            SELECT 1 FROM problems AS p WHERE (p.namespace_id, p.problem_id) = (v.namespace_id, v.entity_id)
                              AND p.state IN ('PROVEN', 'PARTIALLY_MITIGATED')
                        )
                    ) AND {_DOMAIN_FILTER}
                    ORDER BY v.entity_id LIMIT :count OFFSET :offset
                )
                SELECT v.*, {_GRAPH_COLUMNS},
                    CASE WHEN row_number() OVER (ORDER BY v.entity_id) = 1 THEN (
                        SELECT {_EDGE_JSON} FROM (
                            SELECT * FROM linked
                            WHERE source_id IN (SELECT entity_id FROM selected ORDER BY entity_id LIMIT :limit)
                            ORDER BY edge_id
                        )
                    ) END AS graph_edges
                FROM selected AS v ORDER BY v.entity_id
            """, params).fetchall()
        return self._graph_page(rows, limit, offset)

    def _graph(self, query: d.GraphQuery, access: d.AccessContext, *, proven_only: bool) -> d.GraphPage:
        _access(query.namespace_id, access)
        count, offset = _page(query.limit, query.cursor)
        params = dict(namespace=query.namespace_id, principal=access.principal_id, anchor=query.entity_id,
                      domains=_json(query.domain_ids), types=_json(query.type_ids), count=count,
                      offset=offset, proven=proven_only, limit=query.limit)
        with self._transaction() as db:
            rows = db.execute(f"""
                WITH visible AS MATERIALIZED ({_VISIBLE}),
                visible_edges AS MATERIALIZED ({_VISIBLE_EDGES}),
                neighborhood(entity_id) AS (
                    SELECT entity_id FROM visible WHERE entity_id = :anchor
                    UNION SELECT source_id FROM visible_edges WHERE target_id = :anchor
                    UNION SELECT target_id FROM visible_edges WHERE source_id = :anchor
                ),
                selected AS MATERIALIZED (
                    SELECT v.* FROM visible AS v
                    WHERE (:anchor IS NULL OR v.entity_id IN neighborhood)
                      AND (:types = '[]' OR v.type_id IN (SELECT value FROM json_each(:types)))
                      AND (:proven = 0 OR EXISTS (
                          SELECT 1 FROM problems AS p WHERE p.namespace_id = v.namespace_id AND p.problem_id = v.entity_id
                          AND p.state IN ('PROVEN', 'PARTIALLY_MITIGATED')
                      ))
                      AND {_DOMAIN_FILTER}
                    ORDER BY v.entity_id LIMIT :count OFFSET :offset
                )
                SELECT v.*, {_GRAPH_COLUMNS},
                    CASE WHEN row_number() OVER (ORDER BY v.entity_id) = 1 THEN (
                        SELECT {_EDGE_JSON}
                        FROM (
                            SELECT * FROM visible_edges
                            WHERE (:anchor IS NULL OR source_id = :anchor OR target_id = :anchor)
                              AND EXISTS (
                                  SELECT 1 FROM (
                                      SELECT entity_id FROM selected ORDER BY entity_id LIMIT :limit
                                  ) AS page WHERE page.entity_id IN (source_id, target_id)
                              )
                            ORDER BY edge_id
                        )
                    ) END AS graph_edges
                FROM selected AS v ORDER BY v.entity_id
            """, params).fetchall()
        return self._graph_page(rows, query.limit, offset)

    def _graph_page(self, rows: list[sqlite3.Row], limit: int | None, offset: int) -> d.GraphPage:
        entities = tuple(self._graph_item(row) for row in rows[:limit])
        graph_edges = tuple(json.loads(rows[0]["graph_edges"])) if rows else ()
        cursor = d.Cursor(offset + limit) if limit is not None and len(rows) > limit else None
        return d.GraphPage(items=entities, next_cursor=cursor, entities=entities, edges=graph_edges)

    @staticmethod
    def _graph_item(row: sqlite3.Row) -> dict[str, Any]:
        domain_ids = tuple(json.loads(row["graph_domains"]))
        payload = json.loads(row["payload_json"])
        payload.update(json.loads(row["graph_refs"]))
        item = {field: row[field] for field in (
            "namespace_id", "entity_id", "type_id", "canonical_title", "summary_text", "current_rev", "validity",
        )}
        item.update(payload=payload, domain_ids=domain_ids, study_memberships=json.loads(row["graph_studies"]))
        if row["type_id"] == "Concept":
            item["aliases"] = json.loads(row["graph_aliases"])
        if row["type_id"] == "Problem":
            occurrences = json.loads(row["graph_occurrences"])
            item["occurrences"] = occurrences
            item["domain_ids"] = tuple(sorted(set(domain_ids).union(p["domain_id"] for p in occurrences)))
        if row["type_id"] in {"Experiment", "Lesson"}:
            scope = payload.get("applicability_scope", {})
            context = dict(scope) if isinstance(scope, Mapping) else {}
            if isinstance(contract := payload.get("eval_contract"), Mapping):
                context.setdefault("endpoint", contract.get("endpoint"))
            context.setdefault("control", payload.get("control_exp_id"))
            item["comparison_scopes"] = tuple(
                {"domain": domain, **{axis: payload.get(axis, context.get(axis)) for axis in _GROUP_AXES}}
                for domain in domain_ids
            )
        return item

    @staticmethod
    def _aliases(db: sqlite3.Connection, namespace: str, entity_id: str) -> tuple[dict[str, Any], ...]:
        return tuple(dict(item) for item in db.execute("""
            SELECT alias_text, language, scope_ref FROM concept_aliases
            WHERE namespace_id = ? AND concept_id = ? AND validity = 'ACTIVE'
            ORDER BY alias_text, language
        """, (namespace, entity_id)))

    def _reference_visible(
        self, db: sqlite3.Connection, ref: str, access: d.AccessContext, *, known_only: bool = False,
    ) -> bool:
        row = self._entity(db, access.namespace_id, ref)
        if row is None:
            return not known_only
        return row["validity"] == "ACTIVE" and self._has_permission(db, access, row["acl_policy_id"], "read")

    def search(self, query: d.RetrievalQuery, access: d.AccessContext) -> d.RetrievalPage:
        _access(query.namespace_id, access)
        count, offset = _page(query.limit, query.cursor)
        if not isinstance(query.text, str) or "\0" in query.text or len(query.text) > 1024:
            raise _invalid("Knowledge search text must be at most 1024 characters")
        phrases = (part for part in query.text.split() if _MATCH_TERMS.search(part))
        match = " AND ".join('"' + part.replace('"', '""') + '"' for part in phrases)
        if not match:
            return d.RetrievalPage()
        params = dict(namespace=query.namespace_id, principal=access.principal_id, domains=_json(query.domain_ids))
        with self._transaction() as db:
            # FTS5 computes corpus statistics across its entire table, even when a WHERE
            # clause hides rows. Materialize the authorized candidates before running MATCH.
            db.execute(f"""
                WITH visible AS MATERIALIZED ({_VISIBLE})
                INSERT INTO temp.authorized_fts(rowid, title, body, cues)
                SELECT v.rowid, f.title, f.body, f.memora_cues || ' ' || COALESCE((
                    SELECT group_concat(alias_text, ' ') FROM (
                        SELECT alias_text FROM concept_aliases AS a
                        WHERE a.namespace_id = v.namespace_id AND a.concept_id = v.entity_id
                          AND a.validity = 'ACTIVE' ORDER BY alias_text, language
                    )
                ), '')
                FROM visible AS v JOIN main.entities_fts AS f ON f.rowid = v.rowid
                WHERE {_DOMAIN_FILTER}
            """, params)
            rows = db.execute("""
                SELECT e.entity_id, e.type_id, e.canonical_title, e.namespace_id,
                       -bm25(authorized_fts, 3.0, 1.0, 1.0) AS score,
                       snippet(authorized_fts, -1, '[', ']', ' … ', 24) AS snippet
                FROM temp.authorized_fts JOIN entities AS e ON e.rowid = authorized_fts.rowid
                WHERE authorized_fts MATCH ?
                ORDER BY score DESC, e.entity_id LIMIT ? OFFSET ?
            """, (match, count, offset)).fetchall()
            db.execute("DELETE FROM temp.authorized_fts")
        cursor = d.Cursor(offset + query.limit) if len(rows) == count else None
        return d.RetrievalPage(items=tuple(dict(row) for row in rows[:query.limit]), next_cursor=cursor)

    @staticmethod
    def _has_permission(db: sqlite3.Connection, access: d.AccessContext, policy: str, permission: str) -> bool:
        return db.execute("""
            SELECT 1 FROM acl_grants WHERE namespace_id = ? AND acl_policy_id = ?
            AND permission = ? AND ? GLOB principal_pattern LIMIT 1
        """, (access.namespace_id, policy, permission, access.principal_id)).fetchone() is not None

    def _editorial_entity(
        self, db: sqlite3.Connection, access: d.AccessContext, entity_id: str, default_policy: str, *, write: bool,
    ) -> sqlite3.Row | None:
        row = self._entity(db, access.namespace_id, entity_id)
        policy = row["acl_policy_id"] if row is not None else default_policy
        permissions = ("read", "sync", "write") if write else ("read", "sync")
        if (row is not None and row["validity"] != "ACTIVE") or not all(
            self._has_permission(db, access, policy, permission) for permission in permissions
        ):
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Knowledge entity is unavailable for sync")
        return row

    def _editorial_snapshot(
        self, db: sqlite3.Connection, access: d.AccessContext, row: sqlite3.Row,
    ) -> dict[str, Any]:
        kind, payload = row["type_id"], json.loads(row["payload_json"])
        if kind == "Problem" and payload["state"] not in {"PROVEN", "PARTIALLY_MITIGATED", "RESOLVED"}:
            raise _invalid("Only proven problems can sync to a knowledge base")
        if kind not in _KB_TYPES:
            raise _invalid("Knowledge base supports concepts, lessons, and proven problems")
        namespace, entity_id = row["namespace_id"], row["entity_id"]
        facts = {field: payload[field] for field in _EDITORIAL_FACTS.get(kind, ())}
        if "evidence_refs" in facts:
            facts["evidence_refs"] = tuple(
                ref for ref in facts["evidence_refs"] if self._reference_visible(db, ref, access)
            )
        domain_ids = tuple(domain[0] for domain in db.execute("""
            SELECT domain_id FROM domain_memberships WHERE namespace_id = ? AND entity_id = ? ORDER BY domain_id
        """, (namespace, entity_id)))
        return {
            "namespace_id": namespace, "entity_id": entity_id, "type_id": kind,
            "title": row["canonical_title"], "body": row["summary_text"], "domain_ids": domain_ids,
            "aliases": self._aliases(db, namespace, entity_id) if kind == "Concept" else (), "facts": facts,
        }

    def _import_editorial(
        self, db: sqlite3.Connection, access: d.AccessContext, document: dict[str, Any],
        default_policy: str, links: tuple[str, ...], connector_id: str,
    ) -> None:
        namespace, entity_id = access.namespace_id, document["entity_id"]
        row = self._editorial_entity(db, access, entity_id, default_policy, write=True)
        kind = document["type_id"]
        if row is not None and row["type_id"] != kind:
            raise _conflict("A sync document cannot change its entity type")
        payload = json.loads(row["payload_json"]) if row else {}
        facts = document["facts"]
        seq = self._watermark(db, namespace).last_authority_seq
        fields = dict(entity_id=entity_id, type_id=kind, canonical_title=document["title"], summary_text=document["body"],
                      domain_ids=document["domain_ids"])
        if kind == "Problem":
            if row is None:
                # A KB may cite an already projected piece of evidence. Its prose cannot
                # establish evidence or attest a mitigation or resolution on its own.
                refs = _strings(facts.get("evidence_refs", ()), "evidence_refs")
                verified = [
                    ref for ref in refs if self._reference_visible(db, ref, access, known_only=True)
                    and self._entity(db, namespace, ref)["type_id"] == "Evidence"
                ]
                if facts.get("state") != "PROVEN" or not verified or len(verified) != len(refs):
                    raise _invalid("A new proven KB problem must cite accessible projected evidence")
                suspected = {**facts, "state": "SUSPECTED"}
                self._project_entity(db, d.AuthorityEvent("editorial", namespace, "editorial", access.principal_id,
                                                         seq=seq), {**fields, "payload": suspected})
                payload = {**facts, "evidence_ref": verified[0]}
            elif _json(facts) != _json(self._editorial_snapshot(db, access, row)["facts"]):
                raise _conflict("A KB edit cannot replace an accepted problem assessment")
        if kind == "Lesson":
            payload.update(facts)
        self._project_entity(db, d.AuthorityEvent("editorial", namespace, "editorial", access.principal_id, seq=seq),
                             {**fields, "payload": payload, "acl_policy_id": row["acl_policy_id"] if row else default_policy})
        if kind == "Concept":
            db.execute("DELETE FROM concept_aliases WHERE namespace_id = ? AND concept_id = ?", (namespace, entity_id))
            for alias in document["aliases"]:
                self._alias(db, namespace, {**alias, "concept_id": entity_id})
        self._set_wikilinks(db, access, entity_id, links, connector_id)

    def _set_wikilinks(
        self, db: sqlite3.Connection, access: d.AccessContext, entity_id: str, links: tuple[str, ...], connector_id: str,
    ) -> None:
        namespace = access.namespace_id
        db.execute("""
            UPDATE edges SET validity = 'RETRACTED' WHERE namespace_id = ? AND source_id = ?
                AND edge_type_id = 'wikilink' AND json_extract(assertion_json, '$.connector_id') = ?
        """, (namespace, entity_id, connector_id))
        for target in links:
            other = self._entity(db, namespace, target)
            if other is None or other["type_id"] not in _KB_TYPES or not self._has_permission(
                db, access, other["acl_policy_id"], "read"
            ) or not self._has_permission(db, access, other["acl_policy_id"], "sync") or other["validity"] != "ACTIVE":
                continue
            self._edge(db, namespace, {
                "edge_id": d.content_digest(("wikilink", connector_id, entity_id, target)),
                "edge_type_id": "wikilink", "source_id": entity_id, "target_id": target,
                "assertion": {"connector_id": connector_id},
            })

    @staticmethod
    def _sync_link(db: sqlite3.Connection, target: d.PublicationTarget, scope: str) -> sqlite3.Row | None:
        return db.execute("""
            SELECT * FROM external_sync_links WHERE connector_scope = ? AND namespace_id = ? AND remote_id = ?
        """, (scope, target.namespace_id, target.remote_id)).fetchone()

    @staticmethod
    def _record_sync(
        db: sqlite3.Connection, revision: d.RemoteRevision, entity_id: str, local_digest: str, scope: str, *,
        local_dirty: bool = False,
    ) -> None:
        target = revision.target
        db.execute("""
            INSERT INTO external_sync_links (connector_id, connector_scope, remote_id, namespace_id, entity_id,
                                             remote_version, base_digest, local_digest, sync_state, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(connector_scope, namespace_id, remote_id) DO UPDATE SET
                remote_version = excluded.remote_version, base_digest = excluded.base_digest,
                local_digest = excluded.local_digest, sync_state = excluded.sync_state,
                updated_at_utc = excluded.updated_at_utc
        """, (target.connector_id, scope, target.remote_id, target.namespace_id, entity_id, revision.version,
              revision.digest, local_digest, "LOCAL_DIRTY" if local_dirty else "SYNCED", _now()))


_VISIBLE_EDGES = """
    SELECT e.* FROM edges AS e JOIN entity_revisions AS src_rev
        ON (src_rev.namespace_id, src_rev.entity_id, src_rev.rev) = (e.namespace_id, e.source_id, e.source_rev)
      JOIN entity_revisions AS dst_rev
        ON (dst_rev.namespace_id, dst_rev.entity_id, dst_rev.rev) = (e.namespace_id, e.target_id, e.target_rev)
    WHERE e.namespace_id = :namespace AND e.validity = 'ACTIVE'
      AND e.source_id IN (SELECT entity_id FROM visible)
      AND e.target_id IN (SELECT entity_id FROM visible)
      AND src_rev.validity IN ('ACTIVE', 'SUPERSEDED') AND dst_rev.validity IN ('ACTIVE', 'SUPERSEDED')
      AND NOT EXISTS (
        SELECT 1 FROM edge_evidence AS binding WHERE binding.namespace_id = e.namespace_id
          AND binding.edge_id = e.edge_id AND NOT EXISTS (
            SELECT 1 FROM visible AS v JOIN entity_revisions AS r
              ON (r.namespace_id, r.entity_id) = (v.namespace_id, v.entity_id)
            WHERE v.entity_id = binding.evidence_entity_id AND r.rev = binding.evidence_rev
              AND r.validity IN ('ACTIVE', 'SUPERSEDED')
          )
    )
"""
# Bound references use the same materialized visibility set as edge expansion.
# Opaque external evidence references are carried by their containing entity.
_OCCURRENCE_VISIBLE = """
    NOT EXISTS (
        SELECT 1 FROM entities AS subject
        WHERE subject.namespace_id = v.namespace_id
          AND subject.entity_id IN (p.study_id, p.attempt_id, p.experiment_id, p.evidence_ref)
          AND subject.entity_id NOT IN (SELECT entity_id FROM visible)
    )
"""
_EDGE_JSON = """
    json_group_array(json_object(
        'namespace_id', namespace_id, 'edge_id', edge_id, 'edge_type_id', edge_type_id,
        'source_id', source_id, 'source_rev', source_rev, 'target_id', target_id,
        'target_rev', target_rev, 'validity', validity, 'assertion', json(assertion_json)
    ))
"""
_DOMAIN_FILTER = f"""
    (:domains = '[]' OR EXISTS (
        SELECT 1 FROM domain_memberships AS m WHERE (m.namespace_id, m.entity_id) = (v.namespace_id, v.entity_id)
          AND m.domain_id IN (SELECT value FROM json_each(:domains))
    ) OR EXISTS (
        SELECT 1 FROM problem_occurrences AS p WHERE (p.namespace_id, p.problem_id) = (v.namespace_id, v.entity_id)
          AND p.domain_id IN (SELECT value FROM json_each(:domains)) AND {_OCCURRENCE_VISIBLE}
    ))
"""
_GRAPH_COLUMNS = f"""
    (SELECT json_group_array(domain_id) FROM (
        SELECT domain_id FROM domain_memberships AS m
        WHERE (m.namespace_id, m.entity_id) = (v.namespace_id, v.entity_id)
          AND (:domains = '[]' OR domain_id IN (SELECT value FROM json_each(:domains)))
        ORDER BY domain_id
    )) AS graph_domains,
    (SELECT json_group_array(json_object('study_id', study_id, 'role', role)) FROM (
        SELECT study_id, role FROM study_memberships AS m
        WHERE (m.namespace_id, m.entity_id) = (v.namespace_id, v.entity_id) ORDER BY study_id, role
    )) AS graph_studies,
    (SELECT json_group_array(json_object('alias_text', alias_text, 'language', language, 'scope_ref', scope_ref))
     FROM (
        SELECT alias_text, language, scope_ref FROM concept_aliases AS a
        WHERE (a.namespace_id, a.concept_id) = (v.namespace_id, v.entity_id) AND a.validity = 'ACTIVE'
        ORDER BY alias_text, language
    )) AS graph_aliases,
    (SELECT json_group_object(field.key, json((
        SELECT json_group_array(ref.value) FROM json_each(field.value) AS ref WHERE ref.type = 'text' AND (
            ref.value IN (SELECT entity_id FROM visible) OR (field.key = 'evidence_refs' AND NOT EXISTS (
                SELECT 1 FROM entities AS subject WHERE subject.namespace_id = v.namespace_id
                  AND subject.entity_id = ref.value
            ))
        )
    ))) FROM json_each(v.payload_json) AS field
    WHERE field.type = 'array' AND field.key IN ('question_ids', 'problem_ids', 'concept_ids', 'evidence_refs'))
    AS graph_refs,
    CASE WHEN v.type_id = 'Problem' THEN (SELECT json_group_array(json_object(
        'occurrence_id', occurrence_id, 'namespace_id', namespace_id, 'problem_id', problem_id, 'study_id', study_id,
        'domain_id', domain_id, 'attempt_id', attempt_id, 'experiment_id', experiment_id,
        'dataset_release', dataset_release, 'evidence_ref', evidence_ref, 'state', state
    )) FROM (
        SELECT p.* FROM problem_occurrences AS p WHERE (p.namespace_id, p.problem_id) = (v.namespace_id, v.entity_id)
          AND (:domains = '[]' OR p.domain_id IN (SELECT value FROM json_each(:domains)))
          AND {_OCCURRENCE_VISIBLE} ORDER BY p.occurrence_id
    )) END AS graph_occurrences
"""
_EDITORIAL_FACTS = {
    "Problem": ("state", "severity", "resolution_criteria", "evidence_refs"),
    "Lesson": ("direction_assessment", "implementation_status", "applicability_scope", "evidence_refs"),
}
