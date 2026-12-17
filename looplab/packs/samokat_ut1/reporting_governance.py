"""Report admission, direct-parent routing, publication bundles, append-only projections, and workspace memory."""

from __future__ import annotations
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import fcntl
import json
import os
from pathlib import Path
import sqlite3

import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory

from looplab.adapters.sqlite import connect as connect_journal
from looplab.adapters.delivery.outbox_publisher import (
    PublicationDraft, PublicationOutbox, PublicationPhase, PublicationPreview, PublicationStatus,
)
from looplab.adapters.knowledge.sqlite_kg import SQLiteKnowledgeStore
from looplab.core.ports import ArtifactStore, Publisher
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

REDTEAM_PARENT = "4576592951"
PASSPORT_PARENT = "4575802152"
STAGE7_PARENT = "4588515774"
DEFAULT_REPORT_ROUTES = {
    "redteam": REDTEAM_PARENT, "passport": PASSPORT_PARENT, "slot": STAGE7_PARENT, "wave": STAGE7_PARENT,
}
REGISTRY_PAGES = {
    "bugs": "4575802846", "problems": "4576213065", "master_plan": "4576186901", "s3": "4550111060",
}
KNOWLEDGE_TYPES = {
    "bugs": "UT1Bug", "problems": "UT1ProvenProblem", "kill_list_registry": "UT1KillList",
    "active_hypotheses_backlog": "UT1Hypothesis", "skill_rule_proposals": "UT1SkillRule", "master_plan": "UT1Plan",
}
BUG_PROOFS = frozenset({"code_fixed", "cpu_verified", "integration_verified", "affected_results_recomputed",
                        "docs_synced"})
TRANSITIONS = {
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
    "skill_rule_proposals": {None: {"PROPOSED"}, "PROPOSED": {"SHADOW", "REJECTED"},
                             "SHADOW": {"ADVISORY", "REJECTED"}, "ADVISORY": {"BLOCKING", "REJECTED"}},
    "master_plan": {None: {"DRAFT"}, "DRAFT": {"ACCEPTED", "SUPERSEDED"},
                    "ACCEPTED": {"SUPERSEDED", "COMPLETED"}},
}


class RegistryConflict(ValueError):
    """The bundle was based on a superseded registry head."""


def _check_event(event: Mapping, previous: Mapping | None, verify: Callable[[object], bool]) -> None:
    registry, next_state = event["registry"], event["state"]
    prior = previous["state"] if previous else None
    if next_state not in TRANSITIONS[registry].get(prior, set()):
        raise ValueError(f"Invalid {registry} transition from {prior} to {next_state}")
    expected = previous["revision"] if previous else 0
    if type(event["revision"]) is not int or event["revision"] != expected + 1:
        raise RegistryConflict("Record revision changed")
    if not event.get("scope") or previous and event["scope"] != previous["scope"]:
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
        if set(proofs) != BUG_PROOFS or not all(map(verify, proofs.values())):
            raise ValueError("Bug closure requires all five verified receipts")
    if registry == "problems" and next_state in {"MITIGATED", "RESOLVED"}:
        criteria = event.get("criteria", ())
        if (not criteria or not all(verify(row.get("evidence_ref")) for row in criteria)
            or not any(row.get("passed") is True for row in criteria)
            or next_state == "RESOLVED" and not all(row.get("passed") is True for row in criteria)):
            raise ValueError("The predefined problem criteria lack corresponding results")
    if registry == "master_plan":
        required = ("question", "hypothesis", "control", "data_release", "keys", "cuts",
                    "family", "budget", "go", "stop", "inconclusive")
        if not all(event.get(key) for key in required):
            raise ValueError("Plan nodes must bind comparisons and predeclare branch decisions")
    if registry == "active_hypotheses_backlog" and next_state == "RUNNING" and not verify(event.get("attempt_ref")):
        raise ValueError("Running status requires the native attempt")
    if (registry == "skill_rule_proposals" and next_state == "BLOCKING"
        and not all(verify(event.get(field)) for field in ("owner_approval", "holdout_fixture_ref", "replay_ref"))):
        raise ValueError("Rule promotion requires owner approval and validated fixtures")


