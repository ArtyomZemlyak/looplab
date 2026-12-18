"""Configurable report routing, multi-mirror publication bundles, registry chains, and bounded memory."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from looplab.adapters.delivery.outbox_publisher import (
    PublicationDraft,
    PublicationOutbox,
    PublicationPhase,
    PublicationPreview,
    PublicationStatus,
)
from looplab.adapters.knowledge.sqlite_kg import SQLiteKnowledgeStore
from looplab.adapters.sqlite import connect as connect_journal, retry_sqlite_busy
from looplab.core.ports import ArtifactStore, Publisher
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

DEFAULT_KNOWLEDGE_TYPES: dict[str, str] = {
    "bugs": "StudyBug",
    "problems": "ProvenProblem",
    "kill_list_registry": "KillListEntry",
    "active_hypotheses_backlog": "HypothesisCard",
    "skill_rule_proposals": "SkillRuleProposal",
    "master_plan": "StudyPlanNode",
}

BUG_PROOFS = frozenset({
    "code_fixed", "cpu_verified", "integration_verified", "affected_results_recomputed", "docs_synced",
})

DEFAULT_TRANSITIONS: dict[str, dict[str | None, set[str]]] = {
    "bugs": {
        None: {"DETECTED"}, "DETECTED": {"IMPACT_SCOPED"}, "IMPACT_SCOPED": {"FIX_TESTED"},
        "FIX_TESTED": {"VERIFIED"}, "VERIFIED": {"PROPAGATING", "REOPENED"},
        "PROPAGATING": {"CLOSED", "REOPENED"}, "CLOSED": {"REOPENED"},
        "REOPENED": {"IMPACT_SCOPED"},
    },
    "problems": {
        None: {"OPEN"}, "OPEN": {"MITIGATED", "RESOLVED"}, "MITIGATED": {"RESOLVED", "REOPENED"},
        "RESOLVED": {"REOPENED"}, "REOPENED": {"MITIGATED", "RESOLVED"},
    },
    "kill_list_registry": {None: {"ACTIVE"}, "ACTIVE": {"ACTIVE", "RETRACTED"}, "RETRACTED": {"ACTIVE"}},
    "active_hypotheses_backlog": {
        None: {"DRAFT"}, "DRAFT": {"TRIAGE"}, "TRIAGE": {"READY", "REJECTED", "BLOCKED"},
        "READY": {"PLANNED", "BLOCKED"}, "PLANNED": {"RUNNING", "BLOCKED"},
        "RUNNING": {"COMPLETE", "INCONCLUSIVE", "INVALIDATED"}, "COMPLETE": {"INVALIDATED"},
        "BLOCKED": {"TRIAGE"}, "INCONCLUSIVE": {"TRIAGE"}, "INVALIDATED": {"TRIAGE"},
    },
    "skill_rule_proposals": {
        None: {"PROPOSED"}, "PROPOSED": {"SHADOW", "REJECTED"},
        "SHADOW": {"ADVISORY", "REJECTED"}, "ADVISORY": {"BLOCKING", "REJECTED"},
    },
    "master_plan": {
        None: {"DRAFT"}, "DRAFT": {"ACCEPTED", "SUPERSEDED"}, "ACCEPTED": {"SUPERSEDED", "COMPLETED"},
    },
}


class RegistryConflict(ValueError):
    """A publication or registry update conflicted with a newer accepted head."""


def _check_event(
    event: Mapping[str, object],
    previous: Mapping[str, object] | None,
    verify: Callable[[object], bool],
    transitions: Mapping[str, Mapping[str | None, set[str]]],
) -> None:
    registry = str(event["registry"])
    next_state = str(event["state"])
    prior = str(previous["state"]) if previous else None
    if registry not in transitions or next_state not in transitions[registry].get(prior, set()):
        raise ValueError(f"Invalid {registry} transition from {prior} to {next_state}")
    expected = int(previous["revision"]) if previous else 0
    if type(event.get("revision")) is not int or event["revision"] != expected + 1:
        raise RegistryConflict("Record revision changed")
    if not event.get("scope") or (previous and event["scope"] != previous["scope"]):
        raise ValueError("A record's evidence scope is immutable")
    evidence = event.get("evidence")
    if not event.get("reason") or not isinstance(evidence, list) or not evidence or not all(
        isinstance(ref, str) and ref and verify(ref) for ref in evidence
    ):
        raise ValueError("Transition lacks verified evidence")
    if next_state == "REOPENED" and not verify(event.get("regression_ref")):
        raise ValueError("Reopening requires regression or invalidation evidence")
    if registry == "bugs" and next_state == "CLOSED":
        proofs = event.get("proofs", {})
        if not isinstance(proofs, Mapping) or set(proofs) != BUG_PROOFS or not all(map(verify, proofs.values())):
            raise ValueError("Bug closure requires all five verified receipts")
    if registry == "problems" and next_state in {"MITIGATED", "RESOLVED"}:
        criteria = event.get("criteria", ())
        if (
            not isinstance(criteria, Sequence) or not criteria
            or not all(isinstance(r, Mapping) and verify(r.get("evidence_ref")) for r in criteria)
            or not any(isinstance(r, Mapping) and r.get("passed") is True for r in criteria)
            or (
                next_state == "RESOLVED"
                and not all(isinstance(r, Mapping) and r.get("passed") is True for r in criteria)
            )
        ):
            raise ValueError("Predefined problem criteria lack corresponding results")


class RegistryJournal:
    """Hash-chained cycle bundle journal replayable into the ACL-aware knowledge graph."""

    def __init__(
        self,
        path: Path,
        *,
        transitions: Mapping[str, Mapping[str | None, set[str]]] = DEFAULT_TRANSITIONS,
        knowledge_types: Mapping[str, str] = DEFAULT_KNOWLEDGE_TYPES,
        schema_id: str = "looplab.registry/v1",
    ) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.transitions = transitions
        self.knowledge_types = dict(knowledge_types)
        self.schema_id = schema_id

        def init_db() -> None:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("BEGIN IMMEDIATE")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS cycle_bundles (
                        seq INTEGER PRIMARY KEY, digest TEXT UNIQUE NOT NULL, parent TEXT UNIQUE NOT NULL,
                        cycle_id TEXT UNIQUE NOT NULL, body BLOB NOT NULL
                    )
                """)
                db.execute("COMMIT")

        retry_sqlite_busy(init_db)

    def _project(self, db: sqlite3.Connection) -> tuple[str, dict[str, dict[str, Mapping[str, object]]]]:
        projections: dict[str, dict[str, Mapping[str, object]]] = {name: {} for name in self.transitions}
        head = ""
        for digest, parent, body in db.execute("SELECT digest, parent, body FROM cycle_bundles ORDER BY seq"):
            if parent != head or sha256(body).hexdigest() != digest:
                raise RegistryConflict("Cycle history failed chain verification")
            for event in json.loads(body)["events"]:
                projections[event["registry"]][event["id"]] = event
            head = digest
        return head, projections

    def snapshot(self) -> tuple[str, dict[str, dict[str, Mapping[str, object]]]]:
        def read_snap() -> tuple[str, dict[str, dict[str, Mapping[str, object]]]]:
            with closing(connect_journal(self.path)) as db:
                return self._project(db)

        return retry_sqlite_busy(read_snap)

    def append(self, bundle: Mapping[str, object], *, verify: Callable[[object], bool]) -> str:
        body = d.canonical_json(bundle)
        digest = sha256(body).hexdigest()
        parsed = json.loads(body)

        def write_bundle() -> str:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    if db.execute("SELECT 1 FROM cycle_bundles WHERE digest = ?", (digest,)).fetchone():
                        db.execute("COMMIT")
                        return digest
                    head, projected = self._project(db)
                    if parsed["parent"] != head or db.execute(
                        "SELECT 1 FROM cycle_bundles WHERE cycle_id = ?", (parsed["cycle_id"],),
                    ).fetchone():
                        raise RegistryConflict("Reload the accepted cycle head")
                    if not parsed["cycle_id"] or not all(
                        verify(parsed.get(field)) for field in ("archive_ref", "source_manifest_ref", "publication_ref")
                    ):
                        raise ValueError("A cycle requires archive, sources, and publication readback")
                    events = parsed["events"]
                    if not isinstance(events, list) or not all(isinstance(ev, dict) for ev in events):
                        raise ValueError("A cycle must carry a list of registry transitions")
                    rules = {
                        ev["id"] for ev in events
                        if ev.get("registry") == "skill_rule_proposals" and ev.get("state") == "PROPOSED"
                    }
                    if len(rules) > 2:
                        raise ValueError("A cycle can propose at most two rule changes")
                    for event in events:
                        if not event.get("id"):
                            raise ValueError("Registry records require a stable ID")
                        reg_name = str(event["registry"])
                        if reg_name not in projected:
                            raise ValueError(f"Unknown registry {reg_name!r}")
                        registry = projected[reg_name]
                        _check_event(event, registry.get(event["id"]), verify, self.transitions)
                        registry[event["id"]] = event
                    db.execute(
                        "INSERT INTO cycle_bundles (digest, parent, cycle_id, body) VALUES (?, ?, ?, ?)",
                        (digest, head, parsed["cycle_id"], body),
                    )
                    db.execute("COMMIT")
                    return digest
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise

        return retry_sqlite_busy(write_bundle)

    def project(self, knowledge: SQLiteKnowledgeStore, access: d.AccessContext, *, study: str) -> None:
        for kind in self.knowledge_types.values():
            knowledge.register_entity_type(kind, self.schema_id)
        source = f"looplab-registry.{d.content_digest(study)}"
        with closing(connect_journal(self.path, isolation_level=None)) as db:
            db.execute("BEGIN")
            self._project(db)
            for position, head, body in db.execute("SELECT seq, digest, body FROM cycle_bundles ORDER BY seq"):
                events = tuple(
                    self._knowledge_event(source, study, access, position, head, index, row)
                    for index, row in enumerate(json.loads(body)["events"])
                )
                knowledge.apply_extension(source, position, events, access)

    def accept(
        self, bundle: Mapping[str, object], *, verify: Callable[[object], bool],
        knowledge: SQLiteKnowledgeStore, access: d.AccessContext, study: str,
    ) -> str:
        if access.role != "owner" or not access.session_id:
            raise ValueError("Registry acceptance requires an authenticated owner")
        digest = self.append(bundle, verify=verify)
        self.project(knowledge, access, study=study)
        return digest

    def _knowledge_event(
        self, source: str, study: str, actor: d.AccessContext,
        position: int, head: str, index: int, row: Mapping[str, object],
    ) -> d.AuthorityEvent:
        kind = str(row["registry"])
        entity_id = f"{source}:{d.content_digest((kind, row['id']))}"
        entity = {
            "entity_id": entity_id,
            "type_id": self.knowledge_types.get(kind, kind),
            "canonical_title": row.get("title") or row["id"],
            "summary_text": row["reason"],
            "payload": {**row, "registry_head": head, "namespace_id": actor.namespace_id},
        }
        return d.AuthorityEvent(
            d.content_digest((source, head, index)),
            actor.namespace_id,
            "registry.projected",
            source,
            {"entity": entity},
            study_id=study,
            seq=position,
            authority_class="extension",
        )


