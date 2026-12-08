"""Durable publication queue with immutable human previews and fenced delivery."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
import json
from pathlib import Path
import sqlite3

from looplab_v2.core.ports import Publisher
from looplab_v2.protocol.dto import (
    AccessContext, ActionKey, ApprovedPublication, ArtifactRef, FrozenDTO, PublicationReceipt,
    PublicationTarget, canonical_json, content_digest,
)
from looplab_v2.protocol.errors import ErrorCode, ProtocolError


class PublicationStatus(StrEnum):
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    WRITING = "WRITING"
    VERIFYING = "VERIFYING"
    PUBLISHED = "PUBLISHED"
    PARTIAL = "PARTIAL"
    CONFLICT = "CONFLICT"


class PublicationPhase(StrEnum):
    PRE_RUN = "pre_run"
    MID_RUN = "mid_run"
    POST_RUN = "post_run"


@dataclass(frozen=True, slots=True)
class PublicationPreview(FrozenDTO):
    space: str
    title: str
    page_id: str | None = None

    def __post_init__(self) -> None:
        if not self.space.strip() or not self.title.strip() or self.page_id is not None and not self.page_id.strip():
            raise ValueError("A publication preview needs a space, title, and optional nonempty page ID")


@dataclass(frozen=True, slots=True)
class PublicationDraft(FrozenDTO):
    target: PublicationTarget
    preview: PublicationPreview
    content_ref: ArtifactRef
    phase: PublicationPhase
    base_version: str | None = None
    study_id: str | None = None

    @property
    def digest(self) -> str:
        return content_digest(self)


@dataclass(frozen=True, slots=True)
class PublicationJob(FrozenDTO):
    key: ActionKey
    draft: PublicationDraft
    status: PublicationStatus
    revision: int
    approval_ref: str | None = None
    receipt: PublicationReceipt | None = None
    reason: str = ""

    def plan(self) -> ApprovedPublication:
        if not self.approval_ref:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Publication requires human approval")
        return ApprovedPublication(self.draft.target, self.draft.content_ref, self.approval_ref, self.draft.base_version)


@dataclass(frozen=True, slots=True)
class ApprovalSelection:
    key: ActionKey
    revision: int
    preview_digest: str


def _conflict(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, message)


class PublicationOutbox:
    """One durable job per action key. Human approval binds its exact draft digest."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        with self._transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS publications (
                    namespace TEXT NOT NULL, action TEXT NOT NULL, draft TEXT NOT NULL,
                    status TEXT NOT NULL, revision INTEGER NOT NULL, approval TEXT,
                    receipt TEXT, reason TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (namespace, action)
                )
            """)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _job(row: sqlite3.Row) -> PublicationJob:
        draft = json.loads(row["draft"])
        draft["target"] = PublicationTarget(**draft["target"])
        draft["preview"] = PublicationPreview(**draft["preview"])
        draft["content_ref"] = ArtifactRef(**draft["content_ref"])
        draft["phase"] = PublicationPhase(draft["phase"])
        receipt = json.loads(row["receipt"]) if row["receipt"] else None
        if receipt:
            receipt["target"] = PublicationTarget(**receipt["target"])
        return PublicationJob(ActionKey(row["action"]), PublicationDraft(**draft), PublicationStatus(row["status"]),
                              row["revision"], row["approval"], PublicationReceipt(**receipt) if receipt else None,
                              row["reason"])

    def _get(self, db: sqlite3.Connection, namespace: str, key: ActionKey) -> PublicationJob:
        row = db.execute("SELECT * FROM publications WHERE namespace = ? AND action = ?",
                         (namespace, key.action_id)).fetchone()
        if row is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Publication is unavailable")
        return self._job(row)

    def get(self, namespace: str, key: ActionKey) -> PublicationJob:
        with self._transaction() as db:
            return self._get(db, namespace, key)

    def jobs(self, namespace: str, *, status: PublicationStatus | None = None) -> tuple[PublicationJob, ...]:
        with self._transaction() as db:
            if status is None:
                rows = db.execute("SELECT * FROM publications WHERE namespace = ? ORDER BY rowid", (namespace,))
            else:
                rows = db.execute("SELECT * FROM publications WHERE namespace = ? AND status = ? ORDER BY rowid",
                                  (namespace, status))
            return tuple(map(self._job, rows))

    def enqueue(self, draft: PublicationDraft, key: ActionKey) -> PublicationJob:
        with self._transaction() as db:
            namespace = draft.target.namespace_id
            db.execute("INSERT OR IGNORE INTO publications (namespace, action, draft, status, revision) VALUES (?, ?, ?, ?, 1)",
                       (namespace, key.action_id, canonical_json(draft).decode(), PublicationStatus.AWAITING_APPROVAL))
            current = self._get(db, namespace, key)
            if current.draft != draft:
                raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Publication key already binds a different draft")
            return current

    def approve(self, selection: ApprovalSelection, actor: AccessContext) -> PublicationJob:
        return self.approve_many((selection,), actor)[0]

    def approve_many(self, selections: Sequence[ApprovalSelection], actor: AccessContext) -> tuple[PublicationJob, ...]:
        if actor.role != "owner" or not actor.principal_id or not actor.session_id:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "An authenticated owner must approve publication")
        if not selections or len({selection.key for selection in selections}) != len(selections):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Select distinct publication previews")
        with self._transaction() as db:
            results = []
            for selection in selections:
                current = self._get(db, actor.namespace_id, selection.key)
                stamp = content_digest(("human_approval", actor, current.key, selection.revision, selection.preview_digest))
                if current.approval_ref == stamp:
                    results.append(current)
                    continue
                if (current.revision != selection.revision or current.draft.digest != selection.preview_digest
                    or current.status != PublicationStatus.AWAITING_APPROVAL):
                    raise _conflict("Publication preview changed; review the current draft")
                results.append(self._update(db, current, PublicationStatus.APPROVED, approval=stamp))
            return tuple(results)

    def _update(
        self, db: sqlite3.Connection, job: PublicationJob, status: PublicationStatus, *,
        approval: str | None = None, receipt: PublicationReceipt | None = None, reason: str = "",
    ) -> PublicationJob:
        namespace, action = job.draft.target.namespace_id, job.key.action_id
        body = canonical_json(receipt or job.receipt).decode() if receipt or job.receipt else None
        result = db.execute("""
            UPDATE publications SET status = ?, revision = revision + 1, approval = ?, receipt = ?, reason = ?
            WHERE namespace = ? AND action = ? AND revision = ?
        """, (status, approval or job.approval_ref, body, reason, namespace, action, job.revision))
        if result.rowcount != 1:
            raise _conflict("Publication state changed")
        return self._get(db, namespace, job.key)

    def _verify(self, publisher: Publisher, job: PublicationJob) -> PublicationJob:
        receipt = job.receipt
        assert receipt is not None
        try:
            readback = publisher.readback(receipt.target)
        except (OSError, ProtocolError, ValueError, LookupError) as error:
            if isinstance(error, OSError) or isinstance(error, ProtocolError) and error.detail.retryable:
                return job  # A separate worker pass can retry readback without writing again.
            verified = False
        else:
            verified = readback.verified and (readback.target, readback.version, readback.digest) == (
                receipt.target, receipt.version, job.draft.content_ref.sha256,
            )
        verified = verified and receipt.digest == job.draft.content_ref.sha256
        with self._transaction() as db:
            current = self._get(db, job.draft.target.namespace_id, job.key)
            if current.revision != job.revision:
                return current
            return self._update(db, job, PublicationStatus.PUBLISHED if verified else PublicationStatus.PARTIAL,
                                reason="" if verified else "Remote readback differs from the approved publication")

    def record_write(self, job: PublicationJob, receipt: PublicationReceipt) -> PublicationJob:
        """Store the remote receipt before acknowledging a worker write."""
        target = job.draft.target
        if (receipt.target.connector_id, receipt.target.namespace_id) != (target.connector_id, target.namespace_id):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The publication receipt names an unexpected connector")
        with self._transaction() as db:
            current = self._get(db, target.namespace_id, job.key)
            if current.receipt == receipt:
                return current
            if current.revision != job.revision or current.status != PublicationStatus.WRITING:
                raise _conflict("Publication state changed before the receipt was recorded")
            return self._update(db, current, PublicationStatus.VERIFYING, receipt=receipt)

    def deliver(self, namespace: str, key: ActionKey, publisher: Publisher) -> PublicationJob:
        """Write once, then independently read back. A write in flight is never duplicated."""
        with self._transaction() as db:
            job = self._get(db, namespace, key)
            if job.status == PublicationStatus.AWAITING_APPROVAL:
                job.plan()  # Raises the typed approval refusal.
            if job.status == PublicationStatus.APPROVED:
                job = self._update(db, job, PublicationStatus.WRITING)
                write = True
            else:
                write = False
        if not write:
            return self._verify(publisher, job) if job.status == PublicationStatus.VERIFYING else job
        try:
            receipt = publisher.publish(job.plan(), key)
            job = self.record_write(job, receipt)
        except ProtocolError as error:
            if error.code == ErrorCode.PROTOCOL_REV_CONFLICT:
                status, reason = PublicationStatus.CONFLICT, error.detail.message
            elif error.detail.retryable or error.code == ErrorCode.EXECUTION_UNKNOWN:
                status, reason = PublicationStatus.PARTIAL, "The remote write could not be confirmed"
            else:
                # The adapter refused before writing. Retain the approval for diagnosis and retry.
                status, reason = PublicationStatus.APPROVED, error.detail.message
            with self._transaction() as db:
                return self._update(db, job, status, reason=reason)
        except OSError:
            with self._transaction() as db:
                return self._update(db, job, PublicationStatus.PARTIAL, reason="The remote write could not be confirmed")
        return self._verify(publisher, job) if job.status == PublicationStatus.VERIFYING else job

    def reconcile_write(self, namespace: str, key: ActionKey, revision: int) -> PublicationJob:
        """After a worker is confirmed gone, flag an interrupted write for manual review."""
        with self._transaction() as db:
            job = self._get(db, namespace, key)
            if job.revision != revision or job.status != PublicationStatus.WRITING:
                raise _conflict("Publication state changed")
            return self._update(db, job, PublicationStatus.PARTIAL,
                                reason="The write was interrupted before a receipt was recorded")

    def drain(self, namespace: str, publisher: Publisher) -> tuple[PublicationJob, ...]:
        return tuple(self.deliver(namespace, job.key, publisher) for job in self.jobs(namespace)
                     if job.status in {PublicationStatus.APPROVED, PublicationStatus.VERIFYING})


class FencedPublisher:
    """Port 7 Publisher facade enforcing PublicationOutbox approval and write fencing."""

    def __init__(self, outbox: PublicationOutbox, inner: Publisher) -> None:
        self.outbox = outbox
        self.inner = inner

    def publish(self, plan: ApprovedPublication, key: ActionKey) -> PublicationReceipt:
        if not plan.approval_ref:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Publication requires human approval")
        namespace = plan.target.namespace_id
        job = self.outbox.get(namespace, key)
        if plan != job.plan():
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Publication differs from the human-approved draft")
        if job.status == PublicationStatus.PUBLISHED and job.receipt is not None:
            return job.receipt
        settled = self.outbox.deliver(namespace, key, self.inner)
        if settled.status == PublicationStatus.CONFLICT:
            raise _conflict(settled.reason or "Publication conflicted with remote revision")
        if settled.receipt is None:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, settled.reason or "Publication did not settle")
        return settled.receipt

    def readback(self, target: PublicationTarget):
        return self.inner.readback(target)
