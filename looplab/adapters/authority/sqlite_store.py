"""SQLite WAL authority and the SQL implementation shared with PostgreSQL."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, closing, contextmanager, suppress
from dataclasses import dataclass, field as dataclass_field, fields, replace
from datetime import datetime, timezone
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
import errno
import gzip
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from threading import Lock
from typing import Any, NoReturn, TypeVar
from uuid import uuid4

from looplab.core import leases
from looplab.core.ports import AuthorityView
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode as E, ErrorDetail, ProtocolError

from .migrations import (
    KIND_REGISTRIES, Migration, SQL, get_meta, migrations_for, require_schema, run_migrations, set_meta,
)

__all__ = [
    "DisclosureWatermark", "ExecutionReadback", "SQLiteAuthorityStore", "VaultReadback", "check_local_filesystem",
]

_T = TypeVar("_T")
_LOCAL_FILESYSTEMS = frozenset({
    "apfs", "bcachefs", "btrfs", "ext2", "ext3", "ext4", "f2fs", "hfs", "hfsplus",
    "jfs", "nilfs2", "ntfs", "ntfs3", "ufs", "xfs", "zfs",
})
_MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")


def _unescape_mount_path(value: str) -> str:
    return _MOUNT_ESCAPE.sub(lambda match: chr(int(match[1], 8)), value)


def _mounts() -> Iterator[tuple[Path, str]]:
    if sys.platform.startswith("linux"):
        with Path("/proc/self/mountinfo").open(encoding="utf-8", errors="surrogateescape") as mountinfo:
            for line in mountinfo:
                location, filesystem = line.split(" - ", 1)
                yield Path(_unescape_mount_path(location.split()[4])), filesystem.split()[0]
    elif sys.platform == "darwin":
        output = subprocess.run(
            ["/sbin/mount"], check=True, capture_output=True, text=True, timeout=5,
        ).stdout
        for line in output.splitlines():
            match = re.fullmatch(r".+? on (.+) \(([^,()]+)(?:,.*)?\)", line)
            if match is None:
                raise ValueError("Unrecognized mount record")
            yield Path(_unescape_mount_path(match[1])), match[2]


def check_local_filesystem(
    path: str | os.PathLike[str], *, volatile_demo: bool = False, local_demo_only: bool = False,
) -> None:
    """Refuse remote, FUSE, volatile and unidentified authority storage."""
    if volatile_demo and not local_demo_only:
        return
    if not volatile_demo and sqlite3.sqlite_version_info < (3, 45):
        raise ProtocolError(E.ISOLATION_UNENFORCEABLE, "Persistent authority requires SQLite 3.45 or newer")
    remediation = "Place authority.sqlite and its WAL on a persistent local disk"
    try:
        resolved = Path(path).resolve()
        candidates = [
            (len(mount.parts), kind) for mount, kind in _mounts()
            if resolved.is_relative_to(mount)
        ]
        depth = max((depth for depth, _ in candidates), default=0)
        filesystems = {kind for candidate_depth, kind in candidates if candidate_depth == depth}
    except (OSError, RuntimeError, ValueError, IndexError, subprocess.SubprocessError) as error:
        raise ProtocolError(
            E.ISOLATION_UNENFORCEABLE, f"Cannot verify the authority filesystem. {remediation}.",
        ) from error
    allowed = (
        _LOCAL_FILESYSTEMS | {"overlay"}
        if os.getenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "").strip().lower() in {"1", "true", "yes"}
        else _LOCAL_FILESYSTEMS
    )
    if volatile_demo:
        allowed = _LOCAL_FILESYSTEMS | {"overlay", "tmpfs", "ramfs"}
    if not filesystems or filesystems - allowed or (not volatile_demo and resolved.is_relative_to("/dev/shm")):
        detected = ", ".join(sorted(filesystems)) or "unknown"
        hint = (
            " (for ephemeral/container runs pass --volatile-demo, or set LOOPLAB_ALLOW_OVERLAY_LOCAL=1 on overlayfs)"
            if "overlay" in filesystems or resolved.is_relative_to("/dev/shm") or "tmpfs" in filesystems
            else ""
        )
        raise ProtocolError(
            E.ISOLATION_UNENFORCEABLE, f"Authority filesystem refused ({detected}). {remediation}{hint}.",
        )


# The wire format omits types nested in JSONMap. Keep those types on disk so an
# exact command retry gives the same Python response as the original commit.
_RECORD_TYPES = {
    cls.__name__: cls for cls in vars(d).values()
    if isinstance(cls, type) and cls.__module__ == d.__name__ and issubclass(cls, (d.FrozenDTO, StrEnum))
}
_RECORD_TYPES.update(ErrorDetail=ErrorDetail, ErrorCode=E)


def _encode(value: object) -> object:
    if isinstance(value, datetime):
        return {"$type": "datetime", "value": value.isoformat()}
    if isinstance(value, StrEnum):
        return {"$type": type(value).__name__, "value": value.value}
    if isinstance(value, (d.FrozenDTO, ErrorDetail)):
        return {"$type": type(value).__name__, "value": {
            field.name: _encode(getattr(value, field.name)) for field in fields(value)
        }}
    if isinstance(value, Mapping):
        encoded = {key: _encode(item) for key, item in value.items()}
        return {"$type": "mapping", "value": encoded} if "$type" in encoded else encoded
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    return value


def _decode(value: object) -> object:
    if isinstance(value, list):
        return tuple(_decode(item) for item in value)
    if not isinstance(value, dict):
        return value
    if "$type" not in value:
        return {key: _decode(item) for key, item in value.items()}
    kind, body = value["$type"], value["value"]
    if kind == "datetime":
        return datetime.fromisoformat(body)
    model = dict if kind == "mapping" else _RECORD_TYPES[kind]
    if issubclass(model, StrEnum):
        return model(body)
    if not isinstance(body, dict):
        raise TypeError("An encoded authority object requires a mapping")
    return model(**{key: _decode(item) for key, item in body.items()})


def _record(value: object) -> str:
    return _wire(_encode(value))


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"Nonfinite JSON number: {value}")


def _finite_record_float(text: str) -> float:
    value = float(text)
    if not isfinite(value):
        raise ValueError("Nonfinite journal number")
    return value


def _unique_record(pairs: list[tuple[str, object]]) -> dict[str, object]:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Duplicate journal field")
    return record


def _read_record(model: type[_T], payload: str) -> _T:
    try:
        value = _decode(json.loads(payload, parse_constant=_reject_json_constant,
                                   parse_float=_finite_record_float, object_pairs_hook=_unique_record))
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError) as error:
        message = f"The stored authority {model.__name__} record is malformed"
        raise ProtocolError(E.EXECUTION_UNKNOWN, message) from error
    if not isinstance(value, model):
        raise ProtocolError(E.EXECUTION_UNKNOWN, "The authority record has an unexpected type")
    return value


def _wire(value: object) -> str:
    return d.canonical_json(value).decode()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_text(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


# Indexed columns carry relationships, fences, and scheduling keys. record_json
# carries the complete DTO, including fields added beyond the section 6.1 DDL.
@dataclass(frozen=True, slots=True)
class _Entity:
    name: str
    table: str
    model: type[d.FrozenDTO]
    key: tuple[str, ...]
    columns: tuple[str, ...]
    aliases: tuple[tuple[str, str], ...] = ()


_ENTITIES = (
    _Entity("studies", "studies", d.Study, ("study_id",),
            ("namespace_id", "campaign_id", "domain_id", "task_key", "state", "active_protocol_rev",
             "active_driver_term", "preset_id", "guidance_dial"),
            (("active_protocol_rev", "protocol_rev"), ("active_driver_term", "driver_term"))),
    _Entity("revisions", "protocol_revisions", d.ProtocolRevision, ("study_id", "protocol_rev"),
            ("measurement_digest", "admission_digest", "manifest_blob_ref", "author_principal", "reason")),
    _Entity("drivers", "driver_leases", d.DriverLease, ("study_id", "driver_term"),
            ("holder_principal", "holder_session_id", "expires_at_utc", "revoked_at_utc")),
    _Entity("cards", "cards", d.Card, ("card_id",),
            ("study_id", "hypothesis_id", "card_rev", "state", "workspace_ref", "payload_blob_ref")),
    _Entity("experiments", "experiments", d.Experiment, ("experiment_id",),
            ("study_id", "card_id", "arm_name", "control_exp_id", "protocol_rev", "inferential_tier", "wave_id")),
    _Entity("attempts", "attempts", d.Attempt, ("attempt_id",),
            ("experiment_id", "study_id", "attempt_no", "attempt_kind", "parent_attempt_id", "source_digest",
             "applied_config_digest", "provenance_level", "execution_outcome", "measurement_validity",
             "implementation_status", "scientific_verdict"),
            (("execution_outcome", "state"), ("implementation_status", "implementation_assessment"),
             ("scientific_verdict", "scientific_assessment"))),
    _Entity("stages", "stage_runs", d.StageRun, ("attempt_id", "stage_id", "run_no"),
            ("role", "cache_key", "reused_from_attempt", "invocation_key", "state",
             "output_manifest_ref", "checkpoint_ref")),
    _Entity("obligations", "obligations", d.Obligation, ("obligation_id",),
            ("namespace_id", "study_id", "kind", "priority_class", "state", "claim_rev", "acceptance_mode",
             "blocks_transition", "coalesce_key"), (("acceptance_mode", "acceptance"),)),
    _Entity("guards", "authoritative_guards", d.Guard, ("guard_id",),
            ("namespace_id", "domain_id", "scope_key", "guard_kind", "fingerprint", "strikes", "active")),
)
_ENTITY_BY_NAME = {entity.name: entity for entity in _ENTITIES}
_COMPUTE_EFFECTS = ("place_stage", "launch_stage", "cancel_stage", "release_stage", "collect_outputs")
_OCCUPIED_ATTEMPTS = frozenset({d.AttemptState.STARTING, d.AttemptState.RUNNING,
                               d.AttemptState.EXITED, d.AttemptState.UNKNOWN})
_PRELAUNCH_STAGES = frozenset({d.StageState.READY, d.StageState.WAITING, d.StageState.QUEUED, d.StageState.BLOCKED})


def _project_columns(row: d.FrozenDTO) -> dict[str, object]:
    if isinstance(row, d.DriverLease):
        return {"expires_at_utc": _utc_text(row.expires_at_utc), "revoked_at_utc": _utc_text(row.revoked_at_utc)}
    if isinstance(row, d.Card):
        return {"depends_on_json": _wire(row.depends_on)}
    if isinstance(row, d.Experiment):
        return {
            "eval_contract_id": row.eval_contract.eval_contract_id,
            "eval_closure_sha256": row.eval_contract.closure_sha256,
        }
    if isinstance(row, d.Attempt):
        return {"isolation_attest_json": _wire(row.isolation_attestation), "metrics_json": _wire(row.metrics)}
    if isinstance(row, d.StageRun):
        return {
            "execution_fence": row.execution_fence.execution_fence if row.execution_fence else None,
            "native_handle_json": _wire(row.native_handle) if row.native_handle else None,
            "started_at_utc": _utc_text(row.started_at_utc),
            "finished_at_utc": _utc_text(row.finished_at_utc),
        }
    if isinstance(row, d.Obligation):
        return {"input_digest": row.envelope.input_digest, "context_json": _wire(row.envelope.context),
                "output_schema_ref": row.envelope.output_schema_ref,
                "holder_principal": row.claim.holder_principal if row.claim else None,
                "lease_expires_utc": _utc_text(row.claim.expires_at_utc) if row.claim else None,
                "receipt_json": _wire(row.receipt) if row.receipt else None}
    if isinstance(row, d.Guard):
        return {"active": int(row.active), "evidence_refs_json": _wire(row.evidence_refs)}
    return {}


def _insert(sql: SQL, table: str, values: Mapping[str, object], suffix: str = "") -> None:
    placeholders = ", ".join("?" for _ in values)
    arguments = tuple(value.value if isinstance(value, StrEnum) else value for value in values.values())
    sql.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({placeholders}) {suffix}", arguments)


def _append_event(sql: SQL, event: d.AuthorityEvent, now: datetime) -> int:
    timestamp = (event.created_at_utc or now).astimezone(timezone.utc)
    record = replace(event, seq=0, created_at_utc=timestamp)
    # Both writers hold the store-wide write fence. A rolled-back commit must
    # roll back its sequence allocation too, including on PostgreSQL.
    fact = event.payload.get("fact_ref")
    public = record.visibility_class == "normal"
    row = sql.execute(
        "INSERT INTO journal_events (seq, event_id, namespace_id, study_id, event_type, schema_version, "
        "authority_class, actor_principal, protocol_rev, payload_json, fact_ref, visibility_class, "
        "created_at_utc, record_json, public_seq) "
        "VALUES ((SELECT COALESCE(MAX(seq), 0) + 1 FROM journal_events), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "CASE WHEN ? THEN (SELECT COALESCE(MAX(public_seq), 0) + 1 FROM journal_events "
        "WHERE namespace_id = ?) END) "
        "RETURNING seq",
        (record.event_id, record.namespace_id, record.study_id, record.event_type, record.schema_version,
         record.authority_class, record.actor_principal, record.protocol_rev, _wire(record.payload),
         fact if isinstance(fact, str) and fact else None, record.visibility_class,
         _utc_text(timestamp), _record(record), public, record.namespace_id),
    ).fetchone()
    if row is None:
        raise ProtocolError(E.EXECUTION_UNKNOWN, "The authority journal did not return an event sequence")
    return row[0]


def _events(rows: list[tuple[Any, ...]]) -> tuple[d.AuthorityEvent, ...]:
    return tuple(replace(_read_record(d.AuthorityEvent, payload), seq=seq) for seq, payload in rows)


def _authenticated(access: d.AccessContext) -> None:
    if not access.principal_id or not access.namespace_id:
        raise ProtocolError(E.UNAUTHENTICATED, "An authenticated principal is required")


def _require_incarnation(current: str, presented: str) -> None:
    if not presented or current != presented:
        raise ProtocolError(E.EXECUTION_UNKNOWN, "Authority capability belongs to a prior store incarnation")


def _event_cursor(cursor: d.Cursor | None) -> int:
    if cursor is None:
        return 0
    if type(cursor.seq) is not int or not 0 <= cursor.seq < 2**63:
        raise ProtocolError(E.INVALID_REQUEST, "Invalid authority event cursor")
    return cursor.seq


def _health(sql: SQL, schema: int) -> d.StoreHealth:
    require_schema(sql, schema)
    incarnation = get_meta(sql, "store_incarnation_id")
    required = get_meta(sql, "reconciliation_required")
    if not incarnation or required not in {"0", "1"} or get_meta(sql, "backup_only") == "1":
        raise ProtocolError(E.EXECUTION_UNKNOWN, "Authority identity is unavailable")
    return d.StoreHealth(incarnation, reconciliation_required=required == "1", details={"schema_version": schema})


@dataclass(frozen=True, slots=True)
class _ReservationChange:
    invocation_key: str
    receipt: d.ReservationReceipt
    state: str


class _AuthorityView:
    def __init__(
        self, sql: SQL, namespace: str, health: d.StoreHealth, now: datetime,
        reservation_lookup: Callable[[d.ReservationRef], d.ReservationReceipt | None] | None = None,
    ) -> None:
        self.sql = sql
        self.namespace = namespace
        self.health = health
        self.now = now
        self.reservation_lookup = reservation_lookup
        self.reservations: list[_ReservationChange] = []
        self.releases: list[d.ReleaseProof] = []

    def _check_namespace(self, namespace: str) -> None:
        if namespace != self.namespace:
            raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Authority scope differs from the requested namespace")

    def _check_parent(self, table: str, key: str, identity: str | None, column: str, expected: str) -> None:
        if identity is None:
            return
        row = self.sql.execute(f"SELECT {column} FROM {table} WHERE {key} = ?", (identity,)).fetchone()
        if row is None or row[0] != expected:
            raise ProtocolError(E.INVALID_REQUEST, "An authority reference is unavailable in this scope")

    def _check_study(self, study_id: str | None) -> None:
        self._check_parent("studies", "study_id", study_id, "namespace_id", self.namespace)

    def cursor(self, *, public: bool = False, through: int | None = None) -> d.Cursor:
        column = "public_seq" if public else "seq"
        cutoff = "" if through is None else " AND seq <= ?"
        parameters = (self.namespace,) if through is None else (self.namespace, through)
        row = self.sql.execute(
            f"SELECT COALESCE(MAX({column}), 0) FROM journal_events WHERE namespace_id = ?{cutoff}", parameters,
        ).fetchone()
        if row is None:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "The authority journal did not return its high-water mark")
        return d.Cursor(row[0])

    def get_snapshot(self, query: d.AuthorityQuery, *, public: bool = False) -> d.AuthoritySnapshot:
        self._check_namespace(query.namespace_id)
        scope = query.study_id
        updates: dict[str, tuple[d.FrozenDTO, ...]] = {}
        for entity in _ENTITIES:
            table = entity.table
            if entity.name == "stages":
                source = (f"{table} r JOIN attempts a ON a.attempt_id = r.attempt_id "
                          "JOIN studies s ON s.study_id = a.study_id")
                domain, study_column = "s.namespace_id", "a.study_id"
            elif "namespace_id" not in entity.columns:
                source = f"{table} r JOIN studies s ON s.study_id = r.study_id"
                domain, study_column = "s.namespace_id", "r.study_id"
            else:
                source, domain, study_column = f"{table} r", "r.namespace_id", "r.study_id"
            where, parameters = f"{domain} = ?", (self.namespace,)
            if scope is not None and entity.name != "guards":
                where += f" AND {study_column} = ?"
                parameters += (scope,)
            if query.obligation_id is not None and entity.name == "obligations":
                where += " AND r.obligation_id = ?"
                parameters += (query.obligation_id,)
            order = ", ".join("r." + key for key in entity.key)
            rows = self.sql.execute(f"SELECT r.record_json FROM {source} WHERE {where} ORDER BY {order}", parameters)
            updates[entity.name] = tuple(_read_record(entity.model, payload) for (payload,) in rows.fetchall())
        for name in ("problems", "occurrences"):
            rows = self._problem_rows(name)
            updates[name] = tuple(
                row for _, row in sorted(rows.items())
                if scope is None or isinstance(row, d.Problem) or row.study_id == scope
            )
        where, parameters = "namespace_id = ?", (self.namespace,)
        if scope is not None:
            where += " AND study_id = ?"
            parameters += (scope,)
        where += " AND visibility_class = 'normal'"
        facts = self.sql.execute(
            f"SELECT DISTINCT study_id, fact_ref FROM journal_events WHERE {where} "
            "AND fact_ref IS NOT NULL ORDER BY fact_ref",
            parameters,
        ).fetchall()
        scoped_facts: dict[str, list[str]] = {}
        for study_id, ref in facts:
            if study_id is not None:
                scoped_facts.setdefault(study_id, []).append(ref)
        return d.AuthoritySnapshot(
            namespace_id=self.namespace, cursor=self.cursor(public=public),
            store_incarnation_id=self.health.store_incarnation_id,
            reconciliation_required=self.health.reconciliation_required,
            fact_refs=tuple(sorted({ref for _, ref in facts})),
            study_fact_refs={key: tuple(refs) for key, refs in scoped_facts.items()}, **updates,
        )

    def get_receipt(self, key: d.CommandKey) -> d.CommandReceipt | None:
        result = self.sql.execute(
            "SELECT namespace_id, record_json FROM command_receipts "
            "WHERE principal_id = ? AND scope_id = ? AND command_id = ?",
            (key.principal_id, key.scope_id, key.command_id),
        ).fetchone()
        if result is None:
            return None
        self._check_namespace(result[0])
        return _read_record(d.CommandReceipt, result[1])

    def _problem_rows(self, name: str) -> dict[str, d.Problem | d.ProblemOccurrence]:
        row = self.sql.execute(
            f"SELECT {name}_json FROM namespaces WHERE namespace_id = ?", (self.namespace,),
        ).fetchone()
        records = _read_record(dict, row[0]) if row is not None else {}
        model = d.Problem if name == "problems" else d.ProblemOccurrence
        if any(not isinstance(record, model) for record in records.values()):
            raise ProtocolError(E.EXECUTION_UNKNOWN, f"The stored authority {name} has unexpected record types")
        return records

    def _save_problems(self, changes: d.AuthorityChanges) -> None:
        for name, values, identity in (
            ("problems", changes.problems, "problem_id"), ("occurrences", changes.occurrences, "occurrence_id"),
        ):
            if not values:
                continue
            existing = self._problem_rows(name)
            for row in values:
                self._check_namespace(row.namespace_id)
                if isinstance(row, d.ProblemOccurrence):
                    self._check_study(row.study_id)
                existing[getattr(row, identity)] = row
            self.sql.execute(f"UPDATE namespaces SET {name}_json = ? WHERE namespace_id = ?",
                             (_record(existing), self.namespace))

    def _save_entity(self, entity: _Entity, row: d.FrozenDTO) -> None:
        aliases = dict(entity.aliases)
        values = {column: getattr(row, aliases.get(column, column)) for column in (*entity.key, *entity.columns)}
        values.update(_project_columns(row), record_json=_record(row))
        self._validate_entity(row)
        keys = tuple(values[key] for key in entity.key)
        where = " AND ".join(f"{key} = ?" for key in entity.key)
        old = self.sql.execute(f"SELECT record_json FROM {entity.table} WHERE {where}", keys).fetchone()
        if old is not None:
            self._validate_replacement(row, _read_record(entity.model, old[0]))
        if entity.table in KIND_REGISTRIES:
            column, registry = KIND_REGISTRIES[entity.table]
            _insert(self.sql, registry, {"kind_id": values[column]}, "ON CONFLICT (kind_id) DO NOTHING")
        stamp = _utc_text(self.now)
        if entity.name == "drivers":
            values["acquired_at_utc"] = stamp
        elif entity.name != "stages":
            values["created_at_utc"] = stamp
        if entity.name in {"studies", "cards", "attempts", "obligations"}:
            values["updated_at_utc"] = stamp
        immutable = {*entity.key, "created_at_utc", "acquired_at_utc"}
        assignments = ", ".join(f"{column} = excluded.{column}" for column in values if column not in immutable)
        _insert(self.sql, entity.table, values, f"ON CONFLICT ({', '.join(entity.key)}) DO UPDATE SET {assignments}")

    def _validate_entity(self, row: d.FrozenDTO) -> None:
        if isinstance(row, (d.Study, d.Obligation, d.Guard)):
            self._check_namespace(row.namespace_id)
        if isinstance(row, d.Study):
            self._check_parent("campaigns", "campaign_id", row.campaign_id, "namespace_id", self.namespace)
        elif isinstance(row, d.StageRun):
            self._check_attempt(row.attempt_id, "Stage")
            if row.reused_from_attempt is not None:
                self._check_attempt(row.reused_from_attempt, "Producer")
        elif not isinstance(row, d.Guard):
            self._check_study(row.study_id)
        if isinstance(row, d.Experiment):
            self._check_parent("cards", "card_id", row.card_id, "study_id", row.study_id)
            self._check_parent("experiments", "experiment_id", row.control_exp_id, "study_id", row.study_id)
        if isinstance(row, d.Attempt):
            self._check_parent("experiments", "experiment_id", row.experiment_id, "study_id", row.study_id)
            self._check_parent("attempts", "attempt_id", row.parent_attempt_id, "study_id", row.study_id)
        if isinstance(row, d.Obligation) and row.claim is not None and (
            row.claim.claim_rev != row.claim_rev or row.claim.obligation_id != row.obligation_id
        ):
            raise ProtocolError(E.STALE_CLAIM_REV, "The claim does not bind this obligation revision")

    def _check_attempt(self, attempt_id: str, role: str) -> None:
        """Check that the stage or reuse producer belongs to this namespace."""
        row = self.sql.execute("SELECT study_id FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
        if row is None:
            raise ProtocolError(E.INVALID_REQUEST, f"{role} attempt is unavailable in this scope")
        self._check_study(row[0])

    @staticmethod
    def _validate_replacement(row: d.FrozenDTO, old: d.FrozenDTO) -> None:
        for name in ("namespace_id", "study_id", "attempt_id", "experiment_id", "invocation_key"):
            if getattr(old, name, None) != getattr(row, name, None):
                raise ProtocolError(E.INVALID_REQUEST, "Authority entity ownership and identity are immutable")
        if isinstance(old, d.Experiment) and isinstance(row, d.Experiment) and (
            row.protected_binding != old.protected_binding
            or old.disclosed_artifact is not None and row.disclosed_artifact != old.disclosed_artifact
        ):
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "The protected registration or disclosure is immutable")
        if isinstance(old, d.StageRun) and old.execution_fence is not None and (
            not isinstance(row, d.StageRun) or row.execution_fence != old.execution_fence
        ):
            raise ProtocolError(E.EXECUTION_UNKNOWN, "The execution fence is already bound to this invocation")
        for field, error in (
            ("protocol_rev", E.PROTOCOL_REV_CONFLICT),
            ("driver_term", E.STALE_DRIVER_TERM),
            ("claim_rev", E.STALE_CLAIM_REV),
        ):
            if getattr(row, field, 0) < getattr(old, field, 0):
                raise ProtocolError(error, "An authority fence cannot move backwards")

    def reserve_resources(
        self, invocation_key: str, receipt: d.ReservationReceipt, *, active: bool = False,
    ) -> None:
        """Queue allocator custody for this transaction, bound to its stage grant."""
        self.reservations.append(_ReservationChange(invocation_key, receipt, "ACTIVE" if active else "RESERVED"))

    def release_resources(self, proof: d.ReleaseProof) -> None:
        self.releases.append(proof)

    def _stage(self, invocation_key: str) -> d.StageRun:
        row = self.sql.execute(
            "SELECT r.record_json FROM stage_runs r JOIN attempts a ON a.attempt_id = r.attempt_id "
            "JOIN studies s ON s.study_id = a.study_id WHERE s.namespace_id = ? AND r.invocation_key = ?",
            (self.namespace, invocation_key),
        ).fetchone()
        if row is None:
            raise ProtocolError(E.INVALID_REQUEST, "Stage is unavailable in this scope")
        return _read_record(d.StageRun, row[0])

    def _reserve(self, change: _ReservationChange) -> None:
        if self.health.reconciliation_required:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "Restore reconciliation is required before reserving resources")
        stage = self._stage(change.invocation_key)
        receipt = change.receipt
        fence = stage.execution_fence
        if fence is None or stage.reservation_ref != receipt.ref or stage.state not in leases.OCCUPIED_STAGES:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "Resource custody requires a matching fenced stage")
        _require_incarnation(self.health.store_incarnation_id, fence.store_incarnation_id)
        resources = tuple(sorted(set(receipt.plan.resource_ids)))
        if (not receipt.ref.reservation_id or not receipt.plan.pool.pool_id or "" in resources
                or len(resources) != len(receipt.plan.resource_ids)):
            raise ProtocolError(E.INVALID_REQUEST, "Resource reservation requires a stable allocation identity")
        if stage.spec is not None and stage.spec.resources != receipt.plan.request:
            raise ProtocolError(E.INVALID_REQUEST, "Resource reservation differs from the frozen stage request")
        identity = receipt.ref.reservation_id
        existing = self.sql.execute(
            "SELECT pool_id, resource_id, invocation_key, execution_fence, state FROM resource_reservations "
            "WHERE reservation_ref = ? ORDER BY resource_id", (identity,),
        ).fetchall()
        desired = [
            (receipt.plan.pool.pool_id, resource, stage.invocation_key, fence.execution_fence) for resource in resources
        ]
        if existing:
            if [tuple(row[:4]) for row in existing] != desired or any(
                row[4] in {"RELEASED", "UNKNOWN_HELD"} for row in existing
            ):
                raise ProtocolError(E.RESOURCE_BUSY, "The reservation identity is already bound")
            if change.state == "ACTIVE":
                self.sql.execute(
                    "UPDATE resource_reservations SET state = 'ACTIVE' WHERE reservation_ref = ?", (identity,),
                )
            return
        for pool, resource, invocation, counter in desired:
            conflict = self.sql.execute(
                "SELECT 1 FROM resource_reservations WHERE pool_id = ? AND resource_id = ? AND state <> 'RELEASED'",
                (pool, resource),
            ).fetchone()
            if conflict is not None:
                raise ProtocolError(E.RESOURCE_BUSY, "A reserved resource is still occupied")
            _insert(self.sql, "resource_reservations", {
                "reservation_id": d.content_digest((identity, resource)), "reservation_ref": identity, "pool_id": pool,
                "resource_id": resource, "invocation_key": invocation, "execution_fence": counter,
                "state": change.state, "granted_at_utc": _utc_text(self.now),
            })

    def _release(self, proof: d.ReleaseProof) -> None:
        stage = self._stage(proof.invocation_key)
        leases.require_release_proof(stage, proof, self.health.store_incarnation_id)
        if not stage.termination_confirmed:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "Resource release requires committed termination evidence")
        _release_rows(self.sql, proof, self.now)

    def _check_incarnation_effects(self, plan: d.CommitPlan) -> None:
        if self.health.reconciliation_required and any(item.kind in _COMPUTE_EFFECTS for item in plan.outbox):
            raise ProtocolError(
                E.EXECUTION_UNKNOWN, "Restore reconciliation is required before changing execution custody",
            )
        for stage in plan.changes.stages:
            if stage.execution_fence is not None:
                _require_incarnation(self.health.store_incarnation_id, stage.execution_fence.store_incarnation_id)
        for obligation in plan.changes.obligations:
            claim = obligation.claim
            if claim is not None and claim.store_incarnation_id != self.health.store_incarnation_id:
                raise ProtocolError(E.STALE_CLAIM_REV, "The obligation claim belongs to a prior store incarnation")

    def _apply_outbox_custody(self, items: tuple[d.OutboxItem, ...]) -> None:
        for item in items:
            grant = item.payload.get("grant")
            if item.kind == "launch_stage":
                if not isinstance(grant, d.ExecutionGrant) or grant.invocation_key != item.subject_id:
                    raise ProtocolError(E.EXECUTION_UNKNOWN, "Launch custody requires a matching execution grant")
                _require_incarnation(self.health.store_incarnation_id, grant.fence.store_incarnation_id)
                stage = self._stage(grant.invocation_key)
                if (stage.execution_fence != grant.fence or stage.spec != grant.stage
                        or stage.reservation_ref != grant.reservation or stage.boundary != grant.boundary):
                    raise ProtocolError(E.EXECUTION_UNKNOWN, "The launch grant differs from its stored stage")
                if self.reservation_lookup is None:
                    continue
                receipt = self.reservation_lookup(grant.reservation)
                if receipt is None or receipt.ref != grant.reservation:
                    raise ProtocolError(E.EXECUTION_UNKNOWN, "The allocator's reservation receipt is unavailable")
                self._reserve(_ReservationChange(grant.invocation_key, receipt, "RESERVED"))
            proof = item.payload.get("proof")
            if item.kind == "release_stage" and isinstance(proof, d.ReleaseProof):
                self._release(proof)

    def commit(self, plan: d.CommitPlan) -> d.CommitReceipt:
        cursor = self.cursor()
        public = self.cursor(public=True)
        receipt = plan.receipt
        existing = self.get_receipt(receipt.key) if receipt is not None else None
        if existing is not None:
            if existing.request_digest != receipt.request_digest:
                raise ProtocolError(E.IDEMPOTENCY_PAYLOAD_MISMATCH, "The command key already binds different arguments")
            saved_public = self.cursor(public=True, through=existing.committed_seq)
            return d.CommitReceipt(replace(existing, committed_seq=saved_public.seq), public, replayed=True)
        if plan.replayed:
            raise ProtocolError(E.INVALID_REQUEST, "A replay requires a previously committed receipt")
        changed = any(getattr(plan.changes, field.name) for field in fields(d.AuthorityChanges))
        if not (receipt or plan.events or plan.outbox or changed or self.reservations or self.releases):
            return d.CommitReceipt(None, public)
        if any(event.visibility_class != "normal" for event in plan.events) and (
            receipt or changed or plan.outbox or self.reservations or self.releases
        ):
            raise ProtocolError(E.INVALID_REQUEST, "Private events cannot mutate public authority projections")
        self._check_incarnation_effects(plan)
        _insert(self.sql, "namespaces", {"namespace_id": self.namespace, "policy_ref": "",
                                        "created_at_utc": _utc_text(self.now)}, "ON CONFLICT (namespace_id) DO NOTHING")
        for entity in _ENTITIES:
            for row in _dependency_order(entity, getattr(plan.changes, entity.name)):
                self._save_entity(entity, row)
        self._save_problems(plan.changes)
        for change in self.reservations:
            self._reserve(change)
        for proof in self.releases:
            self._release(proof)
        self._apply_outbox_custody(plan.outbox)
        for event in plan.events:
            self._check_namespace(event.namespace_id)
            self._check_study(event.study_id)
            cursor = d.Cursor(_append_event(self.sql, event, self.now))
        for item in plan.outbox:
            self._save_outbox(item, cursor.seq)
        if receipt is not None:
            receipt = replace(receipt, committed_seq=cursor.seq)
            _insert(self.sql, "command_receipts", {
                "principal_id": receipt.key.principal_id, "scope_id": receipt.key.scope_id,
                "command_id": receipt.key.command_id, "namespace_id": self.namespace,
                "request_digest": receipt.request_digest, "http_status": receipt.http_status,
                "response_json": _wire(receipt.response), "record_json": _record(receipt),
                "committed_seq": cursor.seq, "created_at_utc": _utc_text(self.now),
            })
        public = self.cursor(public=True)
        return d.CommitReceipt(replace(receipt, committed_seq=public.seq) if receipt else None, public)

    def _save_outbox(self, item: d.OutboxItem, seq: int) -> None:
        """Persist a scoped effect with its journal position and incarnation."""
        self._check_namespace(item.namespace_id)
        self._check_study(item.study_id)
        _insert(self.sql, "outbox", {
            "action_id": item.key.action_id, "namespace_id": item.namespace_id, "study_id": item.study_id,
            "kind": item.kind, "subject_id": item.subject_id, "payload_json": _wire(item.payload),
            "record_json": _record(item), "committed_seq": seq,
            "store_incarnation_id": self.health.store_incarnation_id, "created_at_utc": _utc_text(self.now),
        })


def _dependency_order(entity: _Entity, rows: tuple[d.FrozenDTO, ...]) -> tuple[d.FrozenDTO, ...]:
    if not rows:
        return rows
    indexed = {tuple(getattr(row, key) for key in entity.key): row for row in rows}
    if len(indexed) != len(rows):
        raise ProtocolError(E.INVALID_REQUEST, "An authority change contains a duplicate entity identity")
    relation = {"attempts": "parent_attempt_id", "experiments": "control_exp_id"}.get(entity.name)
    if relation is None:
        return rows
    graph = TopologicalSorter()
    for key, row in indexed.items():
        parent = (getattr(row, relation),)
        graph.add(key, *((parent,) if parent in indexed else ()))
    try:
        return tuple(indexed[key] for key in graph.static_order())
    except CycleError as error:
        raise ProtocolError(E.INVALID_REQUEST, "An authority change contains a cyclic relationship") from error


def _release_rows(sql: SQL, proof: d.ReleaseProof, now: datetime) -> None:
    sql.execute(
        "UPDATE resource_reservations SET state = 'RELEASED', released_at_utc = ?, release_proof_json = ? "
        "WHERE invocation_key = ? AND execution_fence = ? AND state <> 'RELEASED'",
        (_utc_text(now), _wire(proof), proof.invocation_key, proof.fence.execution_fence),
    )


@dataclass(frozen=True, slots=True)
class DisclosureWatermark:
    """Current consumption obtained from an independent, durable vault."""

    waves_consumed: int
    lockbox_consumed: int
    evidence_ref: str


@dataclass(frozen=True, slots=True)
class VaultReadback:
    """Spend readback from a vault that has fenced the superseded incarnation."""

    store_incarnation_id: str
    releases: Mapping[str, DisclosureWatermark]
    ledger_evidence_ref: str


@dataclass(frozen=True, slots=True)
class ExecutionReadback:
    """Complete inventory taken after fencing the prior incarnation against new launches."""

    store_incarnation_id: str
    inventory_evidence_ref: str
    occupied_invocations: tuple[str, ...] = ()
    release_proofs: tuple[d.ReleaseProof, ...] = ()
    executed_invocations: tuple[str, ...] = ()
    device_hours_by_invocation: Mapping[str, float] = dataclass_field(default_factory=dict)


class _SQLAuthorityStore:
    _dialect: str
    _clock: Callable[[], datetime] | None
    _reservation_lookup: Callable[[d.ReservationRef], d.ReservationReceipt | None] | None

    def _transaction(
        self, *, write: bool, migration: bool = False, dry_run: bool = False,
    ) -> AbstractContextManager[SQL]:
        raise NotImplementedError

    def _run(self, operation: Callable[[SQL], _T], *, write: bool = False) -> _T:
        with self._transaction(write=write) as sql:
            return operation(sql)

    def _now(self, sql: SQL) -> datetime:
        return (self._clock or _utc_now)().astimezone(timezone.utc)

    def _current_health(self, sql: SQL) -> d.StoreHealth:
        return _health(sql, len(migrations_for(self._dialect)))

    def migrate(self, *, dry_run: bool = False, migrations: tuple[Migration, ...] | None = None) -> tuple[int, ...]:
        """Validate or apply a schema migration under the backend's exclusive migration lock."""
        planned = migrations if migrations is not None else migrations_for(self._dialect)
        with self._transaction(write=True, migration=True, dry_run=dry_run) as sql:
            return run_migrations(sql, planned, self._now(sql))

    def capabilities(self) -> dict[str, bool]:
        return {"serializable": True, "atomic_outbox": True, "journal_export": True}

    def health(self) -> d.StoreHealth:
        try:
            return self._run(self._current_health)
        except Exception as error:  # noqa: BLE001 — Health reports backend outages without granting authority.
            return d.StoreHealth("", healthy=False, reconciliation_required=True,
                                 details={"failure_type": type(error).__name__})

    def transact(
        self, scopes: d.LockScope, apply: Callable[[AuthorityView, d.AuthorityTime], d.CommitPlan],
    ) -> d.CommitReceipt:
        """Evaluate a side-effect-free callback against fenced, serialized authority rows."""
        if not scopes.namespace_id:
            raise ProtocolError(E.INVALID_REQUEST, "An authority transaction requires a namespace")

        def operation(sql: SQL) -> d.CommitReceipt:
            health = self._current_health(sql)
            now = self._now(sql)
            view = _AuthorityView(sql, scopes.namespace_id, health, now, self._reservation_lookup)
            plan = apply(view, d.AuthorityTime(now, health.store_incarnation_id))
            return view.commit(plan)

        return self._run(operation, write=True)

    def snapshot(self, query: d.AuthorityQuery, access: d.AccessContext) -> d.AuthoritySnapshot:
        _authenticated(access)

        def operation(sql: SQL) -> d.AuthoritySnapshot:
            view = _AuthorityView(sql, access.namespace_id, self._current_health(sql), self._now(sql))
            return view.get_snapshot(query, public=True)

        return self._run(operation)

    def authority_time(self) -> d.AuthorityTime:
        return self._run(lambda sql: d.AuthorityTime(self._now(sql), self._current_health(sql).store_incarnation_id))

    def legacy_public_positions(self, namespace: str) -> tuple[int, ...]:
        """Return the raw positions needed to migrate a previously persisted feed checkpoint."""
        return self._run(lambda sql: tuple(row[0] for row in sql.execute(
            "SELECT seq FROM journal_events WHERE namespace_id = ? AND public_seq IS NOT NULL ORDER BY seq",
            (namespace,),
        ).fetchall()))

    def events(self, cursor: d.Cursor | None, limit: int, access: d.AccessContext) -> d.EventPage:
        _authenticated(access)
        if limit < 1 or limit >= 2**63 - 1:
            raise ProtocolError(E.INVALID_REQUEST, "Invalid authority event page")
        after = _event_cursor(cursor)

        def operation(sql: SQL) -> d.EventPage:
            self._current_health(sql)
            rows = sql.execute(
                "SELECT public_seq, record_json FROM journal_events WHERE namespace_id = ? "
                "AND public_seq > ? ORDER BY public_seq LIMIT ?", (access.namespace_id, after, limit + 1),
            ).fetchall()
            next_cursor = d.Cursor(rows[limit - 1][0]) if len(rows) > limit else None
            return d.EventPage(_events(rows[:limit]), next_cursor)

        return self._run(operation)

    def export_events_jsonl(
        self, destination: str | os.PathLike[str], access: d.AccessContext | None = None, *,
        after: d.Cursor | None = None, expected_incarnation: str | None = None,
    ) -> int:
        """Export one committed snapshot, starting strictly after the supplied sequence.

        Omit access only for an operator's raw export. Supply the checkpoint's
        incarnation to reject incremental exports across a restore.
        """
        if access is not None:
            _authenticated(access)
        start = _event_cursor(after)
        target = Path(destination).absolute()
        if target.exists() or target.is_symlink():
            raise FileExistsError(target)
        column = "public_seq" if access is not None else "seq"
        filters = " AND namespace_id = ?" if access is not None else ""
        with _temporary_sibling(target) as temporary:
            def export(sql: SQL) -> int:
                health = self._current_health(sql)
                if expected_incarnation is not None:
                    _require_incarnation(health.store_incarnation_id, expected_incarnation)
                last_seq, count = start, 0
                with temporary.open("wb") as stream:
                    while True:
                        arguments = (last_seq,) if access is None else (last_seq, access.namespace_id)
                        rows = sql.execute(
                            f"SELECT {column}, record_json FROM journal_events WHERE {column} > ?{filters} "
                            f"ORDER BY {column} LIMIT 1000",
                            arguments,
                        ).fetchall()
                        if not rows:
                            break
                        for event in _events(rows):
                            stream.write(d.canonical_json(event) + b"\n")
                        last_seq = rows[-1][0]
                        count += len(rows)
                return count

            count = self._run(export)
            _publish_file(temporary, target)
            return count

    def pending_outbox(
        self, access: d.AccessContext, *, expected_incarnation: str, limit: int = 100,
    ) -> tuple[d.OutboxItem, ...]:
        self._outbox_access(access)
        if not 1 <= limit < 2**63:
            raise ProtocolError(E.INVALID_REQUEST, "Invalid outbox page size")

        def operation(sql: SQL) -> tuple[d.OutboxItem, ...]:
            health = self._current_health(sql)
            _require_incarnation(health.store_incarnation_id, expected_incarnation)
            if health.reconciliation_required:
                return ()
            rows = sql.execute(
                "SELECT record_json FROM outbox WHERE namespace_id = ? "
                "AND delivered_at_utc IS NULL AND quarantined_at_utc IS NULL "
                "ORDER BY committed_seq, action_id LIMIT ?", (access.namespace_id, limit),
            ).fetchall()
            return tuple(_read_record(d.OutboxItem, payload) for (payload,) in rows)

        return self._run(operation)

    def acknowledge_outbox(
        self, access: d.AccessContext, key: d.ActionKey, *, expected_incarnation: str,
    ) -> bool:
        """Record a delivery after the consumer applied the idempotent effect."""
        self._outbox_access(access)

        def operation(sql: SQL) -> bool:
            health = self._current_health(sql)
            _require_incarnation(health.store_incarnation_id, expected_incarnation)
            if health.reconciliation_required:
                raise ProtocolError(E.EXECUTION_UNKNOWN, "Outbox delivery is held for restore reconciliation")
            row = sql.execute(
                "UPDATE outbox SET delivered_at_utc = COALESCE(delivered_at_utc, ?) "
                "WHERE namespace_id = ? AND action_id = ? AND quarantined_at_utc IS NULL RETURNING action_id",
                (_utc_text(self._now(sql)), access.namespace_id, key.action_id),
            ).fetchone()
            return row is not None

        return self._run(operation, write=True)

    @staticmethod
    def _outbox_access(access: d.AccessContext) -> None:
        _authenticated(access)
        if access.role != "owner" and "outbox:deliver" not in access.capabilities:
            raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Outbox delivery requires an authorized consumer")

    def require_disclosure_incarnation(self, expected_incarnation: str) -> None:
        """Fence this store before asking the independent vault to burn a ticket."""
        health = self.health()
        _require_incarnation(health.store_incarnation_id, expected_incarnation)
        if health.reconciliation_required:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "Lockbox and alpha spending are held for restore reconciliation")

    def settle_recovery_cost(
        self, namespace: str, expected_incarnation: str, invocation: str, hours: float, evidence_ref: str,
    ) -> None:
        """Trusted operator readback for an already released but financially unsettled invocation."""
        if type(hours) not in (int, float) or not isfinite(hours) or hours <= 0 or not evidence_ref:
            raise ProtocolError(E.INVALID_REQUEST, "Expected measured positive hours and readback evidence")

        def operation(sql: SQL) -> None:
            health = self._current_health(sql)
            _require_incarnation(health.store_incarnation_id, expected_incarnation)
            view = _AuthorityView(sql, namespace, health, self._now(sql))
            snapshot = view.get_snapshot(d.AuthorityQuery(namespace))
            attempt = next((a for a in snapshot.attempts if invocation in a.pending_cost_invocations), None)
            if not attempt or health.reconciliation_required:
                raise ProtocolError(E.INVALID_REQUEST, "No pending financial reservation for this invocation")
            view._save_entity(_ENTITY_BY_NAME["attempts"], replace(
                attempt, device_hours_spent=attempt.device_hours_spent + hours,
                pending_cost_invocations=tuple(i for i in attempt.pending_cost_invocations if i != invocation),
            ))
            _append_event(sql, d.AuthorityEvent(
                d.content_digest((namespace, expected_incarnation, "cost", invocation)),
                namespace, "authority.cost_reconciled", "authority-recovery",
                {"invocation_key": invocation, "hours": hours, "evidence_ref": evidence_ref},
                study_id=attempt.study_id, protocol_rev=attempt.protocol_rev,
            ), view.now)

        self._run(operation, write=True)

    def reconcile_restore(
        self, expected_incarnation: str,
        read_vault: Callable[[str, tuple[str, ...]], VaultReadback],
        read_execution: Callable[[str, str], ExecutionReadback],
    ) -> None:
        """Reopen only after independently witnessed spend and confirmed old process termination.

        The operator supplies trusted vault and runner readbacks. The runner must
        cover all occupancy from the superseded incarnation, including launches
        missing from the backup. Unknown or still-active custody holds the fence.
        """
        def operation(sql: SQL) -> None:
            health = self._current_health(sql)
            _require_incarnation(health.store_incarnation_id, expected_incarnation)
            if not health.reconciliation_required:
                return
            now = self._now(sql)
            previous = _superseded_incarnation(sql, health)
            vault_evidence_ref = _reconcile_vault(sql, expected_incarnation, read_vault)
            execution = read_execution(expected_incarnation, previous)
            _require_incarnation(expected_incarnation, execution.store_incarnation_id)
            if not execution.inventory_evidence_ref or execution.occupied_invocations:
                raise ProtocolError(E.EXECUTION_UNKNOWN, "Prior execution custody remains occupied or unverified")
            _reconcile_execution(sql, health, now, execution, vault_evidence_ref)
            set_meta(sql, "vault_reconciliation_evidence_ref", vault_evidence_ref)
            set_meta(sql, "reconciliation_required", "0")

        self._run(operation, write=True)


