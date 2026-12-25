"""Durable publication queue with immutable human previews and fenced delivery."""

from __future__ import annotations
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
import fcntl
import json
from pathlib import Path
import sqlite3


from looplab.adapters.sqlite import connect as connect_journal
from looplab.core.ports import Publisher
from looplab.protocol.dto import (
    AccessContext, ActionKey, ApprovedPublication, ArtifactRef, AuthorityEvent, FrozenDTO, JSONMap,
    PublicationReceipt, PublicationTarget, ReadbackReceipt, canonical_json, content_digest,
)
from looplab.protocol.errors import ErrorCode, ProtocolError


class PublicationStatus(StrEnum):
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    WRITING = "WRITING"
    VERIFYING = "VERIFYING"
    PUBLISHED = "PUBLISHED"
    UNKNOWN = "UNKNOWN"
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
    expected_parent_id: str | None = None

    def __post_init__(self) -> None:
        if not self.space.strip() or not self.title.strip() or self.page_id is not None and not self.page_id.strip():
            raise ValueError("A publication preview needs a space, title, and optional nonempty page ID")
        if self.expected_parent_id is not None and (
            not self.expected_parent_id.strip() or self.expected_parent_id == self.page_id
        ):
            raise ValueError("A publication requires a distinct, nonempty direct parent ID")


@dataclass(frozen=True, slots=True)
class PublicationDraft(FrozenDTO):
    target: PublicationTarget
    preview: PublicationPreview
    content_ref: ArtifactRef
    phase: PublicationPhase
    base_version: str | None = None
    study_id: str | None = None
    attachments: tuple[JSONMap, ...] = field(default=(), metadata={"omit_empty": True})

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
        return ApprovedPublication(
            self.draft.target, self.draft.content_ref, self.approval_ref, self.draft.base_version,
            attachments=self.draft.attachments,
        )


@dataclass(frozen=True, slots=True)
class ApprovalSelection:
    key: ActionKey
    revision: int
    preview_digest: str


def _conflict(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, message)