class RegistryJournal:
    """One immutable accepted cycle bundle per parent, replayable into every registry."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with closing(connect_journal(path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS cycle_bundles (
                    seq INTEGER PRIMARY KEY, digest TEXT UNIQUE NOT NULL, parent TEXT UNIQUE NOT NULL,
                    cycle_id TEXT UNIQUE NOT NULL, body BLOB NOT NULL
                )
            """)

    @staticmethod
    def _project(db: sqlite3.Connection) -> tuple[str, dict[str, dict[str, Mapping]]]:
        projections: dict[str, dict[str, Mapping]] = {name: {} for name in TRANSITIONS}
        head = ""
        for digest, parent, body in db.execute("SELECT digest, parent, body FROM cycle_bundles ORDER BY seq"):
            if parent != head or sha256(body).hexdigest() != digest:
                raise RegistryConflict("Cycle history failed chain verification")
            for event in json.loads(body)["events"]:
                projections[event["registry"]][event["id"]] = event
            head = digest
        return head, projections

    def snapshot(self) -> tuple[str, dict[str, dict[str, Mapping]]]:
        with closing(connect_journal(self.path)) as db:
            return self._project(db)

    def append(self, bundle: Mapping, *, verify: Callable[[object], bool]) -> str:
        body = d.canonical_json(bundle)
        digest = sha256(body).hexdigest()
        bundle = json.loads(body)
        with closing(connect_journal(self.path, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM cycle_bundles WHERE digest = ?", (digest,)).fetchone():
                return digest
            head, projected = self._project(db)
            if bundle["parent"] != head or db.execute(
                "SELECT 1 FROM cycle_bundles WHERE cycle_id = ?", (bundle["cycle_id"],),
            ).fetchone():
                raise RegistryConflict("Reload the accepted cycle head")
            if (not bundle["cycle_id"] or not all(verify(bundle.get(field)) for field in (
                "archive_ref", "source_manifest_ref", "publication_ref",
            ))):
                raise ValueError("A cycle requires archive, sources and publication readback")
            events = bundle["events"]
            if not isinstance(events, list) or not all(isinstance(event, dict) for event in events):
                raise ValueError("A cycle must carry a list of registry transitions")
            rules = {event["id"] for event in events
                     if event["registry"] == "skill_rule_proposals" and event["state"] == "PROPOSED"}
            if len(rules) > 2:
                raise ValueError("A cycle can propose at most two rule changes")
            for event in events:
                if not event["id"]:
                    raise ValueError("Registry records require a stable ID")
                registry = projected[event["registry"]]
                _check_event(event, registry.get(event["id"]), verify)
                registry[event["id"]] = event
            db.execute("INSERT INTO cycle_bundles (digest, parent, cycle_id, body) VALUES (?, ?, ?, ?)",
                       (digest, head, bundle["cycle_id"], body))
        return digest

    def project(self, knowledge: SQLiteKnowledgeStore, access: d.AccessContext, *, study: str) -> None:
        """Replay accepted registry revisions into the same ACL-aware graph used by the UI."""
        for kind in KNOWLEDGE_TYPES.values():
            knowledge.register_entity_type(kind, "samokat-ut1.registry/v1")
        source = f"samokat-ut1.{d.content_digest(study)}"
        with closing(connect_journal(self.path, isolation_level=None)) as db:
            db.execute("BEGIN")
            self._project(db)
            for position, head, body in db.execute("SELECT seq, digest, body FROM cycle_bundles ORDER BY seq"):
                events = tuple(self._knowledge_event(source, study, access, position, head, index, row)
                               for index, row in enumerate(json.loads(body)["events"]))
                knowledge.apply_extension(source, position, events, access)

    def accept(
        self, bundle: Mapping, *, verify: Callable[[object], bool], knowledge: SQLiteKnowledgeStore,
        access: d.AccessContext, study: str,
    ) -> str:
        """Persist the accepted bundle first. Retrying after a projection outage is safe."""
        if access.role != "owner" or not access.session_id:
            raise ValueError("Registry acceptance requires the owner")
        digest = self.append(bundle, verify=verify)
        self.project(knowledge, access, study=study)
        return digest

    @staticmethod
    def _knowledge_event(
        source: str, study: str, actor: d.AccessContext, position: int, head: str, index: int, row: Mapping,
    ) -> d.AuthorityEvent:
        kind = row["registry"]
        entity_id = f"{source}:{d.content_digest((kind, row['id']))}"
        entity = {
            "entity_id": entity_id, "type_id": KNOWLEDGE_TYPES[kind],
            "canonical_title": row.get("title") or row["id"], "summary_text": row["reason"],
            "payload": {**row, "registry_head": head, "namespace_id": actor.namespace_id},
        }
        return d.AuthorityEvent(
            d.content_digest((source, head, index)), actor.namespace_id, "registry.projected", source,
            {"entity": entity}, study_id=study, seq=position, authority_class="extension",
        )


def publication_draft(
    *, namespace: str, space: str, title: str, kind: str, page_id: str | None,
    expected_parent_id: str, base_version: str | None, content: bytes, artifact: d.ArtifactRef,
    parent_anchor: str, approved_anchor: str, validate: Callable[[bytes], Mapping],
    routes: Mapping[str, str] | None = None, connector_id: str = "confluence",
) -> PublicationDraft:
    """Tie the measurement's comparison anchor and Confluence's tree parent to separate facts."""
    if not parent_anchor or parent_anchor != approved_anchor:
        raise ValueError("RULE-LOCAL-PARENT-ANCHOR or direct page route differs")
    if kind in REGISTRY_PAGES and (routes is None or kind not in routes):
        if page_id != REGISTRY_PAGES[kind] or not expected_parent_id or expected_parent_id == page_id:
            raise ValueError("Canonical registry page ID or direct page route differs")
    else:
        configured = DEFAULT_REPORT_ROUTES if routes is None else {**DEFAULT_REPORT_ROUTES, **routes}
        if kind not in configured or expected_parent_id != configured[kind]:
            raise ValueError("RULE-LOCAL-PARENT-ANCHOR or direct page route differs")
    if sha256(content).hexdigest() != artifact.sha256:
        raise ValueError("Page preview differs from the frozen XHTML")
    verdict = validate(content)
    if type(verdict.get("errors")) is not int or verdict["errors"] != 0:
        raise ValueError("Confluence v3.5 requires a successful validator with zero errors")
    preview = PublicationPreview(space, title, page_id, expected_parent_id)
    remote_id = page_id or f"draft:{d.content_digest(preview)}"
    return PublicationDraft(d.PublicationTarget(connector_id, remote_id, namespace), preview, artifact,
                            PublicationPhase.POST_RUN, base_version)


def enqueue_report(outbox: PublicationOutbox, draft: PublicationDraft) -> d.ActionKey:
    key = d.ActionKey(d.content_digest(("samokat-report", draft)))
    outbox.enqueue(draft, key)
    return key


@dataclass(frozen=True, slots=True)
class ReportInput:
    space: str
    title: str
    kind: str
    expected_parent_id: str
    parent_anchor: str
    approved_anchor: str
    content: bytes
    page_id: str | None = None
    base_version: str | None = None


class ReportRunner:
    """Prepare a validated, study-scoped human preview from a dispatched blade task."""

    def __init__(
        self, outbox: PublicationOutbox, *, prepare: Callable[[d.TaskEnvelope], ReportInput],
        store: Callable[[bytes, str], d.ArtifactRef], validate: Callable[[bytes], Mapping],
        routes: Mapping[str, str] | None = None,
    ) -> None:
        self.outbox, self.prepare, self.store, self.validate = outbox, prepare, store, validate
        self.routes = dict(routes) if routes is not None else None

    def __call__(self, envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        if envelope.protocol_rev == 0:
            return d.AcceptanceReceipt(envelope.context.get("selftest") == "positive", "report-fixture")
        namespace, study = envelope.context["namespace_id"], envelope.context["study_id"]
        key = d.ActionKey(d.content_digest(("samokat-report", study, envelope.obligation_id)))
        # A rerun after enqueue reuses the originally validated preview even if the remote head moved.
        prior = self.outbox.find(namespace, key)
        if prior is not None:
            return d.AcceptanceReceipt(True, key.action_id)
        draft = self.prepare(envelope)
        artifact = self.store(draft.content, namespace)
        validated = publication_draft(
            namespace=namespace, space=draft.space, title=draft.title, kind=draft.kind, page_id=draft.page_id,
            expected_parent_id=draft.expected_parent_id, base_version=draft.base_version, content=draft.content,
            artifact=artifact, parent_anchor=draft.parent_anchor, approved_anchor=draft.approved_anchor,
            validate=self.validate, routes=self.routes,
        )
        self.outbox.enqueue(replace(validated, study_id=study), key)
        return d.AcceptanceReceipt(True, key.action_id)


def sync_mirrors(
    mirrors: Sequence[tuple[Callable[[bytes], None], Callable[[], bytes]]], content: bytes,
) -> str:
    """Check each mirror independently and repair missing bytes on retry."""
    if len(mirrors) != 2:
        raise ValueError("Two mirror endpoints are required")
    for write, read in mirrors:
        try:
            current = read()
        except FileNotFoundError:
            current = None
        if current == content:
            continue
        write(content)
        if read() != content:
            raise OSError("Mirror readback differs from the approved publication")
    return sha256(content).hexdigest()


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
    """Enforce post-approval obligations: Confluence readback, attachments, two mirrors, registries, and memory."""

    def __init__(
        self, path: Path, outbox: PublicationOutbox, artifacts: ArtifactStore,
        knowledge: SQLiteKnowledgeStore, owner: d.AccessContext,
    ) -> None:
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.outbox = outbox
        self.artifacts = artifacts
        self.knowledge = knowledge
        self.owner = owner
        with closing(connect_journal(self.path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS publication_bundles (
                    action_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, study_id TEXT NOT NULL,
                    state TEXT NOT NULL, attachments_digest TEXT, mirrors_digest TEXT,
                    registry_head TEXT, memory_digest TEXT, error TEXT NOT NULL DEFAULT ''
                )
            """)

    def status(self, action_key: d.ActionKey) -> PublicationBundleStatus | None:
        job = self.outbox.find(self.owner.namespace_id, action_key)
        with closing(connect_journal(self.path)) as db:
            row = db.execute(
                "SELECT state, attachments_digest, mirrors_digest, registry_head, memory_digest, error "
                "FROM publication_bundles WHERE action_id = ?",
                (action_key.action_id,),
            ).fetchone()
        if row is None:
            return None
        return PublicationBundleStatus(
            action_key.action_id,
            row[0] == "COMPLETED",
            row[0],
            job.receipt if job is not None else None,
            row[1], row[2], row[3], row[4], row[5],
        )

    def _save(
        self, action_id: str, study_id: str, state: str, *,
        attachments_digest: str | None, mirrors_digest: str | None,
        registry_head: str | None, memory_digest: str | None, error: str = "",
    ) -> None:
        with closing(connect_journal(self.path)) as db, db:
            db.execute(
                "INSERT INTO publication_bundles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(action_id) DO UPDATE SET state = excluded.state, "
                "attachments_digest = excluded.attachments_digest, mirrors_digest = excluded.mirrors_digest, "
                "registry_head = excluded.registry_head, memory_digest = excluded.memory_digest, "
                "error = excluded.error",
                (action_id, self.owner.namespace_id, study_id, state,
                 attachments_digest, mirrors_digest, registry_head, memory_digest, error),
            )

    def settle(
        self, action_key: d.ActionKey, *, study_id: str, publisher: Publisher,
        mirrors: Sequence[tuple[Callable[[bytes], None], Callable[[], bytes]]],
        mirror_ids: tuple[str, str], **options,
    ) -> PublicationBundleStatus:
        """Freeze destination identities and serialize retries, including their external effects."""
        digest = d.content_digest(action_key)
        with self.path.with_name(f".bundle-{digest}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._settle(action_key, study_id=study_id, publisher=publisher, mirrors=mirrors,
                                mirror_ids=mirror_ids, **options)

    def _settle(
        self, action_key: d.ActionKey, *, study_id: str, publisher: Publisher,
        mirrors: Sequence[tuple[Callable[[bytes], None], Callable[[], bytes]]],
        mirror_ids: tuple[str, str],
        attachments: Mapping[str, Mapping] | None = None,
        read_attachment: Callable[[str], tuple[str, bytes]] | None = None,
        registry_journal: RegistryJournal | None = None,
        registry_bundle: Mapping[str, object] | None = None,
        verify_ref: Callable[[object], bool] | None = None,
        memory_path: Path | None = None,
        memory_block: str | None = None,
        expected_memory_digest: str | None = None,
    ) -> PublicationBundleStatus:
        """Deliver Confluence once, verify attachments and both mirrors, then accept registries and update memory."""
        job = self.outbox.get(self.owner.namespace_id, action_key)
        if (len(mirrors) != 2 or not isinstance(mirror_ids, tuple) or len(mirror_ids) != 2
                or not all(isinstance(s, str) and s.strip() for s in mirror_ids) or len(set(mirror_ids)) != 2):
            raise ValueError("Two distinct mirror identities are required")
        if len({item is None for item in (memory_path, memory_block, expected_memory_digest)}) != 1:
            raise ValueError("Incomplete memory update")
        contract = d.content_digest((
            self.owner.namespace_id, study_id, job.draft.digest, attachments, mirror_ids, registry_bundle,
            str(memory_path.resolve()) if memory_path else None, memory_block, expected_memory_digest,
        ))
        prior = self.status(action_key)
        with closing(connect_journal(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS bundle_inputs (action_id TEXT PRIMARY KEY, digest TEXT NOT NULL)")
            saved = db.execute("SELECT digest FROM bundle_inputs WHERE action_id=?", (action_key.action_id,)).fetchone()
            if (saved != (contract,) and (saved or prior)) or job.draft.study_id not in {None, study_id}:
                raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Publication obligations changed")
            db.execute("INSERT OR IGNORE INTO bundle_inputs VALUES (?,?)", (action_key.action_id, contract))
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
                pub_ref = f"confluence:{job.receipt.target.remote_id}:v{job.receipt.version}:{job.receipt.digest}"
                bound_bundle = {**registry_bundle, "publication_ref": registry_bundle.get("publication_ref") or pub_ref}

                def check_ref(ref: object) -> bool:
                    return ref == pub_ref or bool(verify_ref(ref))

                registry_head = registry_journal.accept(
                    bound_bundle, verify=check_ref, knowledge=self.knowledge,
                    access=self.owner, study=study_id,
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


def s3_registry_fields(row: Mapping, fields: tuple[str, ...]) -> dict:
    if len(fields) != 4 or len(set(fields)) != 4 or not all(row.get(name) for name in fields):
        raise ValueError("The S3 registry needs four configured and verified fields")
    return {key: row[key] for key in fields}


MEMORY_LIMIT = 12_000
_BEGIN = "<!-- looplab-ut1:begin -->"
_END = "<!-- looplab-ut1:end -->"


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


def update_memory(path: Path, block: str, *, expected_digest: str) -> str:
    import fcntl

    if _BEGIN in block or _END in block:
        raise ValueError("The managed block cannot contain delimiters")
    with path.with_name(path.name + ".lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = path.read_bytes()
        if sha256(previous).hexdigest() != expected_digest:
            raise RegistryConflict("current.md changed since it was read")
        before, begin, rest = previous.decode("utf-8").partition(_BEGIN)
        _, end, after = rest.partition(_END)
        if (bool(begin) != bool(end) or _END in before or _BEGIN in rest or _END in after):
            raise ValueError("current.md has inconsistent managed delimiters")
        separator = "" if begin or not before else ("\n" if before.endswith("\n") else "\n\n")
        data = (before + separator + _BEGIN + "\n" + block.strip() + "\n" + _END + (after if end else "\n")).encode()
        if len(data) > MEMORY_LIMIT:
            raise ValueError("current.md exceeds 12,000 UTF-8 bytes")
        if data == previous:
            return expected_digest
        journal = path.parent / "journal"
        journal.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        backup = journal / f"{stamp}-current-{expected_digest}.md"
        _atomic_write(backup, previous)
        if backup.read_bytes() != previous or path.read_bytes() != previous:
            raise RegistryConflict("Memory backup or current.md readback changed")
        _atomic_write(path, data)
        if path.read_bytes() != data:
            raise OSError("current.md readback differs")
        return sha256(data).hexdigest()


def run_report_tool(
    python: Path, script: Path, script_digest: str, argv: Sequence[str], *, cwd: Path,
) -> None:
    with script.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != script_digest:
            raise ValueError("Reporting tool differs from the pinned version")
    env = {name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL", "TZ") if name in os.environ}
    subprocess.run([str(python.absolute()), str(script.resolve(strict=True)), *argv], cwd=cwd,
                   env={**env, "CUDA_VISIBLE_DEVICES": ""}, timeout=120,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)


def validate_xhtml(
    content: bytes, *, page_id: str, python: Path, script: Path, script_digest: str,
    content_spec: Mapping | None = None, image_dirs: Sequence[Path] = (),
) -> dict:
    if not page_id.isdecimal():
        raise ValueError("Validation needs an explicit numeric Confluence page or fixture ID")
    with TemporaryDirectory(prefix="looplab-ut1-report-") as directory:
        root = Path(directory)
        page, receipt = root / "page.xhtml", root / "result.json"
        page.write_bytes(content)
        argv = ["--local-xhtml", f"{page_id}={page}", "--output", str(receipt)]
        for images in image_dirs:
            argv += ["--image-dir", str(images.resolve(strict=True))]
        if content_spec is not None:
            spec = root / "content.json"
            spec.write_bytes(d.canonical_json(content_spec))
            argv += ["--content-json", f"{page_id}={spec}", "--passport-v32", "--require-proven-problems"]
        run_report_tool(python, script, script_digest, argv, cwd=root)
        record = json.loads(receipt.read_bytes())
        if record.get("overall_status") != "PASS" or type(record.get("errors_count")) is not int \
                or record["errors_count"] != 0:
            raise ValueError("The validator did not confirm the v3.5 report")
        return {"errors": record["errors_count"], "report_digest": sha256(receipt.read_bytes()).hexdigest()}


def render_passport(content_spec: Mapping, *, python: Path, script: Path, script_digest: str) -> bytes:
    with TemporaryDirectory(prefix="looplab-ut1-passport-") as directory:
        root = Path(directory)
        source, result = root / "content.json", root / "page.xhtml"
        source.write_bytes(d.canonical_json(content_spec))
        run_report_tool(python, script, script_digest, (
            "--input", str(source), "--output", str(result), "--require-proven-problems",
        ), cwd=root)
        return result.read_bytes()


def verify_attachments(expected: Mapping[str, Mapping], read: Callable[[str], tuple[str, bytes]]) -> str:
    verified = {}
    for filename, manifest in sorted(expected.items()):
        mime, raw = read(filename)
        if (mime != manifest["mime"] or len(raw) != manifest["size"]
            or sha256(raw).hexdigest() != manifest["sha256"] or not manifest.get("local_validation_ref")):
            raise ValueError(f"Attachment readback differs for {filename}")
        verified[filename] = manifest["sha256"]
    return d.content_digest(verified)


def render_diagram(
    svg: Path, png: Path, *, alt: str, python: Path, script: Path, script_digest: str,
) -> dict[str, int | str]:
    from PIL import Image

    if not alt.strip():
        raise ValueError("The diagram needs an accessible description of the mechanism")
    with TemporaryDirectory(prefix="looplab-ut1-diagram-") as directory:
        root = Path(directory)
        candidate = root / "diagram.png"
        run_report_tool(python, script, script_digest, (
            "--svg", str(svg.resolve(strict=True)), "--out-png", str(candidate), "--alt", alt,
        ), cwd=root)
        with Image.open(candidate) as image:
            image.verify()
        with Image.open(candidate) as image:
            image.load()
            dpi = image.info.get("dpi", ())
            if image.format != "PNG" or min(image.size) < 3000 or len(dpi) != 2 or not all(
                abs(value - 300) < 0.1 for value in dpi
            ):
                raise ValueError("The diagram must be a full-size, 300-DPI PNG")
            width, height = image.size
        raw = candidate.read_bytes()
        _atomic_write(png, raw)
    return {"sha256": sha256(raw).hexdigest(), "size": len(raw), "mime": "image/png",
            "width": width, "height": height}