def _superseded_incarnation(sql: SQL, health: d.StoreHealth) -> str:
    """Return the identity whose pre-restore custody still requires proof."""
    previous = get_meta(sql, "restored_from_incarnation_id")
    if not previous or previous == health.store_incarnation_id:
        raise ProtocolError(E.EXECUTION_UNKNOWN, "The superseded authority identity is unavailable")
    return previous


def _reconcile_vault(
    sql: SQL, incarnation: str, read_vault: Callable[[str, tuple[str, ...]], VaultReadback],
) -> str:
    """Advance local spend only with independent readback covering every release."""
    releases = sql.execute(
        "SELECT release_id, waves_consumed, lockbox_consumed FROM exposure_releases ORDER BY release_id",
    ).fetchall()
    # Even an empty release set needs an attested vault fence.
    vault = read_vault(incarnation, tuple(row[0] for row in releases))
    _require_incarnation(incarnation, vault.store_incarnation_id)
    if not vault.ledger_evidence_ref:
        raise ProtocolError(E.EXECUTION_UNKNOWN, "The vault did not attest its disclosure ledger")
    for release, waves, lockbox in releases:
        mark = vault.releases.get(release)
        if (mark is None or not mark.evidence_ref or type(mark.waves_consumed) is not int
                or type(mark.lockbox_consumed) is not int or mark.waves_consumed < waves
                or mark.lockbox_consumed < lockbox):
            raise ProtocolError(E.EXECUTION_UNKNOWN, "Vault consumption is incomplete or behind authority")
        sql.execute(
            "UPDATE exposure_releases SET waves_consumed = ?, lockbox_consumed = ?, vault_high_water = ? "
            "WHERE release_id = ?",
            (mark.waves_consumed, mark.lockbox_consumed, mark.evidence_ref, release),
        )
    return vault.ledger_evidence_ref