class PublicationOutbox:
    """One durable job per action key. Human approval binds its exact draft digest."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        with self._transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS publications (
                    namespace TEXT NOT NULL, action TEXT NOT NULL, draft TEXT NOT NULL,
                    status TEXT NOT NULL, revision INTEGER NOT NULL, approval TEXT,
                    receipt TEXT, reason TEXT NOT NULL DEFAULT '',
                    write_intent INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (namespace, action)
                );
                CREATE TABLE IF NOT EXISTS publication_triggers (
                    namespace TEXT NOT NULL, schedule TEXT NOT NULL, study TEXT NOT NULL,
                    trigger TEXT NOT NULL, node INTEGER NOT NULL,
                    PRIMARY KEY (namespace, schedule, study, trigger)
                );
                CREATE INDEX IF NOT EXISTS publication_triggers_by_study
                    ON publication_triggers (namespace, schedule, study, node);

            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(publications)")}
            if "write_intent" not in columns:
                db.execute("ALTER TABLE publications ADD COLUMN write_intent INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        db = connect_journal(self.path, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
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
        if "attachments" in draft and draft["attachments"] is not None:
            draft["attachments"] = tuple(dict(item) for item in draft["attachments"])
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

    def find(self, namespace: str, key: ActionKey) -> PublicationJob | None:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM publications WHERE namespace = ? AND action = ?",
                             (namespace, key.action_id)).fetchone()
            return self._job(row) if row is not None else None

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
            return self._enqueue(db, draft, key)

    def _enqueue(self, db: sqlite3.Connection, draft: PublicationDraft, key: ActionKey) -> PublicationJob:
        namespace = draft.target.namespace_id
        db.execute(
            "INSERT OR IGNORE INTO publications (namespace, action, draft, status, revision) VALUES (?, ?, ?, ?, 1)",
            (namespace, key.action_id, canonical_json(draft).decode(), PublicationStatus.AWAITING_APPROVAL),
        )
        current = self._get(db, namespace, key)
        if current.draft != draft:
            raise ProtocolError(
                ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Publication key already binds a different draft",
            )
        return current

    def schedule_event(
        self, schedule: str, event: AuthorityEvent, *, every_nodes: int | None,
        render: Callable[[PublicationPhase, AuthorityEvent], Sequence[PublicationDraft]],
    ) -> tuple[PublicationJob, ...]:
        """Record a trigger and its frozen page previews in the same transaction."""
        if every_nodes is not None and (type(every_nodes) is not int or every_nodes < 1):
            raise ValueError("Publication cadence requires a positive node count")
        if not schedule or not event.event_id or not event.study_id or event.visibility_class != "normal":
            return ()
        if event.event_type == "study.started":
            trigger, phase = "started", PublicationPhase.PRE_RUN
        elif event.event_type == "study.completed" or (
            event.event_type == "run_finished" and event.payload.get("outcome") == "COMPLETED"
        ):
            trigger, phase = "completed", PublicationPhase.POST_RUN
        elif event.event_type in {"attempt.settled", "attempt_adopted"} and every_nodes:
            attempt = event.payload.get("attempt")
            attempt_id = (
                attempt.get("attempt_id") if isinstance(attempt, Mapping) else getattr(attempt, "attempt_id", None)
            )
            if not isinstance(attempt_id, str) or not attempt_id:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "A publication cadence event lacks an attempt ID")
            trigger, phase = "node:" + attempt_id, PublicationPhase.MID_RUN
        else:
            return ()

        scope = (event.namespace_id, schedule, event.study_id)
        with self._transaction() as db:
            inserted = db.execute("INSERT OR IGNORE INTO publication_triggers VALUES (?, ?, ?, ?, ?)",
                                  (*scope, trigger, phase == PublicationPhase.MID_RUN))
            if not inserted.rowcount:
                return ()
            if phase == PublicationPhase.MID_RUN:
                count = db.execute("""
                    SELECT count(*) FROM publication_triggers
                    WHERE namespace = ? AND schedule = ? AND study = ? AND node = 1
                """, scope).fetchone()[0]
                if count % every_nodes:
                    return ()
            jobs, seen = [], set()
            for draft in render(phase, event):
                if (draft.target.namespace_id != event.namespace_id or draft.study_id != event.study_id
                    or draft.phase != phase):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Publication draft differs from its trigger scope")
                destination = (draft.target.connector_id, draft.preview.space, draft.preview.title)
                if destination in seen:
                    raise ProtocolError(
                        ErrorCode.INVALID_REQUEST, "A publication trigger contains duplicate destinations",
                    )
                seen.add(destination)
                key = ActionKey(content_digest(("publication", scope, trigger, destination)))
                jobs.append(self._enqueue(db, draft, key))
            return tuple(jobs)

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
                stamp = content_digest((
                    "human_approval", actor, current.key, selection.revision, selection.preview_digest,
                ))
                if current.approval_ref == stamp:
                    results.append(current)
                    continue
                if (current.revision != selection.revision or current.draft.digest != selection.preview_digest
                    or current.status != PublicationStatus.AWAITING_APPROVAL):
                    raise _conflict("Publication preview changed; review the current draft")
                results.append(self._update(db, current, PublicationStatus.APPROVED, approval=stamp))
            return tuple(results)

    def reject(self, selection: ApprovalSelection, actor: AccessContext) -> PublicationJob:
        if actor.role != "owner" or not actor.principal_id or not actor.session_id:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "An authenticated owner must decide publication")
        with self._transaction() as db:
            current = self._get(db, actor.namespace_id, selection.key)
            if (current.status == PublicationStatus.REJECTED and current.revision == selection.revision + 1
                and current.draft.digest == selection.preview_digest):
                return current
            if (current.status != PublicationStatus.AWAITING_APPROVAL or current.revision != selection.revision
                or current.draft.digest != selection.preview_digest):
                raise _conflict("Publication preview changed; review the current draft")
            return self._update(db, current, PublicationStatus.REJECTED, reason="Owner rejected publication")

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
        if receipt is None:
            raise RuntimeError("Publication verification requires an existing receipt")
        try:
            scoped_readback = getattr(publisher, "readback_approved", None)
            readback = (scoped_readback(receipt.target, job.draft.preview, job.key) if callable(scoped_readback)
                        else publisher.readback(receipt.target))
        except (OSError, ProtocolError, ValueError, LookupError) as error:
            if isinstance(error, ProtocolError) and error.code in {
                ErrorCode.EXECUTION_UNKNOWN, ErrorCode.PROTOCOL_REV_CONFLICT,
            }:
                status = (PublicationStatus.CONFLICT if error.code == ErrorCode.PROTOCOL_REV_CONFLICT
                          else PublicationStatus.UNKNOWN)
                return self._write_failure(job.draft.target.namespace_id, job.key, job, status, error.detail.message)
            if isinstance(error, OSError) or isinstance(error, ProtocolError) and error.detail.retryable:
                return job  # A separate worker pass can retry readback without writing again.
            verified = False
        else:
            verified = readback.verified and (readback.target, readback.version, readback.digest) == (
                receipt.target, receipt.version, job.draft.content_ref.sha256,
            )
        verified = verified and receipt.digest == job.draft.content_ref.sha256 and (
            job.draft.preview.page_id is None or receipt.target.remote_id == job.draft.preview.page_id
        )
        with self._transaction() as db:
            current = self._get(db, job.draft.target.namespace_id, job.key)
            if current.revision != job.revision:
                return current
            return self._update(db, job, PublicationStatus.PUBLISHED if verified else PublicationStatus.PARTIAL,
                                reason="" if verified else "Remote readback differs from the approved publication")

    def record_write_intent(self, namespace: str, key: ActionKey, revision: int) -> None:
        """Record that destination preconditions were verified immediately before remote write."""
        with self._transaction() as db:
            updated = db.execute(
                "UPDATE publications SET write_intent = 1 "
                "WHERE namespace = ? AND action = ? AND revision = ? AND status = ?",
                (namespace, key.action_id, revision, PublicationStatus.WRITING),
            ).rowcount
            if updated != 1:
                raise _conflict("Publication state changed before remote write")

    def has_write_intent(self, namespace: str, key: ActionKey) -> bool:
        """Return whether the active writer passed destination preconditions before crashing."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT write_intent FROM publications WHERE namespace = ? AND action = ?",
                (namespace, key.action_id),
            ).fetchone()
            return bool(row and row["write_intent"])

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
        with self._delivery_lock() as acquired:
            if acquired:
                return self._deliver_locked(namespace, key, publisher)
            job = self.get(namespace, key)
            if job.status in {PublicationStatus.AWAITING_APPROVAL, PublicationStatus.REJECTED}:
                job.plan()
            return job

    @contextmanager
    def _delivery_lock(self) -> Iterator[bool]:
        with open(str(Path(self.path).resolve()) + ".delivery.lock", "a", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def _deliver_locked(self, namespace: str, key: ActionKey, publisher: Publisher) -> PublicationJob:
        with self._transaction() as db:
            job = self._get(db, namespace, key)
            if job.status in {PublicationStatus.AWAITING_APPROVAL, PublicationStatus.REJECTED}:
                job.plan()  # Raises the typed approval refusal.
            if job.status == PublicationStatus.APPROVED:
                job = self._update(db, job, PublicationStatus.WRITING)
                write = True
            else:
                write = False
                if job.status == PublicationStatus.WRITING:
                    job = self._update(db, job, PublicationStatus.UNKNOWN,
                                       reason="The write was interrupted before a receipt was recorded")
        if not write:
            if job.status == PublicationStatus.UNKNOWN:
                return self._recover(publisher, job)
            return self._verify(publisher, job) if job.status == PublicationStatus.VERIFYING else job
        try:
            receipt = publisher.publish(job.plan(), key)
            job = self.record_write(job, receipt)
        except ProtocolError as error:
            if error.code == ErrorCode.PROTOCOL_REV_CONFLICT:
                status, reason = PublicationStatus.CONFLICT, error.detail.message
            elif error.detail.retryable or error.code == ErrorCode.EXECUTION_UNKNOWN:
                status, reason = PublicationStatus.UNKNOWN, "The remote write could not be confirmed"
            else:
                # The adapter refused before writing. Retain the approval for diagnosis and retry.
                status, reason = PublicationStatus.APPROVED, error.detail.message
            return self._write_failure(namespace, key, job, status, reason)
        except OSError:
            return self._write_failure(namespace, key, job, PublicationStatus.UNKNOWN,
                                       "The remote write could not be confirmed")
        return self._verify(publisher, job) if job.status == PublicationStatus.VERIFYING else job

    def _write_failure(
        self, namespace: str, key: ActionKey, job: PublicationJob, status: PublicationStatus, reason: str,
    ) -> PublicationJob:
        with self._transaction() as db:
            current = self._get(db, namespace, key)
            if current.revision != job.revision:
                return current
            return self._update(db, current, status, reason=reason)

    def _recover(self, publisher: Publisher, job: PublicationJob) -> PublicationJob:
        reconcile = getattr(publisher, "reconcile_publication", None)
        if not callable(reconcile):
            return job
        try:
            receipt = reconcile(job)
        except OSError:
            return job
        except ProtocolError as error:
            if error.code != ErrorCode.PROTOCOL_REV_CONFLICT:
                return job
            receipt = None
            status, reason = PublicationStatus.CONFLICT, error.detail.message
        else:
            if receipt is None:
                return job
            expected = job.draft.target
            if (receipt.target.connector_id, receipt.target.namespace_id, receipt.digest) != (
                expected.connector_id, expected.namespace_id, job.draft.content_ref.sha256,
            ) or (job.draft.preview.page_id is not None and receipt.target.remote_id != expected.remote_id):
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Reconciliation receipt is outside the approved scope")
            status, reason = PublicationStatus.VERIFYING, ""
        with self._transaction() as db:
            current = self._get(db, job.draft.target.namespace_id, job.key)
            if current.revision != job.revision:
                return current
            current = self._update(db, job, status, receipt=receipt, reason=reason)
        return self._verify(publisher, current) if receipt is not None else current

    def reconcile_write(self, namespace: str, key: ActionKey, revision: int) -> PublicationJob:
        """After a worker is confirmed gone, enable read-only remote reconciliation."""
        with self._delivery_lock() as acquired, self._transaction() as db:
            if not acquired:
                raise _conflict("A publication delivery is still active")
            job = self._get(db, namespace, key)
            if job.revision != revision or job.status != PublicationStatus.WRITING:
                raise _conflict("Publication state changed")
            return self._update(db, job, PublicationStatus.UNKNOWN,
                                reason="The write was interrupted before a receipt was recorded")

    def drain(self, namespace: str, publisher: Publisher) -> tuple[PublicationJob, ...]:
        pending = {PublicationStatus.APPROVED, PublicationStatus.WRITING,
                   PublicationStatus.VERIFYING, PublicationStatus.UNKNOWN}
        return tuple(self.deliver(namespace, job.key, publisher)
                     for job in self.jobs(namespace) if job.status in pending)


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
        if settled.status == PublicationStatus.PARTIAL:
            raise ProtocolError(
                ErrorCode.EXECUTION_UNKNOWN, settled.reason or "Publication readback could not be verified",
            )
        if settled.status in {PublicationStatus.UNKNOWN, PublicationStatus.VERIFYING, PublicationStatus.WRITING}:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Publication readback is pending", retryable=True)
        if settled.status != PublicationStatus.PUBLISHED or settled.receipt is None:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, settled.reason or "Publication did not settle")
        return settled.receipt

    def readback(self, target: PublicationTarget) -> ReadbackReceipt:
        return self.inner.readback(target)