def publication_draft(
    *,
    namespace: str,
    space: str,
    title: str,
    kind: str,
    page_id: str | None,
    expected_parent_id: str,
    base_version: str | None,
    content: bytes,
    artifact: d.ArtifactRef,
    parent_anchor: str,
    approved_anchor: str,
    validate: Callable[[bytes], Mapping[str, object]],
    routes: Mapping[str, str],
    registry_pages: Mapping[str, str] | None = None,
    connector_id: str = "confluence",
) -> PublicationDraft:
    """Validate report bytes, comparison anchor, and explicit route table before outbox enqueue."""
    if not parent_anchor or parent_anchor != approved_anchor:
        raise ValueError("Report comparison anchor differs from the approved parent anchor")
    reg_pages = dict(registry_pages or {})
    if kind in reg_pages and kind not in routes:
        if page_id != reg_pages[kind] or not expected_parent_id or expected_parent_id == page_id:
            raise ValueError("Canonical registry page ID or direct parent route mismatch")
    else:
        if kind not in routes or expected_parent_id != routes[kind]:
            raise ValueError(f"Route for report kind {kind!r} does not match expected_parent_id")
    if sha256(content).hexdigest() != artifact.sha256:
        raise ValueError("Report preview content differs from the frozen artifact")
    verdict = validate(content)
    if type(verdict.get("errors")) is not int or verdict["errors"] != 0:
        raise ValueError("Report validator reported errors")
    preview = PublicationPreview(space, title, page_id, expected_parent_id)
    remote_id = page_id or f"draft:{d.content_digest(preview)}"
    return PublicationDraft(
        d.PublicationTarget(connector_id, remote_id, namespace),
        preview,
        artifact,
        PublicationPhase.POST_RUN,
        base_version,
    )