def _recovery_event(sql: SQL, namespace: str, incarnation: str, now: datetime, kind: str, payload: d.JSONMap) -> int:
    return _append_event(sql, d.AuthorityEvent(
        d.content_digest((namespace, incarnation, kind)), namespace, kind, "authority-recovery", payload,
    ), now)


def _mark_restored(sql: SQL, old_health: d.StoreHealth, now: datetime) -> None:
    """Rotate the store identity and quarantine unresolved execution and disclosure."""
    incarnation = uuid4().hex
    superseded = (
        _superseded_incarnation(sql, old_health) if old_health.reconciliation_required
        else old_health.store_incarnation_id
    )
    if incarnation in {old_health.store_incarnation_id, superseded}:
        raise ProtocolError(E.EXECUTION_UNKNOWN, "Could not allocate a fresh authority incarnation")
    set_meta(sql, "store_incarnation_id", incarnation)
    set_meta(sql, "restored_from_incarnation_id", superseded)
    set_meta(sql, "reconciliation_required", "1")
    sql.execute("UPDATE exposure_tickets SET state = 'OUTCOME_UNKNOWN' WHERE state = 'MINTED'")
    sql.execute("UPDATE resource_reservations SET state = 'UNKNOWN_HELD' WHERE state IN ('RESERVED', 'ACTIVE')")
    placeholders = ", ".join("?" for _ in _COMPUTE_EFFECTS)
    sql.execute(
        f"UPDATE outbox SET quarantined_at_utc = ? WHERE delivered_at_utc IS NULL AND quarantined_at_utc IS NULL "
        f"AND kind IN ({placeholders})", (_utc_text(now), *_COMPUTE_EFFECTS),
    )
    restored = d.StoreHealth(incarnation, reconciliation_required=True)
    for (namespace,) in sql.execute("SELECT namespace_id FROM namespaces ORDER BY namespace_id").fetchall():
        view = _AuthorityView(sql, namespace, restored, now)
        snapshot = view.get_snapshot(d.AuthorityQuery(namespace))
        for driver in snapshot.drivers:
            if driver.revoked_at_utc is None:
                view._save_entity(_ENTITY_BY_NAME["drivers"], replace(driver, revoked_at_utc=now))
        for attempt in snapshot.attempts:
            if attempt.state in _OCCUPIED_ATTEMPTS:
                view._save_entity(_ENTITY_BY_NAME["attempts"], replace(
                    attempt, state=d.AttemptState.UNKNOWN, execution_outcome=d.ExecutionOutcome.UNKNOWN,
                ))
        for before, after in zip(snapshot.stages, leases.mark_restored(snapshot.stages, incarnation), strict=True):
            if before != after:
                view._save_entity(_ENTITY_BY_NAME["stages"], after)
        _recovery_event(sql, namespace, incarnation, now, "authority.restored", {"store_incarnation_id": incarnation})


