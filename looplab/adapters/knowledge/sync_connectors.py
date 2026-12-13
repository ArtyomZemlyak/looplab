"""Bidirectional editorial sync with version checks and durable conflict history.

Pull enumerates readable pages. Call import_revision to apply a pulled revision.
Export reads the graph through export_intent. Confluence pushes require approval
of the exact batch and action key shown by preview. Remote clients must provide
an atomic version comparison and honor the action key on write retries.
"""

from __future__ import annotations
import json
import os
import re
import sqlite3

import stat
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from threading import RLock
from typing import Any, Literal, Protocol, Self, overload

import yaml
from yaml.nodes import MappingNode

from looplab.adapters.sqlite import connect as connect_journal
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

from .sqlite_kg import SQLiteKnowledgeStore, _access, _conflict, _invalid, _json, _strings, _text

_MAX_BYTES = 2 * 1024 * 1024
_WIKILINK = re.compile(r"\[\[([^\[\]\n]+)\]\]")
_SYNC_TYPES = {"Concept", "Lesson", "Problem"}
_PushStatus = Literal["create", "update", "unchanged", "conflict"]
_JOURNAL = """
CREATE TABLE IF NOT EXISTS actions (
    scope TEXT NOT NULL, action_id TEXT NOT NULL, digest TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0, receipt TEXT,
    PRIMARY KEY (scope, action_id)
);
CREATE TABLE IF NOT EXISTS conflicts (
    scope TEXT NOT NULL, conflict_id TEXT NOT NULL, body TEXT NOT NULL,
    resolution TEXT, resolution_action_id TEXT,
    PRIMARY KEY (scope, conflict_id)
);
"""


@dataclass(frozen=True, slots=True)
class SyncPreview:
    target: d.PublicationTarget
    title: str
    space: str | None
    current_version: str | None
    proposed_digest: str
    status: str


@dataclass(frozen=True, slots=True)
class SyncConflict:
    conflict_id: str
    target: d.PublicationTarget
    entity_id: str
    reason: str
    base_digest: str | None
    local_digest: str | None
    remote_version: str | None
    remote_digest: str | None
    resolution: str | None = None
    resolution_action_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConfluencePage:
    """A stable page reference, actual title, version, and editable KB document."""

    page_id: str
    title: str
    version: str
    content: str


@dataclass(frozen=True, slots=True)
class _PushPlan:
    intent: d.SyncIntent
    title: str
    local_digest: str
    proposed_digest: str
    current: d.RemoteRevision | None
    status: _PushStatus


class ConfluenceClient(Protocol):
    """Transport for one configured space. Page IDs may be client-stable creation keys."""

    def list_pages(self, space: str) -> Iterable[ConfluencePage]: ...
    def get_page(self, space: str, page_id: str) -> ConfluencePage | None: ...
    def put_page(
        self, space: str, page_id: str, *, title: str, content: str,
        expected_version: str | None, action_id: str,
    ) -> ConfluencePage: ...


class _FrontmatterLoader(yaml.SafeLoader):
    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[str, Any]:
        keys = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node)
            if type(key) is not str or key in keys:
                raise yaml.YAMLError("Frontmatter keys must be distinct strings")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def _document_aliases(value: object, kind: str) -> tuple[dict[str, str], ...]:
    """Validate alias identities and normalize them into a stable order."""
    if not isinstance(value, (tuple, list)) or (value and kind != "Concept"):
        raise _invalid("Aliases must be a list and belong to a concept")
    aliases: dict[tuple[str, str], dict[str, str]] = {}
    for alias in value:
        alias = {"alias_text": alias} if isinstance(alias, str) else alias
        if not isinstance(alias, dict):
            raise _invalid("A concept alias must be a string or mapping")
        text = _text(alias.get("alias_text"), "alias_text")
        language = _text(alias.get("language", "en"), "language")
        scope = _text(alias.get("scope_ref", "*"), "scope_ref")
        if (text, language) in aliases:
            raise _invalid("Duplicate concept alias")
        aliases[text, language] = {"alias_text": text, "language": language, "scope_ref": scope}
    return tuple(aliases[key] for key in sorted(aliases))