def sync_mirrors(
    mirrors: Sequence[tuple[Callable[[bytes], None], Callable[[], bytes]]], content: bytes,
) -> str:
    """Synchronize 1..N content mirrors idempotently with full byte readback verification."""
    if not mirrors:
        raise ValueError("At least one mirror endpoint is required")
    for write_fn, read_fn in mirrors:
        try:
            current = read_fn()
        except FileNotFoundError:
            current = None
        if current == content:
            continue
        write_fn(content)
        if read_fn() != content:
            raise OSError("Mirror readback differs from the approved publication")
    return sha256(content).hexdigest()


def verify_attachments(
    expected: Mapping[str, Mapping[str, object]], read: Callable[[str], tuple[str, bytes]],
) -> str:
    """Verify uploaded attachments by MIME type, byte length, and SHA-256 readback."""
    verified = {}
    for filename, manifest in sorted(expected.items()):
        mime, raw = read(filename)
        if (
            mime != manifest["mime"]
            or len(raw) != manifest["size"]
            or sha256(raw).hexdigest() != manifest["sha256"]
            or not manifest.get("local_validation_ref")
        ):
            raise ValueError(f"Attachment readback differs for {filename}")
        verified[filename] = manifest["sha256"]
    return d.content_digest(verified)


@dataclass(frozen=True, slots=True)
class PublicationBundleStatus(d.FrozenDTO):
    action_id: str
    completed: bool
    state: str
    page_receipt: d.PublicationReceipt | None = None
    attachments_digest: str | None = None
    mirrors_digest: str | None = None
    registry_head: str | None = None
    memory_digest: str | None = None
    error: str = ""