def _reconcile_execution(
    sql: SQL, health: d.StoreHealth, now: datetime, execution: ExecutionReadback, vault_evidence_ref: str,
) -> None:
    """Resolve restored custody before lifting the store-wide execution fence."""
    proofs = {proof.invocation_key: proof for proof in execution.release_proofs}
    if len(proofs) != len(execution.release_proofs):
        raise ProtocolError(E.INVALID_REQUEST, "Recovery proofs must identify distinct invocations")
    executed = frozenset(execution.executed_invocations)
    costs = dict(execution.device_hours_by_invocation)
    if any(type(v) not in (int, float) or not isfinite(v) or v < 0 for v in costs.values()):
        raise ProtocolError(E.INVALID_REQUEST, "Invalid recovery cost")
    for (namespace,) in sql.execute("SELECT namespace_id FROM namespaces ORDER BY namespace_id").fetchall():
        view = _AuthorityView(sql, namespace, health, now)
        _reconcile_namespace(view, proofs, executed, execution.inventory_evidence_ref, vault_evidence_ref, costs)
    if costs:
        raise ProtocolError(E.INVALID_REQUEST, "Unbound or already settled recovery cost")
    if sql.execute("SELECT 1 FROM resource_reservations WHERE state = 'UNKNOWN_HELD' LIMIT 1").fetchone():
        raise ProtocolError(E.EXECUTION_UNKNOWN, "Restored physical resource custody remains unknown")
    if proofs:
        raise ProtocolError(E.INVALID_REQUEST, "Recovery proof does not match an invocation awaiting reconciliation")