def _document_facts(value: object, kind: str) -> dict[str, Any]:
    """Validate editorial facts and apply the defaults for their entity type."""
    defaults = {
        "Concept": {},
        "Lesson": {"direction_assessment": "INCONCLUSIVE", "implementation_status": "VALID_IMPL",
                   "applicability_scope": {}, "evidence_refs": []},
        "Problem": {"state": None, "severity": "medium", "resolution_criteria": None, "evidence_refs": []},
    }[kind]
    if not isinstance(value, dict) or value.keys() - defaults.keys():
        raise _invalid("Invalid knowledge base facts")
    facts = {**defaults, **value}
    if "evidence_refs" in facts:
        facts["evidence_refs"] = _strings(facts["evidence_refs"], "evidence_refs")
    if kind == "Problem" and facts["state"] not in {"PROVEN", "PARTIALLY_MITIGATED", "RESOLVED"}:
        raise _invalid("Only proven problems can sync to a knowledge base")
    return json.loads(_json(facts))


@overload
def _document(content: str, *, unmanaged_ok: Literal[False] = False) -> dict[str, Any]: ...


@overload
def _document(content: str, *, unmanaged_ok: bool) -> dict[str, Any] | None: ...


def _document(content: str, *, unmanaged_ok: bool = False) -> dict[str, Any] | None:
    try:
        if not isinstance(content, str) or len(content.encode("utf-8")) > _MAX_BYTES:
            raise _invalid("Knowledge document exceeds the supported size")
    except UnicodeEncodeError as error:
        raise _invalid("Knowledge document must use UTF-8") from error
    lines = content.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        if unmanaged_ok:
            return None
        raise _invalid("Knowledge document requires YAML frontmatter")
    end = next((index for index, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if end is None:
        raise _invalid("Knowledge document has unterminated frontmatter")
    try:
        metadata = yaml.load("".join(lines[1:end]), Loader=_FrontmatterLoader)
        if unmanaged_ok and (not isinstance(metadata, dict) or "namespace_id" not in metadata):
            return None
        if not isinstance(metadata, dict):
            raise _invalid("Knowledge frontmatter requires a mapping")
        result = {field: _text(metadata.get(field), field)
                  for field in ("namespace_id", "entity_id", "type_id", "title")}
        kind = result["type_id"]
        if kind not in _SYNC_TYPES:
            raise _invalid("Knowledge base supports concepts, lessons, and proven problems")
        aliases = _document_aliases(metadata.get("aliases", ()), kind)
        facts = _document_facts(metadata.get("facts", {}), kind)
        return {
            **result, "body": "".join(lines[end + 1:]),
            "domain_ids": tuple(sorted(_strings(metadata.get("domain_ids", ()), "domain_ids"))),
            "aliases": aliases, "facts": facts,
        }
    except (yaml.YAMLError, TypeError, ValueError, RecursionError):
        raise _invalid("Invalid knowledge document frontmatter") from None


def _render(document: dict[str, Any]) -> str:
    metadata = {key: value for key, value in document.items() if key != "body" and value}
    frontmatter = yaml.safe_dump(d.to_wire(metadata), allow_unicode=True, sort_keys=True)
    return f"---\n{frontmatter}---\n{document['body']}"


def _revision(target: d.PublicationTarget, version: str, content: str) -> d.RemoteRevision:
    return d.RemoteRevision(target, version, d.content_digest(content), content)


def _receipt(raw: str) -> d.SyncReceipt:
    row = json.loads(raw)
    revisions = tuple(d.RemoteRevision(d.PublicationTarget(**item["target"]), item["version"], item["digest"],
                                       item["content"]) for item in row["revisions"])
    return d.SyncReceipt(revisions, tuple(d.PublicationTarget(**item) for item in row["conflicts"]))


class _KnowledgeBaseSync(ABC):
    requires_approval = False
    space: str | None = None

    def __init__(
        self, store: SQLiteKnowledgeStore, access: d.AccessContext, *, connector_id: str,
        location: str, default_acl_policy_id: str, state_path: str | Path | None,
    ) -> None:
        _access(access.namespace_id, access)
        self.store = store
        self.access = access
        self.connector_id = _text(connector_id, "connector_id")
        self.default_acl_policy_id = _text(default_acl_policy_id, "default_acl_policy_id")
        self._scope = d.content_digest((connector_id, location, access.namespace_id))
        if state_path is None:
            state_path = ":memory:" if store.path == ":memory:" else str(Path(store.path).resolve()) + ".sync.sqlite"
        self._lock = RLock()
        with ExitStack() as cleanup:
            self._journal = connect_journal(state_path, isolation_level=None, check_same_thread=False)
            cleanup.callback(self._journal.close)
            self._journal.row_factory = sqlite3.Row
            self._journal.execute("PRAGMA journal_mode = WAL")
            self._journal.executescript(_JOURNAL)
            cleanup.pop_all()

    def close(self) -> None:
        """Close the connector journal after any active transaction finishes."""
        with self._lock:
            self._journal.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _state(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._journal.execute("BEGIN IMMEDIATE")
            try:
                yield self._journal
                self._journal.commit()
            finally:
                if self._journal.in_transaction:
                    self._journal.rollback()

    def capabilities(self) -> dict[str, bool]:
        return {"pull": True, "push": True, "readback": True, "optimistic_versions": True,
                "conflicts": True, "dry_run": True, "approval_required": self.requires_approval}

    def _target(self, target: d.PublicationTarget) -> None:
        _access(target.namespace_id, self.access)
        if target.connector_id != self.connector_id:
            raise _invalid("Publication target belongs to another connector")
        _text(target.remote_id, "remote_id")

    @abstractmethod
    def _read(self, target: d.PublicationTarget) -> d.RemoteRevision | None:
        raise NotImplementedError

    @abstractmethod
    def _list(self) -> Iterable[d.RemoteRevision]:
        raise NotImplementedError

    @abstractmethod
    def _write(self, intent: d.SyncIntent, title: str, action_id: str) -> None:
        raise NotImplementedError

    def _local(
        self, db: sqlite3.Connection, entity_id: str, *, write: bool = False,
    ) -> tuple[dict[str, Any] | None, str | None]:
        row = self.store._editorial_entity(db, self.access, entity_id, self.default_acl_policy_id, write=write)
        if row is None:
            return None, None
        document = self.store._editorial_snapshot(db, self.access, row)
        return document, d.content_digest(document)

    @overload
    def _remote_document(
        self, revision: d.RemoteRevision, *, unmanaged_ok: Literal[False] = False,
    ) -> dict[str, Any]: ...

    @overload
    def _remote_document(self, revision: d.RemoteRevision, *, unmanaged_ok: bool) -> dict[str, Any] | None: ...

    def _remote_document(self, revision: d.RemoteRevision, *, unmanaged_ok: bool = False) -> dict[str, Any] | None:
        if revision.content is None or revision.digest != d.content_digest(revision.content):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Knowledge page readback has an invalid digest")
        document = _document(revision.content, unmanaged_ok=unmanaged_ok)
        if document is not None and document["namespace_id"] != revision.target.namespace_id:
            if unmanaged_ok:
                return None
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Remote knowledge page is unavailable")
        return document

    def pull(self, cursor: d.SyncCursor | None, limit: int, access: d.AccessContext) -> d.ChangePage:
        _access(self.access.namespace_id, access)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise _invalid("Sync pagination requires a positive limit")
        fence = d.content_digest((self._scope, access.principal_id))
        try:
            after = "" if cursor is None else json.loads(cursor.token)
            if cursor is not None:
                if type(after) is not list or len(after) != 2 or after[0] != fence or type(after[1]) is not str:
                    raise ValueError
                after = after[1]
        except (ValueError, TypeError):
            raise _invalid("Sync cursor is invalid for this principal and connector") from None

        visible: list[d.RemoteRevision] = []
        with self.store._transaction() as db:
            for revision in sorted(self._list(), key=lambda row: row.target.remote_id):
                if revision.target.remote_id <= after:
                    continue
                try:
                    document = self._remote_document(revision, unmanaged_ok=True)
                    if document is None:
                        continue
                    for actor in (self.access, access):
                        self._authorize_remote(db, actor, revision.target, document["entity_id"])
                except ProtocolError as error:
                    if error.code not in {ErrorCode.FORBIDDEN_CAPABILITY, ErrorCode.INVALID_REQUEST}:
                        raise
                    continue
                visible.append(revision)
                if len(visible) > limit:
                    break
        next_cursor = None
        if len(visible) > limit:
            next_cursor = d.SyncCursor(_json((fence, visible[limit - 1].target.remote_id)))
        return d.ChangePage(tuple(visible[:limit]), next_cursor)

    def readback(self, target: d.PublicationTarget) -> d.RemoteRevision:
        self._target(target)
        revision = self._read(target)
        if revision is None:
            raise _invalid("Remote knowledge page is unavailable")
        document = self._remote_document(revision)
        with self.store._transaction() as db:
            self._authorize_remote(db, self.access, target, document["entity_id"])
        return revision

    def _authorize_remote(
        self, db: sqlite3.Connection, access: d.AccessContext, target: d.PublicationTarget, entity_id: str,
    ) -> None:
        link = self.store._sync_link(db, target, self._scope)
        if link is not None:
            self.store._editorial_entity(db, access, link["entity_id"], self.default_acl_policy_id, write=False)
            if link["entity_id"] != entity_id:
                raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Remote knowledge page is unavailable")
        self.store._editorial_entity(db, access, entity_id, self.default_acl_policy_id, write=False)

    def export_intent(self, entity_id: str, target: d.PublicationTarget) -> d.SyncIntent:
        self._target(target)
        with self.store._transaction() as db:
            document, _ = self._local(db, entity_id)
            if document is None:
                raise _invalid("Knowledge entity is unavailable")
            link = self.store._sync_link(db, target, self._scope)
            if link is not None and link["entity_id"] != entity_id:
                raise _conflict("A sync target cannot change entity identity")
            return d.SyncIntent(target, entity_id, link["remote_version"] if link else None,
                                link["base_digest"] if link else None, _render(document))

    def _publication_remote(self, revision: d.RemoteRevision, entity_id: str) -> d.RemoteRevision | None:
        """Return a version only when the remote page has the expected managed identity."""
        try:
            document = self._remote_document(revision, unmanaged_ok=True)
        except ProtocolError as error:
            if error.code != ErrorCode.INVALID_REQUEST:
                raise
            return None
        return revision if document is not None and document["entity_id"] == entity_id else None

    def _check_push(self, db: sqlite3.Connection, intent: d.SyncIntent) -> _PushPlan:
        """Validate local content and classify the proposed remote operation."""
        document, local_digest = self._local(db, intent.entity_id)
        if document is None or local_digest is None:
            raise _invalid("Knowledge entity is unavailable")
        proposed = _document(intent.content)
        if d.content_digest(proposed) != local_digest:
            raise _conflict("Publication content no longer matches the current knowledge entity")
        link = self.store._sync_link(db, intent.target, self._scope)
        if link is not None and link["entity_id"] != intent.entity_id:
            raise _conflict("A sync target cannot change entity identity")
        current = self._read(intent.target)
        proposed_digest = d.content_digest(intent.content)
        status: _PushStatus
        if current is None:
            status = "create" if intent.base_version is None else "conflict"
        else:
            current = self._publication_remote(current, intent.entity_id)
            if current is None:
                status = "conflict"
            elif current.digest == proposed_digest:
                status = "unchanged"
            elif (intent.base_version, intent.base_digest) == (current.version, current.digest):
                status = "update"
            else:
                status = "conflict"
        return _PushPlan(intent, document["title"], local_digest, proposed_digest, current, status)

    def _validate_batch(self, batch: d.EditorialBatch) -> None:
        seen = set()
        for intent in batch.intents:
            self._target(intent.target)
            if intent.target in seen:
                raise _invalid("A sync batch must use distinct publication targets")
            seen.add(intent.target)
            if (intent.base_version is None) != (intent.base_digest is None):
                raise _invalid("A sync base requires both the version and the digest")

    def preview(self, batch: d.EditorialBatch) -> tuple[SyncPreview, ...]:
        """Read-only plan showing the exact target and current optimistic version."""
        self._validate_batch(batch)
        with self.store._transaction() as db:
            results = []
            for intent in batch.intents:
                plan = self._check_push(db, intent)
                results.append(SyncPreview(
                    intent.target, plan.title, self.space, plan.current.version if plan.current else None,
                    plan.proposed_digest, plan.status,
                ))
            return tuple(results)

    def approve(self, batch: d.EditorialBatch, key: d.ActionKey, access: d.AccessContext) -> tuple[SyncPreview, ...]:
        _access(self.access.namespace_id, access)
        if access.role != "owner":
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Only an owner can approve a publication")
        _text(key.action_id, "action_id")
        plan = self.preview(batch)
        with self._state() as state:
            self._action(state, key, batch)
            state.execute("UPDATE actions SET approved = 1 WHERE scope = ? AND action_id = ?",
                          (self._scope, key.action_id))
        return plan

    def _action(self, state: sqlite3.Connection, key: d.ActionKey, batch: d.EditorialBatch) -> sqlite3.Row:
        digest = d.content_digest(batch)
        state.execute("INSERT OR IGNORE INTO actions (scope, action_id, digest) VALUES (?, ?, ?)",
                      (self._scope, key.action_id, digest))
        row = state.execute("SELECT * FROM actions WHERE scope = ? AND action_id = ?",
                            (self._scope, key.action_id)).fetchone()
        if row["digest"] != digest:
            raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Sync action key is bound to another batch")
        return row

    def push(self, batch: d.EditorialBatch, key: d.ActionKey) -> d.SyncReceipt:
        self._validate_batch(batch)
        _text(key.action_id, "action_id")
        with self._state() as state:
            self._approved_action(state, batch, key)
        with self._state() as state, self.store._transaction(write=True) as db:
            return self._push(state, db, batch, key, self._approved_action(state, batch, key))

    def _approved_action(self, state: sqlite3.Connection, batch: d.EditorialBatch, key: d.ActionKey) -> sqlite3.Row:
        action = self._action(state, key, batch)
        if self.requires_approval and not action["approved"]:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "This publication batch needs owner approval")
        return action

    def _push(
        self, state: sqlite3.Connection, db: sqlite3.Connection, batch: d.EditorialBatch, key: d.ActionKey,
        action: sqlite3.Row,
    ) -> d.SyncReceipt:
        if action["receipt"]:
            for intent in batch.intents:
                self._local(db, intent.entity_id)  # Reapply grants before returning saved content.
            return _receipt(action["receipt"])

        revisions: list[d.RemoteRevision] = []
        conflicts: list[d.PublicationTarget] = []
        # Validate every intent before any external write.
        plans = [self._check_push(db, intent) for intent in batch.intents]
        for plan in plans:
            intent = plan.intent
            current, failure = self._publish(plan, key)
            if failure is not None:
                self._record_conflict(state, db, intent.target, intent.entity_id, failure,
                                      intent.base_digest, plan.local_digest, current)
                conflicts.append(intent.target)
                continue
            if current is None:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Publication completed without remote readback")
            self.store._record_sync(db, current, intent.entity_id, plan.local_digest, self._scope)
            revisions.append(current)
        receipt = d.SyncReceipt(tuple(revisions), tuple(conflicts))
        state.execute("UPDATE actions SET receipt = ? WHERE scope = ? AND action_id = ?",
                      (_json(receipt), self._scope, key.action_id))
        return receipt

    def _publish(self, plan: _PushPlan, key: d.ActionKey) -> tuple[d.RemoteRevision | None, str | None]:
        """Execute a planned write and verify its readback before recording success."""
        if plan.status == "conflict":
            return plan.current, "conflict"
        if plan.status == "unchanged":
            return plan.current, None
        intent = plan.intent
        action_id = d.content_digest((self._scope, key.action_id, intent.target))
        failure = None
        try:
            self._write(intent, plan.title, action_id)
        except ProtocolError as error:
            if error.code != ErrorCode.PROTOCOL_REV_CONFLICT:
                raise
            failure = "conflict"

        current = self._read(intent.target)
        if current is not None:
            current = self._publication_remote(current, intent.entity_id)
        if failure is None and (current is None or current.content != intent.content
                                or current.digest != plan.proposed_digest):
            failure = "readback_mismatch"
        return current, failure

    def _record_conflict(
        self, state: sqlite3.Connection, db: sqlite3.Connection, target: d.PublicationTarget, entity_id: str,
        reason: str, base_digest: str | None, local_digest: str | None, remote: d.RemoteRevision | None,
    ) -> SyncConflict:
        identity = (target, entity_id, reason, base_digest, local_digest,
                    remote.version if remote else None, remote.digest if remote else None)
        conflict = SyncConflict(d.content_digest(identity), *identity)
        state.execute("INSERT OR IGNORE INTO conflicts (scope, conflict_id, body) VALUES (?, ?, ?)",
                      (self._scope, conflict.conflict_id, _json(conflict)))
        db.execute("""
            UPDATE external_sync_links SET sync_state = 'CONFLICT'
            WHERE connector_scope = ? AND namespace_id = ? AND remote_id = ?
        """, (self._scope, target.namespace_id, target.remote_id))
        return conflict

    def _conflict_row(self, row: sqlite3.Row) -> SyncConflict:
        value = json.loads(row["body"])
        value["target"] = d.PublicationTarget(**value["target"])
        value.update(resolution=row["resolution"], resolution_action_id=row["resolution_action_id"])
        return SyncConflict(**value)

    def conflicts(self) -> tuple[SyncConflict, ...]:
        with self._state() as state, self.store._transaction() as db:
            conflicts = []
            for row in state.execute("SELECT * FROM conflicts WHERE scope = ? ORDER BY conflict_id", (self._scope,)):
                conflict = self._conflict_row(row)
                try:
                    self._local(db, conflict.entity_id)
                except ProtocolError as error:
                    if error.code != ErrorCode.FORBIDDEN_CAPABILITY:
                        raise
                    continue
                conflicts.append(conflict)
            return tuple(conflicts)

    def _wiki_targets(
        self, db: sqlite3.Connection, document: dict[str, Any], target: d.PublicationTarget,
    ) -> tuple[str, ...]:
        links = set()
        for value in _WIKILINK.findall(document["body"]):
            raw = value.split("|", 1)[0].split("#", 1)[0].strip().removesuffix(".md")
            if not raw:
                continue
            if self.store._entity(db, target.namespace_id, raw) is not None:
                links.add(raw)
                continue
            relative = (PurePosixPath(target.remote_id).parent / raw).as_posix()
            suffix = "/" + raw + ".md"
            ids = db.execute("""
                SELECT DISTINCT entity_id FROM external_sync_links
                WHERE connector_scope = ? AND namespace_id = ? AND (
                    remote_id IN (?, ?, ?, ?) OR (? = 1 AND substr(remote_id, -length(?)) = ?)
                ) LIMIT 2
            """, (self._scope, target.namespace_id, raw, raw + ".md", relative, relative + ".md",
                  "/" not in raw, suffix, suffix)).fetchall()
            if len(ids) == 1:
                links.add(ids[0][0])
        return tuple(sorted(links))

    def import_revision(self, revision: d.RemoteRevision) -> SyncConflict | None:
        """Apply a current pulled page or return a persistent conflict without changing the entity."""
        self._target(revision.target)
        with self._state() as state, self.store._transaction(write=True) as db:
            current = self._read(revision.target)
            if current is None or (revision.version, revision.digest) != (current.version, current.digest):
                raise _conflict("Remote knowledge page changed since pull")
            document = self._remote_document(current)
            self._authorize_remote(db, self.access, current.target, document["entity_id"])
            return self._import(state, db, current, document)

    def _import(
        self, state: sqlite3.Connection, db: sqlite3.Connection, revision: d.RemoteRevision,
        document: dict[str, Any], *, resolve_remote: bool = False,
    ) -> SyncConflict | None:
        entity_id = document["entity_id"]
        _, local_digest = self._local(db, entity_id, write=True)
        desired = d.content_digest(document)
        link = self.store._sync_link(db, revision.target, self._scope)
        if link is not None and link["entity_id"] != entity_id:
            raise _conflict("A sync target cannot change entity identity")
        if local_digest != desired and not resolve_remote:
            if link is None and local_digest is not None:
                return self._record_conflict(state, db, revision.target, entity_id, "unrelated_local_entity",
                                             None, local_digest, revision)
            if link is not None and local_digest != link["local_digest"]:
                if desired == link["local_digest"]:
                    self.store._record_sync(db, revision, entity_id, link["local_digest"], self._scope,
                                            local_dirty=True)
                    return None
                return self._record_conflict(state, db, revision.target, entity_id, "both_changed",
                                             link["base_digest"], local_digest, revision)
        wiki_targets = self._wiki_targets(db, document, revision.target)
        if local_digest != desired:
            # Keep a refused edit from leaving a partial editorial revision in the projection.
            db.execute("SAVEPOINT editorial")
            try:
                self.store._import_editorial(db, self.access, document, self.default_acl_policy_id, wiki_targets,
                                             self._scope)
            except ProtocolError as error:
                if error.code != ErrorCode.PROTOCOL_REV_CONFLICT:
                    raise
                db.execute("ROLLBACK TO editorial")
                db.execute("RELEASE editorial")
                return self._record_conflict(state, db, revision.target, entity_id, "protected_facts",
                                             link["base_digest"] if link else None, local_digest, revision)
            db.execute("RELEASE editorial")
            _, local_digest = self._local(db, entity_id)
        else:
            self.store._set_wikilinks(db, self.access, entity_id, wiki_targets, self._scope)
        self.store._record_sync(db, revision, entity_id, local_digest, self._scope)
        return None

    def _resolution(
        self, state: sqlite3.Connection, db: sqlite3.Connection, conflict_id: str, *,
        local_key: d.ActionKey | None = None,
    ) -> tuple[SyncConflict, dict[str, Any] | None, d.RemoteRevision | None]:
        row = state.execute("SELECT * FROM conflicts WHERE scope = ? AND conflict_id = ?",
                            (self._scope, conflict_id)).fetchone()
        if row is None:
            raise _invalid("Sync conflict is unavailable")
        conflict = self._conflict_row(row)
        local, digest = self._local(db, conflict.entity_id)
        if conflict.resolution:
            return conflict, local, None
        remote = self._read(conflict.target)
        remote_identity = (remote.version, remote.digest) if remote is not None else (None, None)
        if digest == conflict.local_digest and remote_identity == (conflict.remote_version, conflict.remote_digest):
            return conflict, local, remote
        if local_key and local and remote and digest == conflict.local_digest and remote.content == _render(local):
            action = state.execute("SELECT digest FROM actions WHERE scope = ? AND action_id = ?",
                                   (self._scope, local_key.action_id)).fetchone()
            if action and action["digest"] == d.content_digest(self._resolution_batch(conflict, local)):
                return conflict, local, remote
        raise _conflict("Sync conflict changed since it was recorded")

    def resolution_batch(self, conflict_id: str) -> d.EditorialBatch:
        """Build the exact push for a local-wins resolution, ready to preview and approve."""
        with self._state() as state, self.store._transaction() as db:
            conflict, local, _ = self._resolution(state, db, conflict_id)
            if local is None or conflict.resolution:
                raise _invalid("Sync conflict has no pending local resolution")
            return self._resolution_batch(conflict, local)

    @staticmethod
    def _resolution_batch(conflict: SyncConflict, local: dict[str, Any]) -> d.EditorialBatch:
        return d.EditorialBatch((d.SyncIntent(conflict.target, conflict.entity_id, conflict.remote_version,
                                             conflict.remote_digest, _render(local)),))

    def resolve_conflict(self, conflict_id: str, *, prefer: str, key: d.ActionKey) -> SyncConflict:
        _text(key.action_id, "action_id")
        if prefer not in {"local", "remote"}:
            raise _invalid("Choose a local or remote sync resolution")
        local_key = key if prefer == "local" else None
        if local_key:
            with self._state() as state, self.store._transaction() as db:
                conflict, local, _ = self._resolution(state, db, conflict_id, local_key=local_key)
                if local is not None and not conflict.resolution:
                    self._approved_action(state, self._resolution_batch(conflict, local), key)
        with self._state() as state, self.store._transaction(write=True) as db:
            conflict, local, remote = self._resolution(state, db, conflict_id, local_key=local_key)
            if conflict.resolution:
                if (conflict.resolution, conflict.resolution_action_id) == (prefer, key.action_id):
                    return conflict
                raise _conflict("Sync conflict already has a resolution")
            if prefer == "local" and local is not None:
                batch = self._resolution_batch(conflict, local)
                action = self._approved_action(state, batch, key)
                receipt = self._push(state, db, batch, key, action)
                if receipt.conflicts:
                    return conflict
                if action["receipt"] and receipt.revisions != (remote,):
                    raise _conflict("Saved publication no longer matches the remote page")
            elif prefer == "remote" and remote is not None:
                document = self._remote_document(remote)
                if document["entity_id"] != conflict.entity_id:
                    raise _conflict("A sync resolution cannot replace the bound entity identity")
                if self._import(state, db, remote, document, resolve_remote=True) is not None:
                    return conflict
            else:
                raise _invalid("The selected sync resolution has no content")
            state.execute("""
                UPDATE conflicts SET resolution = ?, resolution_action_id = ? WHERE scope = ? AND conflict_id = ?
            """, (prefer, key.action_id, self._scope, conflict_id))
            resolved = state.execute("SELECT * FROM conflicts WHERE scope = ? AND conflict_id = ?",
                                     (self._scope, conflict_id)).fetchone()
            return self._conflict_row(resolved)


class MarkdownWikiKnowledgeSync(_KnowledgeBaseSync):
    """Local Obsidian-compatible Markdown pages with atomic replacement."""

    def __init__(
        self, root: str | Path, store: SQLiteKnowledgeStore, access: d.AccessContext, *,
        connector_id: str = "obsidian", default_acl_policy_id: str = "default", state_path: str | Path | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        super().__init__(store, access, connector_id=connector_id, location=str(self.root),
                         default_acl_policy_id=default_acl_policy_id, state_path=state_path)

    def _path(self, target: d.PublicationTarget) -> Path:
        self._target(target)
        remote_id = target.remote_id
        path = PurePosixPath(remote_id)
        if (path.is_absolute() or path.suffix != ".md" or ".." in path.parts or path.as_posix() != remote_id
                or "\\" in remote_id or ":" in remote_id or any(part.startswith(".") for part in path.parts)):
            raise _invalid("Wiki targets must be relative Markdown paths")
        local = self.root.joinpath(*path.parts)
        if local.resolve() != local:
            raise _invalid("Wiki targets cannot traverse symbolic links")
        return local

    def _read(self, target: d.PublicationTarget) -> d.RemoteRevision | None:
        path = self._path(target)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _invalid("Wiki target is not a regular file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(_MAX_BYTES + 1)
        finally:
            os.close(fd)
        if len(raw) > _MAX_BYTES:
            raise _invalid("Knowledge document exceeds the supported size")
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise _invalid("Wiki Markdown must use UTF-8") from error
        digest = d.content_digest(content)
        return d.RemoteRevision(target, digest, digest, content)

    def _list(self) -> Iterable[d.RemoteRevision]:
        for path in self.root.rglob("*.md"):
            remote_id = path.relative_to(self.root).as_posix()
            target = d.PublicationTarget(self.connector_id, remote_id, self.access.namespace_id)
            try:
                revision = self._read(target)
            except ProtocolError as error:
                if error.code != ErrorCode.INVALID_REQUEST:
                    raise
                continue
            if revision is not None:
                yield revision

    def _write(self, intent: d.SyncIntent, title: str, action_id: str) -> None:
        path = self._path(intent.target)
        path.parent.mkdir(parents=True, exist_ok=True)
        staged = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", prefix=".looplab-", dir=path.parent, delete=False) as stream:
                staged = Path(stream.name)
                stream.write(intent.content.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            current = self._read(intent.target)
            if (current.version if current else None) != intent.base_version:
                raise _conflict("Wiki page changed before write")
            if current is None:
                try:
                    os.link(staged, path)
                except FileExistsError as error:
                    raise _conflict("Wiki page was created concurrently") from error
            else:
                os.replace(staged, path)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)


class ConfluenceKnowledgeSync(_KnowledgeBaseSync):
    """Confluence KB sync over an injected, space-scoped versioned client."""

    requires_approval = True

    def __init__(
        self, client: ConfluenceClient, store: SQLiteKnowledgeStore, access: d.AccessContext, *, space: str,
        connector_id: str = "confluence_kb", default_acl_policy_id: str = "default",
        state_path: str | Path | None = None,
    ) -> None:
        self.client = client
        self.space = _text(space, "space")
        super().__init__(store, access, connector_id=connector_id, location=self.space,
                         default_acl_policy_id=default_acl_policy_id, state_path=state_path)

    def _page_revision(self, page: ConfluencePage) -> d.RemoteRevision:
        target = d.PublicationTarget(self.connector_id, _text(page.page_id, "page_id"), self.access.namespace_id)
        title = _text(page.title, "page title")
        content = page.content
        try:
            document = _document(content, unmanaged_ok=True)
        except ProtocolError as error:
            if error.code != ErrorCode.INVALID_REQUEST:
                raise
            document = None
        if document is not None and document["title"] != title:
            content = _render({**document, "title": title})
        return _revision(target, _text(page.version, "version"), content)

    def _read(self, target: d.PublicationTarget) -> d.RemoteRevision | None:
        self._target(target)
        page = self.client.get_page(self.space, target.remote_id)
        if page is None:
            return None
        revision = self._page_revision(page)
        if revision.target != target:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Confluence readback does not match the requested page")
        return revision

    def _list(self) -> Iterable[d.RemoteRevision]:
        return (self._page_revision(page) for page in self.client.list_pages(self.space))

    def _write(self, intent: d.SyncIntent, title: str, action_id: str) -> None:
        page = self.client.put_page(self.space, intent.target.remote_id, title=title, content=intent.content,
                                    expected_version=intent.base_version, action_id=action_id)
        if (page.page_id, page.title) != (intent.target.remote_id, title):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Confluence acknowledged an unexpected target")