class PublicationBundleCoordinator:
    """Coordinate post-approval delivery, attachment readback, mirrors, registry chain, and memory update."""

    def __init__(
        self, path: Path, outbox: PublicationOutbox, artifacts: ArtifactStore,
        knowledge: SQLiteKnowledgeStore, owner: d.AccessContext,
    ) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.outbox = outbox
        self.artifacts = artifacts
        self.knowledge = knowledge
        self.owner = owner

        def init_db() -> None:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("BEGIN IMMEDIATE")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS publication_bundles (
                        action_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, study_id TEXT NOT NULL,
                        state TEXT NOT NULL, attachments_digest TEXT, mirrors_digest TEXT,
                        registry_head TEXT, memory_digest TEXT, error TEXT NOT NULL DEFAULT ''
                    )
                """)
                db.execute(
                    "CREATE TABLE IF NOT EXISTS bundle_inputs (action_id TEXT PRIMARY KEY, digest TEXT NOT NULL)"
                )
                db.execute("COMMIT")

        retry_sqlite_busy(init_db)

    def status(self, action_key: d.ActionKey) -> PublicationBundleStatus | None:
        job = self.outbox.find(self.owner.namespace_id, action_key)

        def read_row() -> tuple[object, ...] | None:
            with closing(connect_journal(self.path)) as db:
                return db.execute(
                    "SELECT state, attachments_digest, mirrors_digest, registry_head, memory_digest, error "
                    "FROM publication_bundles WHERE action_id = ?",
                    (action_key.action_id,),
                ).fetchone()

        row = retry_sqlite_busy(read_row)
        if row is None:
            return None
        return PublicationBundleStatus(
            action_key.action_id,
            row[0] == "COMPLETED",
            str(row[0]),
            job.receipt if job is not None else None,
            row[1], row[2], row[3], row[4], str(row[5]),
        )

    def _save(
        self, action_id: str, study_id: str, state: str, *,
        attachments_digest: str | None, mirrors_digest: str | None,
        registry_head: str | None, memory_digest: str | None, error: str = "",
    ) -> None:
        def write_row() -> None:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "INSERT INTO publication_bundles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(action_id) DO UPDATE SET state = excluded.state, "
                    "attachments_digest = excluded.attachments_digest, mirrors_digest = excluded.mirrors_digest, "
                    "registry_head = excluded.registry_head, memory_digest = excluded.memory_digest, "
                    "error = excluded.error",
                    (
                        action_id, self.owner.namespace_id, study_id, state,
                        attachments_digest, mirrors_digest, registry_head, memory_digest, error,
                    ),
                )
                db.execute("COMMIT")

        retry_sqlite_busy(write_row)

    def settle(
        self,
        action_key: d.ActionKey,
        *,
        study_id: str,
        publisher: Publisher,
        mirrors: Sequence[tuple[Callable[[bytes], None], Callable[[], bytes]]],
        mirror_ids: Sequence[str],
        attachments: Mapping[str, Mapping[str, object]] | None = None,
        read_attachment: Callable[[str], tuple[str, bytes]] | None = None,
        registry_journal: RegistryJournal | None = None,
        registry_bundle: Mapping[str, object] | None = None,
        verify_ref: Callable[[object], bool] | None = None,
        memory_path: Path | None = None,
        memory_block: str | None = None,
        expected_memory_digest: str | None = None,
    ) -> PublicationBundleStatus:
        digest = d.content_digest(action_key)
        with self.path.with_name(f".bundle-{digest}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._settle(
                action_key,
                study_id=study_id,
                publisher=publisher,
                mirrors=mirrors,
                mirror_ids=tuple(mirror_ids),
                attachments=attachments,
                read_attachment=read_attachment,
                registry_journal=registry_journal,
                registry_bundle=registry_bundle,
                verify_ref=verify_ref,
                memory_path=memory_path,
                memory_block=memory_block,
                expected_memory_digest=expected_memory_digest,
            )

    def _settle(
        self,
        action_key: d.ActionKey,
        *,
        study_id: str,
        publisher: Publisher,
        mirrors: Sequence[tuple[Callable[[bytes], None], Callable[[], bytes]]],
        mirror_ids: tuple[str, ...],
        attachments: Mapping[str, Mapping[str, object]] | None = None,
        read_attachment: Callable[[str], tuple[str, bytes]] | None = None,
        registry_journal: RegistryJournal | None = None,
        registry_bundle: Mapping[str, object] | None = None,
        verify_ref: Callable[[object], bool] | None = None,
        memory_path: Path | None = None,
        memory_block: str | None = None,
        expected_memory_digest: str | None = None,
    ) -> PublicationBundleStatus:
        job = self.outbox.get(self.owner.namespace_id, action_key)
        if (
            not mirrors or len(mirrors) != len(mirror_ids)
            or not all(isinstance(s, str) and s.strip() for s in mirror_ids)
            or len(set(mirror_ids)) != len(mirror_ids)
        ):
            raise ValueError("Distinct mirror identities matching mirrors count are required")
        if len({item is None for item in (memory_path, memory_block, expected_memory_digest)}) != 1:
            raise ValueError("Incomplete memory update parameters")
        contract = d.content_digest((
            self.owner.namespace_id, study_id, job.draft.digest, attachments, mirror_ids, registry_bundle,
            str(memory_path.resolve()) if memory_path else None, memory_block, expected_memory_digest,
        ))
        prior = self.status(action_key)

        def bind_inputs() -> None:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                saved = db.execute(
                    "SELECT digest FROM bundle_inputs WHERE action_id=?", (action_key.action_id,),
                ).fetchone()
                if (saved != (contract,) and (saved or prior)) or job.draft.study_id not in {None, study_id}:
                    db.execute("ROLLBACK")
                    raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Publication obligations changed")
                db.execute("INSERT OR IGNORE INTO bundle_inputs VALUES (?,?)", (action_key.action_id, contract))
                db.execute("COMMIT")

        retry_sqlite_busy(bind_inputs)
        if prior and prior.completed:
            return prior
        attachments_digest = prior.attachments_digest if prior else None
        mirrors_digest = prior.mirrors_digest if prior else None
        registry_head = prior.registry_head if prior else None
        memory_digest = prior.memory_digest if prior else None

        job = self.outbox.deliver(self.owner.namespace_id, action_key, publisher)
        if job.status != PublicationStatus.PUBLISHED or job.receipt is None:
            self._save(
                action_key.action_id, study_id, job.status.value,
                attachments_digest=attachments_digest, mirrors_digest=mirrors_digest,
                registry_head=registry_head, memory_digest=memory_digest, error=job.reason,
            )
            return PublicationBundleStatus(
                action_key.action_id, False, job.status.value, job.receipt,
                attachments_digest, mirrors_digest, registry_head, memory_digest, job.reason,
            )

        with self.artifacts.open(job.draft.content_ref, None, self.owner) as stream:
            content = stream.read()
        if sha256(content).hexdigest() != job.draft.content_ref.sha256:
            raise ValueError("Stored report content failed SHA-256 verification")

        try:
            if attachments is not None and attachments_digest is None:
                if read_attachment is None:
                    raise ValueError("Attachment manifest requires an attachment readback callback")
                attachments_digest = verify_attachments(attachments, read_attachment)
            elif attachments is None and attachments_digest is None:
                attachments_digest = d.content_digest(())

            if mirrors_digest is None:
                mirrors_digest = sync_mirrors(mirrors, content)

            if registry_bundle is not None and registry_head is None:
                if registry_journal is None or verify_ref is None:
                    raise ValueError("Registry bundle settlement requires a RegistryJournal and evidence verifier")
                connector = job.receipt.target.connector_id
                pub_ref = f"{connector}:{job.receipt.target.remote_id}:v{job.receipt.version}:{job.receipt.digest}"
                bound_bundle = {
                    **registry_bundle, "publication_ref": registry_bundle.get("publication_ref") or pub_ref,
                }

                def check_ref(ref: object) -> bool:
                    return ref == pub_ref or bool(verify_ref(ref))

                registry_head = registry_journal.accept(
                    bound_bundle, verify=check_ref, knowledge=self.knowledge, access=self.owner, study=study_id,
                )

            if memory_path is not None and memory_block is not None and memory_digest is None:
                if expected_memory_digest is None:
                    raise ValueError("Memory update requires expected_memory_digest for CAS check")
                memory_digest = update_memory(memory_path, memory_block, expected_digest=expected_memory_digest)
        except Exception as exc:  # noqa: BLE001 — record partial obligation failure without false success
            self._save(
                action_key.action_id, study_id, "PARTIAL_OBLIGATIONS",
                attachments_digest=attachments_digest, mirrors_digest=mirrors_digest,
                registry_head=registry_head, memory_digest=memory_digest, error=str(exc),
            )
            return PublicationBundleStatus(
                action_key.action_id, False, "PARTIAL_OBLIGATIONS", job.receipt,
                attachments_digest, mirrors_digest, registry_head, memory_digest, str(exc),
            )

        self._save(
            action_key.action_id, study_id, "COMPLETED",
            attachments_digest=attachments_digest, mirrors_digest=mirrors_digest,
            registry_head=registry_head, memory_digest=memory_digest,
        )
        return PublicationBundleStatus(
            action_key.action_id, True, "COMPLETED", job.receipt,
            attachments_digest, mirrors_digest, registry_head, memory_digest,
        )


def _atomic_write(path: Path, data: bytes) -> None:
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def update_memory(
    path: Path,
    block: str,
    *,
    expected_digest: str,
    delimiter_tag: str = "looplab-memory",
    byte_limit: int = 12_000,
) -> str:
    """CAS-checked bounded memory update with automatic snapshot archiving into `journal/`."""
    begin_tag = f"<!-- {delimiter_tag}:begin -->"
    end_tag = f"<!-- {delimiter_tag}:end -->"
    if begin_tag in block or end_tag in block:
        raise ValueError("The managed memory block cannot contain delimiters")
    with path.with_name(path.name + ".lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = path.read_bytes()
        if sha256(previous).hexdigest() != expected_digest:
            raise RegistryConflict(f"{path.name} changed since it was read")
        before, begin, rest = previous.decode("utf-8").partition(begin_tag)
        _, end, after = rest.partition(end_tag)
        if bool(begin) != bool(end) or end_tag in before or begin_tag in rest or end_tag in after:
            raise ValueError(f"{path.name} has inconsistent managed delimiters")
        separator = "" if begin or not before else ("\n" if before.endswith("\n") else "\n\n")
        data = (
            before + separator + begin_tag + "\n" + block.strip() + "\n" + end_tag + (after if end else "\n")
        ).encode("utf-8")
        if len(data) > byte_limit:
            raise ValueError(f"{path.name} exceeds {byte_limit} UTF-8 bytes")
        if data == previous:
            return expected_digest
        journal = path.parent / "journal"
        journal.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        backup = journal / f"{stamp}-current-{expected_digest}.md"
        _atomic_write(backup, previous)
        if backup.read_bytes() != previous or path.read_bytes() != previous:
            raise RegistryConflict("Memory backup or target readback changed")
        _atomic_write(path, data)
        if path.read_bytes() != data:
            raise OSError("Memory readback differs after atomic replacement")
        return sha256(data).hexdigest()