def _reconcile_namespace(
    view: _AuthorityView, proofs: dict[str, d.ReleaseProof], executed: frozenset[str],
    inventory_evidence_ref: str, vault_evidence_ref: str, costs: dict[str, float],
) -> None:
    """Crash previously executed attempts and requeue only unaffected ready stages."""
    snapshot = view.get_snapshot(d.AuthorityQuery(view.namespace))
    uncertain = tuple(stage for stage in snapshot.stages if stage.state == d.StageState.UNKNOWN)
    rolled_back = tuple(
        stage for stage in snapshot.stages if stage.state in _PRELAUNCH_STAGES and stage.invocation_key in executed
    )
    resolved = (*uncertain, *rolled_back)
    crashed = {stage.attempt_id for stage in resolved}
    for attempt in snapshot.attempts:
        if (attempt.attempt_kind == "adopted" and attempt.observed_process
            and attempt.provenance_level == d.ExecutionProvenance.UNMANAGED_ADOPTED
            and not any(stage.attempt_id == attempt.attempt_id for stage in snapshot.stages)):
            continue  # An external observation has no execution grant or allocator custody.
        if attempt.state == d.AttemptState.UNKNOWN and attempt.attempt_id not in crashed:
            stages = [row for row in snapshot.stages if row.attempt_id == attempt.attempt_id]
            passed = {d.StageState.SUCCEEDED, d.StageState.REUSED}
            if (any(row.state == d.StageState.READY for row in stages)
                and any(row.state in passed for row in stages)
                and all(row.state in _PRELAUNCH_STAGES or row.state in passed and (
                    row.state == d.StageState.REUSED or row.termination_confirmed
                ) for row in stages)):
                view._save_entity(_ENTITY_BY_NAME["attempts"], replace(
                    attempt, state=d.AttemptState.READY, execution_outcome=None,
                ))
                continue
            raise ProtocolError(E.EXECUTION_UNKNOWN, "An unknown attempt has no reconcilable stage identity")
    pending = tuple(stage for stage in snapshot.stages if stage.release_pending and stage not in uncertain)
    absent = set()
    for stage in (*uncertain, *pending):
        proof = proofs.pop(stage.invocation_key, None)
        if stage.execution_fence is None:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "A restored invocation has no historical execution fence")
        leases.require_release_proof(stage, proof, stage.execution_fence.store_incarnation_id)
        if proof is None:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "Missing release proof for restored invocation")
        if proof.never_spawned:
            if stage.invocation_key in executed or costs.get(stage.invocation_key):
                raise ProtocolError(E.INVALID_REQUEST, "Contradictory execution evidence")
            absent.add(stage.invocation_key)
        _release_rows(view.sql, proof, view.now)
        if stage.release_pending:
            view._save_entity(_ENTITY_BY_NAME["stages"], replace(stage, release_pending=False))
    for stage in resolved:
        view._save_entity(_ENTITY_BY_NAME["stages"], replace(
            stage, state=d.StageState.CRASHED, termination_confirmed=True, release_pending=False,
        ))
    for attempt in snapshot.attempts:
        if attempt.attempt_id in crashed:
            unknown = list(attempt.pending_cost_invocations)
            spent = attempt.device_hours_spent
            for row in resolved:
                if row.attempt_id != attempt.attempt_id:
                    continue
                cost = costs.pop(row.invocation_key, None)
                if cost:
                    spent += cost
                elif (row.invocation_key not in absent
                      and (row.spec is None or row.spec.resources.accelerator_count > 0)
                      and row.invocation_key not in unknown):
                    unknown.append(row.invocation_key)
            view._save_entity(_ENTITY_BY_NAME["attempts"], replace(
                attempt, state=d.AttemptState.CRASHED, execution_outcome=d.ExecutionOutcome.CRASHED,
                device_hours_spent=spent, pending_cost_invocations=tuple(unknown),
            ))
    current = view.health.store_incarnation_id
    seq = _recovery_event(view.sql, view.namespace, current, view.now, "authority.reconciled", {
        "store_incarnation_id": current,
        "resolved_invocations": tuple(sorted(stage.invocation_key for stage in resolved)),
        "inventory_evidence_ref": inventory_evidence_ref,
        "vault_ledger_evidence_ref": vault_evidence_ref,
    })
    attempts = {attempt.attempt_id: attempt for attempt in snapshot.attempts}
    for stage in snapshot.stages:
        if stage.attempt_id in crashed:
            if stage.state in _PRELAUNCH_STAGES and stage.invocation_key not in executed:
                view._save_entity(_ENTITY_BY_NAME["stages"], replace(stage, state=d.StageState.CANCELLED))
        elif stage.state == d.StageState.READY:
            attempt = attempts[stage.attempt_id]
            key = d.ActionKey(d.content_digest((current, "place_stage", stage.invocation_key)))
            view._save_outbox(d.OutboxItem(key, view.namespace, attempt.study_id, "place_stage", stage.invocation_key, {
                "attempt_id": stage.attempt_id, "stage_id": stage.stage_id, "protocol_rev": attempt.protocol_rev,
            }), seq)


@contextmanager
def _temporary_sibling(destination: Path) -> Iterator[Path]:
    handle, name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(handle)
    temporary = Path(name)
    try:
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _sqlite_lock_errors() -> Iterator[None]:
    """Report a refused SQLite lock as retryable before application work runs."""
    try:
        yield
    except sqlite3.OperationalError as error:
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise ProtocolError(E.RESOURCE_BUSY, "SQLite authority lock is busy", retryable=True) from error
        if code in {sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR}:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "SQLite write confirmation is unavailable; read back the receipt",
                                retryable=True) from error
        raise


def _publish_file(source: Path, destination: Path) -> None:
    """Publish a complete file atomically without replacing an existing destination."""
    from looplab.adapters.artifacts.local_cas import publish_file_exclusive

    fd = os.open(source, os.O_RDWR)
    try:
        os.fsync(fd)
    except OSError as error:
        if error.errno not in {errno.EBADF, errno.EINVAL, errno.EROFS}:
            raise
    finally:
        os.close(fd)
    publish_file_exclusive(source, destination)
    directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class SQLiteAuthorityStore(_SQLAuthorityStore):
    """Durable local authority. Each operation owns an independent connection.

    A read-only reservation lookup binds kernel launch grants to the allocator's
    complete per-resource receipt in the same commit as the stage and outbox.
    """

    _dialect = "sqlite"

    def __init__(
        self, path: str | os.PathLike[str], *, busy_timeout: int = 15000,
        volatile_demo: bool = False, clock: Callable[[], datetime] | None = None,
        reservation_lookup: Callable[[d.ReservationRef], d.ReservationReceipt | None] | None = None,
    ) -> None:
        check_local_filesystem(path, volatile_demo=volatile_demo)
        self.path = Path(path).resolve()
        self._clock = clock
        self._reservation_lookup = reservation_lookup
        self._volatile_demo = volatile_demo
        self._busy_timeout = _validate_busy_timeout(busy_timeout)
        self._write_lock = Lock()
        self._write_epoch = 0
        self._write_listeners: list[Callable[[], None]] = []
        self._snapshot_cache_lock = Lock()
        self._snapshot_cache: dict[tuple[object, str, str | None, str | None], d.AuthoritySnapshot] = {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
        os.close(descriptor)
        self.migrate()
        with closing(self._connect()) as connection, closing(connection.cursor()) as cursor, _sqlite_lock_errors():
            if cursor.execute("PRAGMA journal_mode = WAL").fetchone() != ("wal",):
                raise ProtocolError(E.EXECUTION_UNKNOWN, "SQLite could not enable WAL for authority")
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_journal_facts_normal "
                "ON journal_events(namespace_id, study_id, fact_ref) "
                "WHERE fact_ref IS NOT NULL AND visibility_class = 'normal'"
            )

    def add_write_listener(self, callback: Callable[[], None]) -> None:
        """Register a lightweight callback invoked after every committed write transaction."""
        with self._write_lock:
            if callback not in self._write_listeners:
                self._write_listeners.append(callback)

    def _notify_write_committed(self) -> None:
        with self._write_lock:
            self._write_epoch += 1
            listeners = tuple(self._write_listeners)
        with self._snapshot_cache_lock:
            self._snapshot_cache.clear()
        for callback in listeners:
            try:
                callback()
            except Exception:  # noqa: BLE001 — listener notifications never fail a committed write
                pass

    @staticmethod
    def _stat_sig(target: Path) -> tuple[int, int, int] | None:
        try:
            st = os.stat(target)
        except OSError:
            return None
        return (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))

    def change_token(self) -> tuple[int, tuple[int, int, int] | None, tuple[int, int, int] | None]:
        """Cheap non-opening mutation fingerprint (in-process write epoch + db/wal stat)."""
        with self._write_lock:
            epoch = self._write_epoch
        return (epoch, self._stat_sig(self.path), self._stat_sig(Path(f"{self.path}-wal")))

    def snapshot(self, query: d.AuthorityQuery, access: d.AccessContext) -> d.AuthoritySnapshot:
        _authenticated(access)
        if query.namespace_id != access.namespace_id:
            return super().snapshot(query, access)
        token_before = self.change_token()
        cache_key = (token_before, access.namespace_id, query.study_id, query.obligation_id)
        with self._snapshot_cache_lock:
            cached = self._snapshot_cache.get(cache_key)
        if cached is not None:
            return cached
        built = super().snapshot(query, access)
        token_after = self.change_token()
        if token_after == token_before and not built.reconciliation_required:
            with self._snapshot_cache_lock:
                if len(self._snapshot_cache) >= 8:
                    self._snapshot_cache.clear()
                self._snapshot_cache[cache_key] = built
        return built

    def quick_watermark(self, namespace_id: str) -> dict[str, object]:
        """Lightweight indexed readback (<16 KiB, 0 DTO deserialization) for idle supervisor verification."""
        def operation(sql: SQL) -> dict[str, object]:
            health = self._current_health(sql)
            max_seq_row = sql.execute(
                "SELECT COALESCE(MAX(public_seq), 0) FROM journal_events WHERE namespace_id = ?",
                (namespace_id,),
            ).fetchone()
            pending_row = sql.execute(
                "SELECT EXISTS(SELECT 1 FROM outbox WHERE namespace_id = ? "
                "AND delivered_at_utc IS NULL AND quarantined_at_utc IS NULL LIMIT 1)",
                (namespace_id,),
            ).fetchone()
            return {
                "healthy": health.healthy,
                "store_incarnation_id": health.store_incarnation_id,
                "reconciliation_required": health.reconciliation_required,
                "max_public_seq": int(max_seq_row[0]) if max_seq_row else 0,
                "has_pending_outbox": bool(pending_row[0]) if pending_row else False,
            }

        try:
            return self._run(operation)
        except Exception as error:  # noqa: BLE001 — degrade safely like health()
            return {
                "healthy": False,
                "store_incarnation_id": "",
                "reconciliation_required": True,
                "max_public_seq": 0,
                "has_pending_outbox": False,
                "failure_type": type(error).__name__,
            }

    def count_active_stages(self, namespace_id: str) -> int:
        """Count active/ready stages in OPEN studies without deserializing full AuthoritySnapshot DTOs."""
        def operation(sql: SQL) -> int:
            self._current_health(sql)
            row = sql.execute(
                "SELECT COUNT(*) FROM stage_runs r "
                "JOIN attempts a ON a.attempt_id = r.attempt_id "
                "JOIN studies s ON s.study_id = a.study_id "
                "WHERE s.namespace_id = ? AND s.state = 'OPEN' "
                "AND r.state IN ('RUNNING', 'STARTING', 'GRANTED', 'READY')",
                (namespace_id,),
            ).fetchone()
            return int(row[0]) if row is not None else 0

        return self._run(operation)

    def wal_checkpoint(self, mode: str = "PASSIVE") -> tuple[int, int, int] | None:
        """Run a non-blocking SQLite WAL checkpoint (PASSIVE or TRUNCATE)."""
        norm = mode.strip().upper()
        if norm not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError(f"Unsupported WAL checkpoint mode {mode!r}")
        with suppress(sqlite3.Error, OSError):
            with closing(self._connect()) as conn, closing(conn.cursor()) as cur:
                row = cur.execute(f"PRAGMA wal_checkpoint({norm})").fetchone()
                if row is not None and len(row) == 3:
                    return (int(row[0]), int(row[1]), int(row[2]))
        return None

    def compact_completed_studies(
        self,
        *,
        study_ids: Sequence[str] | None = None,
        older_than_days: float = 0.0,
        archive_dir: str | os.PathLike[str] | None = None,
        dry_run: bool = False,
        vacuum: bool = False,
    ) -> dict[str, object]:
        """Safely archive and compact intermediate RUNNING pulse events of COMPLETED/ABORTED studies."""
        if not isfinite(older_than_days) or older_than_days < 0.0:
            raise ProtocolError(E.INVALID_REQUEST, "older_than_days must be finite and nonnegative")
        resolved_archive = Path(archive_dir).resolve() if archive_dir is not None else (self.path.parent / "archives")
        requested = {str(s).strip() for s in (study_ids or ()) if str(s).strip()}
        now_dt = (self._clock or _utc_now)().astimezone(timezone.utc)
        min_age_s = float(older_than_days) * 86400.0
        size_before = self.path.stat().st_size if self.path.exists() else 0

        def _plan(sql: SQL) -> tuple[list[str], list[str], dict[str, list[tuple[int, str]]], dict[str, list[int]], int, int]:
            self._current_health(sql)
            study_rows = sql.execute(
                "SELECT study_id, state, updated_at_utc FROM studies ORDER BY study_id"
            ).fetchall()
            eligible: list[str] = []
            skipped_open: list[str] = []
            for sid, st_state, updated_raw in study_rows:
                if requested and sid not in requested:
                    continue
                if st_state not in {"COMPLETED", "ABORTED"}:
                    skipped_open.append(str(sid))
                    continue
                if min_age_s > 0.0 and isinstance(updated_raw, str) and updated_raw:
                    with suppress(ValueError):
                        upd_dt = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
                        if (now_dt - upd_dt).total_seconds() < min_age_s:
                            continue
                eligible.append(str(sid))

            events_by_study: dict[str, list[tuple[int, str]]] = {}
            delete_seqs_by_study: dict[str, list[int]] = {}
            receipts_to_delete = 0
            outbox_to_delete = 0
            for sid in eligible:
                ev_rows = sql.execute(
                    "SELECT seq, event_type, fact_ref, record_json FROM journal_events "
                    "WHERE study_id = ? ORDER BY seq",
                    (sid,),
                ).fetchall()
                events_by_study[sid] = [(int(r[0]), str(r[3])) for r in ev_rows]
                seen_first_running: set[str] = set()
                del_seqs: list[int] = []
                for seq_val, ev_type, fact_ref, rec_json in ev_rows:
                    if ev_type != "stage_observed" or fact_ref is not None:
                        continue
                    try:
                        parsed = json.loads(rec_json)
                        payload = parsed.get("value", parsed).get("payload", {})
                        stg = payload.get("stage", {})
                        stg_val = stg.get("value", stg) if isinstance(stg, Mapping) else {}
                        stg_state = stg_val.get("state")
                        inv_key = str(stg_val.get("invocation_key") or "")
                    except (ValueError, TypeError, AttributeError):
                        continue
                    if stg_state == "RUNNING" and inv_key:
                        if inv_key not in seen_first_running:
                            seen_first_running.add(inv_key)
                        else:
                            del_seqs.append(int(seq_val))
                delete_seqs_by_study[sid] = del_seqs
                inv_rows = sql.execute(
                    "SELECT r.invocation_key FROM stage_runs r "
                    "JOIN attempts a ON a.attempt_id = r.attempt_id WHERE a.study_id = ?",
                    (sid,),
                ).fetchall()
                for (inv_k,) in inv_rows:
                    rcpt_cnt = sql.execute(
                        "SELECT COUNT(*) FROM command_receipts "
                        "WHERE scope_id = ? AND command_id LIKE 'supervisor:observe:%'",
                        (inv_k,),
                    ).fetchone()
                    if rcpt_cnt and int(rcpt_cnt[0]) > 1:
                        receipts_to_delete += int(rcpt_cnt[0]) - 1
                ob_cnt = sql.execute(
                    "SELECT COUNT(*) FROM outbox WHERE study_id = ? AND delivered_at_utc IS NOT NULL",
                    (sid,),
                ).fetchone()
                if ob_cnt:
                    outbox_to_delete += int(ob_cnt[0])
            return eligible, skipped_open, events_by_study, delete_seqs_by_study, receipts_to_delete, outbox_to_delete

        (
            eligible_studies,
            skipped_non_terminal,
            events_by_study,
            delete_seqs_by_study,
            est_receipts,
            est_outbox,
        ) = self._run(_plan)

        total_del_events = sum(len(v) for v in delete_seqs_by_study.values())
        archives_written: list[dict[str, object]] = []
        if not dry_run and eligible_studies:
            resolved_archive.mkdir(parents=True, exist_ok=True)
            for sid in eligible_studies:
                ev_list = events_by_study.get(sid, [])
                gz_path = resolved_archive / f"{sid}.events.jsonl.gz"
                sha_path = resolved_archive / f"{sid}.sha256"
                raw_lines = b"".join(
                    d.canonical_json(replace(_read_record(d.AuthorityEvent, payload), seq=seq_no)) + b"\n"
                    for seq_no, payload in ev_list
                )
                compressed = gzip.compress(raw_lines, compresslevel=6, mtime=0)
                expected_sha = sha256(compressed).hexdigest()
                if gz_path.exists():
                    existing_bytes = gz_path.read_bytes()
                    if sha256(existing_bytes).hexdigest() != expected_sha:
                        gz_path = resolved_archive / f"{sid}.{expected_sha[:12]}.events.jsonl.gz"
                        sha_path = resolved_archive / f"{sid}.{expected_sha[:12]}.sha256"
                        gz_path.write_bytes(compressed)
                        sha_path.write_text(f"{expected_sha}  {gz_path.name}\n", encoding="utf-8")
                else:
                    gz_path.write_bytes(compressed)
                    sha_path.write_text(f"{expected_sha}  {gz_path.name}\n", encoding="utf-8")
                # Readback SHA-256 + gunzip content verification before deleting a single DB row!
                readback_bytes = gz_path.read_bytes()
                if sha256(readback_bytes).hexdigest() != expected_sha or gzip.decompress(readback_bytes) != raw_lines:
                    raise ProtocolError(
                        E.EXECUTION_UNKNOWN, f"Archive readback verification failed for study {sid!r}",
                    )
                archives_written.append({
                    "study_id": sid,
                    "archive_path": str(gz_path),
                    "sha256": expected_sha,
                    "events_archived": len(ev_list),
                    "bytes": len(readback_bytes),
                })

            def _apply_compact(sql: SQL) -> tuple[int, int, int]:
                self._current_health(sql)
                removed_events = 0
                removed_receipts = 0
                removed_outbox = 0
                for sid in eligible_studies:
                    st_row = sql.execute("SELECT state FROM studies WHERE study_id = ?", (sid,)).fetchone()
                    if st_row is None or st_row[0] not in {"COMPLETED", "ABORTED"}:
                        continue
                    seqs = delete_seqs_by_study.get(sid, [])
                    for idx in range(0, len(seqs), 200):
                        chunk = seqs[idx:idx + 200]
                        placeholders = ", ".join("?" for _ in chunk)
                        sql.execute(
                            f"DELETE FROM journal_events WHERE study_id = ? AND seq IN ({placeholders}) "
                            "AND fact_ref IS NULL",
                            (sid, *chunk),
                        )
                        removed_events += len(chunk)
                    inv_rows = sql.execute(
                        "SELECT r.invocation_key FROM stage_runs r "
                        "JOIN attempts a ON a.attempt_id = r.attempt_id WHERE a.study_id = ?",
                        (sid,),
                    ).fetchall()
                    for (inv_k,) in inv_rows:
                        keep_row = sql.execute(
                            "SELECT command_id FROM command_receipts "
                            "WHERE scope_id = ? AND command_id LIKE 'supervisor:observe:%' "
                            "ORDER BY committed_seq DESC LIMIT 1",
                            (inv_k,),
                        ).fetchone()
                        if keep_row is not None:
                            before_cnt = sql.execute(
                                "SELECT COUNT(*) FROM command_receipts "
                                "WHERE scope_id = ? AND command_id LIKE 'supervisor:observe:%' AND command_id <> ?",
                                (inv_k, keep_row[0]),
                            ).fetchone()
                            cnt_val = int(before_cnt[0]) if before_cnt else 0
                            if cnt_val > 0:
                                sql.execute(
                                    "DELETE FROM command_receipts "
                                    "WHERE scope_id = ? AND command_id LIKE 'supervisor:observe:%' AND command_id <> ?",
                                    (inv_k, keep_row[0]),
                                )
                                removed_receipts += cnt_val
                    ob_before = sql.execute(
                        "SELECT COUNT(*) FROM outbox WHERE study_id = ? AND delivered_at_utc IS NOT NULL",
                        (sid,),
                    ).fetchone()
                    ob_val = int(ob_before[0]) if ob_before else 0
                    if ob_val > 0:
                        sql.execute(
                            "DELETE FROM outbox WHERE study_id = ? AND delivered_at_utc IS NOT NULL",
                            (sid,),
                        )
                        removed_outbox += ob_val
                return removed_events, removed_receipts, removed_outbox

            total_del_events, est_receipts, est_outbox = self._run(_apply_compact, write=True)
            if vacuum:
                with closing(self._connect()) as conn, closing(conn.cursor()) as cur:
                    cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    cur.execute("VACUUM")
                    cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self._notify_write_committed()

        size_after = self.path.stat().st_size if self.path.exists() else 0
        return {
            "dry_run": bool(dry_run),
            "vacuum": bool(vacuum),
            "compacted_studies": eligible_studies,
            "studies_compacted": eligible_studies,
            "skipped_non_terminal": skipped_non_terminal,
            "archives": archives_written,
            "removed_running_events": total_del_events,
            "removed_observe_receipts": est_receipts,
            "removed_delivered_outbox": est_outbox,
            "bytes_before": size_before,
            "bytes_after": size_after,
            "freed_bytes": max(0, size_before - size_after),
        }

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, isolation_level=None, timeout=self._busy_timeout / 1000)
        try:
            with closing(connection.cursor()) as cursor, _sqlite_lock_errors():
                cursor.execute("PRAGMA synchronous = FULL")
                cursor.execute("PRAGMA foreign_keys = ON")
        except BaseException:  # noqa: BLE001 — Close the connection even if setup is interrupted.
            connection.close()
            raise
        return connection

    @contextmanager
    def _transaction(self, *, write: bool, migration: bool = False, dry_run: bool = False) -> Iterator[SQL]:
        committed_write = False
        with closing(self._connect()) as connection:
            try:
                with closing(connection.cursor()) as cursor, _sqlite_lock_errors():
                    cursor.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield cursor
                if not dry_run:
                    with _sqlite_lock_errors():
                        connection.commit()
                    committed_write = write
            finally:
                if connection.in_transaction:
                    connection.rollback()
        if committed_write:
            self._notify_write_committed()

    def capabilities(self) -> dict[str, bool]:
        return {**super().capabilities(), "online_backup": True, "restore_fencing": True,
                "physical_release_confirmation": self._reservation_lookup is not None}

    def backup(self, destination: str | os.PathLike[str]) -> Path:
        """Take an online snapshot in a separate process and publish it durably."""
        target = Path(destination).absolute()
        check_local_filesystem(target, volatile_demo=self._volatile_demo)
        _require_new_database(target)
        with _temporary_sibling(target) as temporary:
            package_root = str(Path(__file__).resolve().parents[3])
            existing = os.environ.get("PYTHONPATH")
            env = {**os.environ, "PYTHONPATH": f"{package_root}{os.pathsep}{existing}" if existing else package_root}
            result = subprocess.run(
                [sys.executable, "-m", "looplab.adapters.authority._sqlite_backup",
                 str(self.path), str(temporary), str(self._busy_timeout)],
                capture_output=True, check=False, timeout=max(30, self._busy_timeout / 1000), env=env,
            )
            if result.returncode:
                raise ProtocolError(E.EXECUTION_UNKNOWN, "The SQLite authority backup worker could not take a snapshot")
            _publish_file(temporary, target)
        return target

    @classmethod
    def restore(
        cls, backup: str | os.PathLike[str], destination: str | os.PathLike[str], *,
        busy_timeout: int = 15000, volatile_demo: bool = False, clock: Callable[[], datetime] | None = None,
        reservation_lookup: Callable[[d.ReservationRef], d.ReservationReceipt | None] | None = None,
    ) -> "SQLiteAuthorityStore":
        """Restore into a new database path with a fresh, quarantined incarnation."""
        timeout = _validate_busy_timeout(busy_timeout) / 1000
        source, target = Path(backup).resolve(), Path(destination).absolute()
        check_local_filesystem(target, volatile_demo=volatile_demo)
        _require_new_database(target)
        with _temporary_sibling(target) as temporary:
            with closing(sqlite3.connect(temporary, timeout=timeout)) as snapshot:
                _copy_managed_backup(source, snapshot, timeout)
                _fence_sqlite_snapshot(snapshot, clock or _utc_now)
            _publish_file(temporary, target)
        return cls(target, busy_timeout=busy_timeout, volatile_demo=volatile_demo, clock=clock,
                   reservation_lookup=reservation_lookup)


def _copy_managed_backup(source: Path, snapshot: sqlite3.Connection, timeout: float) -> None:
    """Verify the backup marker in the same read snapshot used for the copy."""
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=timeout)) as origin:
        with closing(origin.cursor()) as cursor:
            cursor.execute("BEGIN")
            try:
                managed = cursor.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'schema_meta'",
                ).fetchone() is not None and get_meta(cursor, "backup_only") == "1"
            except sqlite3.DatabaseError as error:
                raise ProtocolError(E.EXECUTION_UNKNOWN, "The authority backup metadata is unreadable") from error
        if not managed:
            raise ProtocolError(E.INVALID_REQUEST, "Restore requires a managed authority backup")
        origin.backup(snapshot, pages=128)


def _fence_sqlite_snapshot(snapshot: sqlite3.Connection, clock: Callable[[], datetime]) -> None:
    """Verify and fence a private backup before publishing it as authority."""
    migrations = migrations_for("sqlite")
    with snapshot, closing(snapshot.cursor()) as cursor:
        if cursor.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
            raise ProtocolError(E.EXECUTION_UNKNOWN, "The SQLite authority snapshot requires a rollback journal")
        cursor.execute("PRAGMA synchronous = FULL")
        cursor.execute("PRAGMA foreign_keys = ON")
        if cursor.execute("PRAGMA quick_check").fetchall() != [("ok",)] or cursor.execute(
            "PRAGMA foreign_key_check",
        ).fetchone() is not None:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "The authority backup failed integrity verification")
        cursor.execute("BEGIN IMMEDIATE")
        set_meta(cursor, "backup_only", "0")
        now = clock().astimezone(timezone.utc)
        run_migrations(cursor, migrations, now)
        _mark_restored(cursor, _health(cursor, len(migrations)), now)


def _require_new_database(target: Path) -> None:
    if any(os.path.lexists(f"{target}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")):
        raise FileExistsError(target)


def _validate_busy_timeout(value: int) -> int:
    if type(value) is not int or not 0 < value < 2**31:
        raise ValueError("SQLite busy_timeout must be positive milliseconds")
    return value
