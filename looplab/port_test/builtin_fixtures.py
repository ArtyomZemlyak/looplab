"""Disposable dependencies for testing the production port adapters."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import os
import re
import sqlite3
import sys
from typing import TYPE_CHECKING
from uuid import uuid4

from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

from .contracts import ContractFixtures

if TYPE_CHECKING:
    from looplab.adapters.authority.postgres_store import PostgresConnection


@dataclass(frozen=True, slots=True)
class AdapterFixture:
    """A factory can provide components plus pre-provisioned fixture inputs."""

    adapter: object
    fixtures: ContractFixtures
    environment: str = ""


@dataclass(frozen=True, slots=True)
class FixtureWorkspace:
    root: Path
    namespace: str
    cleanup: ExitStack

    @property
    def owner(self) -> d.AccessContext:
        return d.AccessContext("port-test-owner", self.namespace, self.namespace, "owner")


@dataclass(frozen=True, slots=True)
class BuiltinFactory:
    port: str
    build: Callable[[FixtureWorkspace], AdapterFixture]


def sqlite_authority(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.authority.sqlite_store import SQLiteAuthorityStore

    store = SQLiteAuthorityStore(work.root / "authority.sqlite", volatile_demo=True)
    return AdapterFixture(store, ContractFixtures())


class _PostgresModelCursor:
    """Model the DBAPI boundary for adapter retries when no server is configured."""

    def __init__(self, cursor: sqlite3.Cursor) -> None:
        self._cursor = cursor
        self.fetchone = cursor.fetchone
        self.fetchall = cursor.fetchall
        self.close = cursor.close

    def execute(self, sql: str, parameters: tuple[object, ...] = ()) -> None:
        if sql.startswith("SET TRANSACTION ISOLATION LEVEL"):
            sql = "BEGIN" if sql.endswith("READ ONLY") else "BEGIN IMMEDIATE"
        elif sql == "SELECT pg_advisory_xact_lock(%s)":
            sql, parameters = "SELECT 1", ()
        elif sql == "SET LOCAL synchronous_commit = 'on'":
            # The model's SQLite database uses full synchronous commits.
            sql = "SELECT 1"
        elif sql == "ALTER TABLE journal_events ALTER COLUMN seq DROP IDENTITY":
            # SQLite already permits an explicit value on an autoincrement key.
            sql = "SELECT 1"
        else:
            sql = re.sub(
                r"^ALTER TABLE (\w+) ADD FOREIGN KEY \((\w+)\) REFERENCES (\w+)\(kind_id\)$",
                r"ALTER TABLE \1 ADD COLUMN registered_kind TEXT GENERATED ALWAYS AS (\2) "
                r"VIRTUAL REFERENCES \3(kind_id)",
                sql,
            ).replace("BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
                      "INTEGER PRIMARY KEY AUTOINCREMENT")
            if parameters:
                sql = sql.replace("%s", "?").replace("%%", "%")
        self._cursor.execute(sql, parameters)


class _PostgresModelConnection:
    def __init__(self, path: Path) -> None:
        db = sqlite3.connect(path, isolation_level=None)
        configured = False
        try:
            with closing(db.cursor()) as cursor:
                cursor.execute("PRAGMA foreign_keys = ON")
            configured = True
        finally:
            if not configured:
                db.close()
        self._db = db
        self.commit = db.commit
        self.rollback = db.rollback
        self.close = db.close

    def cursor(self) -> _PostgresModelCursor:
        return _PostgresModelCursor(self._db.cursor())


def postgres_authority(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.authority.postgres_store import PostgresAuthorityStore

    dsn = os.getenv("LOOPLAB_PORT_TEST_POSTGRES_DSN")
    fixtures = ContractFixtures(retry_serialization=True)
    if not dsn:
        store = PostgresAuthorityStore(
            lambda: _PostgresModelConnection(work.root / "postgres-model.sqlite"),
            retry_delay_s=0, clock=lambda: datetime.now(timezone.utc),
        )
        return AdapterFixture(store, fixtures, "PostgreSQL adapter with offline DBAPI model")

    import psycopg
    from psycopg import sql

    schema = sql.Identifier(f"looplab_port_test_{uuid4().hex}")
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))

    def drop_schema() -> None:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

    work.cleanup.callback(drop_schema)

    def connect() -> PostgresConnection:
        connection = psycopg.connect(dsn, autocommit=True)
        configured = False
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql.SQL("SET search_path TO {}").format(schema))
            connection.autocommit = False
            configured = True
        finally:
            if not configured:
                connection.close()
        return connection

    return AdapterFixture(PostgresAuthorityStore(connect), fixtures, "Live PostgreSQL in a disposable schema")


def _knowledge_events(namespace: str, owner: str) -> tuple[d.AuthorityEvent, ...]:
    def entity(entity_id: str, title: str, acl: str) -> d.JSONMap:
        return {"entity": {
            "type_id": "Concept", "entity_id": entity_id, "canonical_title": title,
            "domain_ids": ["search", "embeddings", "recsys"], "acl_policy_id": acl,
        }}

    def grant(acl: str, principal: str, permission: str) -> d.JSONMap:
        return {"acl_grant": {"acl_policy_id": acl, "principal_pattern": principal, "permission": permission}}

    payloads = (
        grant("default", "*", "read"), grant("default", owner, "sync"), grant("owner_only", owner, "read"),
        entity("port-test-concept", "Shared Concept", "default"),
        entity("port-test-secret", "port-test-private-alias", "owner_only"),
        entity("entity", "Sync Entity", "default"),
    )
    return tuple(
        d.AuthorityEvent(f"{namespace}:graph:{seq}", namespace, "project", owner, payload, seq=seq)
        for seq, payload in enumerate(payloads, start=2)
    )


def sqlite_knowledge(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.knowledge.sqlite_kg import SQLiteKnowledgeStore

    store = work.cleanup.enter_context(SQLiteKnowledgeStore(work.root / "knowledge.sqlite"))
    return AdapterFixture(store, ContractFixtures(
        knowledge_events=lambda namespace: _knowledge_events(namespace, work.owner.principal_id),
    ))


def markdown_sync(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.knowledge.sync_connectors import MarkdownWikiKnowledgeSync

    knowledge = sqlite_knowledge(work)
    store = knowledge.adapter
    namespace, owner = work.namespace, work.owner
    events = knowledge.fixtures.knowledge_events(namespace)
    store.apply(d.ProjectionBatch(namespace, events, d.ProjectionWatermark(namespace, events[-1].seq)),
                store.watermark(namespace))
    target = d.PublicationTarget("port-test", "concepts/entity.md", namespace)
    sync = work.cleanup.enter_context(closing(MarkdownWikiKnowledgeSync(
        work.root / "wiki", store, owner, connector_id=target.connector_id, state_path=work.root / "sync.sqlite",
    )))

    def render(_namespace: str, entity_id: str, body: str) -> str:
        watermark = store.watermark(namespace)
        seq = watermark.last_authority_seq + 1
        event = d.AuthorityEvent(f"{namespace}:sync:{seq}", namespace, "project", owner.principal_id, {
            "entity": {"type_id": "Concept", "entity_id": entity_id, "canonical_title": "Sync Entity",
                       "summary_text": body, "domain_ids": ["search"], "acl_policy_id": "default"},
        }, seq=seq)
        store.apply(d.ProjectionBatch(namespace, (event,), d.ProjectionWatermark(namespace, seq)), watermark)
        return sync.export_intent(entity_id, target).content

    return AdapterFixture(sync, ContractFixtures(sync_remote_id=target.remote_id, sync_render=render))


def local_cas(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore

    store = LocalCASArtifactStore(work.root / "cas")

    def corrupt(ref: d.ArtifactRef, _access: d.AccessContext) -> None:
        blob = store.cas.blob_path(ref.sha256)
        blob.chmod(0o600)
        blob.write_bytes(b"corrupted backing bytes")

    return AdapterFixture(store, ContractFixtures(corrupt_blob=corrupt))


def local_compute(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.compute.local_process import LocalProcessBackend

    stage = d.StageSpec("test", "eval", (sys.executable, "-c", "print('port-test')"),
                        cwd=str(work.root), timeout_s=5)
    compute = LocalProcessBackend(work.root / "processes")
    work.cleanup.callback(compute.recover_orphans, reap=True)
    return AdapterFixture(compute, ContractFixtures(stage=stage))


def gang_allocator(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.compute.accelerators import LocalInventoryProvider
    from looplab.adapters.compute.allocator import GangResourceAllocator

    allocator = work.cleanup.enter_context(closing(GangResourceAllocator(
        LocalInventoryProvider(), database=work.root / "allocator.sqlite", store_incarnation=lambda: work.namespace,
    )))
    return AdapterFixture(allocator, ContractFixtures(
        resources=d.ResourceSpec(exclusive=True), bind_reservation=allocator.bind_execution,
    ))


def profile_isolation(_work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.isolation.profiles import ProfileIsolationProvider

    return AdapterFixture(ProfileIsolationProvider(), ContractFixtures())


def exec_agents(_work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.agents.exec_backend import BackendRegistry, BackendSpec, ExecBackend

    backend = BackendSpec(command=(sys.executable, "-c", "import json; print(json.dumps(dict(verified=True)))"),
                          family="fixture", models=("fixture",), prompt_stdin=False)
    return AdapterFixture(ExecBackend(BackendRegistry({"fixture": backend})), ContractFixtures(
        provider="fixture", model="fixture",
    ))


def wave_pool(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.agents.worker_pool import WorkerPool

    agent = exec_agents(work)
    pool = WorkerPool(agent.adapter, min_families=1)

    def wait(ref: d.WaveRef) -> d.WaveReceipt:
        return pool.wait(ref, timeout=5)

    return AdapterFixture(pool, ContractFixtures(provider=agent.fixtures.provider, model=agent.fixtures.model,
                                                  await_wave=wait))


def mlflow_sink(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.delivery.mlflow_sink import FileTracker, MLflowSink

    sink = MLflowSink(work.root / "spool.sqlite")
    tracker = FileTracker(work.root / "events.jsonl")

    def drain() -> None:
        sink.drain(tracker)

    return AdapterFixture(sink, ContractFixtures(drain_delivery=drain), "MLflow spool with a local file tracker")


def outbox_publisher(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.adapters.delivery import (
        ApprovalSelection, ConfluencePublisher, FencedPublisher, Page, PublicationDraft,
        PublicationOutbox, PublicationPhase, PublicationPreview,
    )

    class LocalPages:
        page: Page | None = None

        def get(self, page_id: str) -> Page | None:
            return self.page if self.page and self.page.page_id == page_id else None

        def find(self, space: str, title: str) -> Page | None:
            return self.page if self.page and (self.page.space, self.page.title) == (space, title) else None

        def write(self, preview: PublicationPreview, storage: str, base_version: str | None,
                  _key: d.ActionKey) -> Page:
            current = self.find(preview.space, preview.title)
            if base_version != (current.version if current else None):
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Fixture page changed")
            version = str(int(current.version) + 1) if current else "1"
            from looplab.adapters.delivery.confluence_plugin import publication_action_marker
            self.page = Page("page-1", preview.space, preview.title, version, storage,
                             preview.expected_parent_id, publication_action_marker(_key))
            return self.page

    outbox = PublicationOutbox(work.root / "publications.sqlite")
    target = d.PublicationTarget("confluence", "page-1", work.namespace)
    content = b"<p>Port contract report</p>"
    ref = d.ArtifactRef(sha256(content).hexdigest())
    draft = PublicationDraft(target, PublicationPreview("PORT", "Report", None), ref, PublicationPhase.POST_RUN)
    job = outbox.enqueue(draft, d.ActionKey(f"{work.namespace}:publish"))
    approved = outbox.approve(ApprovalSelection(job.key, job.revision, draft.digest), work.owner)

    def read_blob(blob: d.ArtifactRef, namespace: str) -> bytes:
        if (blob, namespace) != (ref, work.namespace):
            raise KeyError(blob)
        return content

    inner = ConfluencePublisher(outbox, LocalPages(), read_blob, connector_id=target.connector_id,
                                namespace_id=work.namespace)
    return AdapterFixture(FencedPublisher(outbox, inner), ContractFixtures(
        connector_id=target.connector_id, publication_remote_id=target.remote_id,
        publication_content=content, approval_ref=approved.approval_ref,
    ), "Publication outbox with a local versioned page endpoint")


def sqlite_blades(work: FixtureWorkspace) -> AdapterFixture:
    from looplab.blades import SQLiteBladeRegistry, parse_manifest

    registry = work.cleanup.enter_context(SQLiteBladeRegistry(work.root / "blades.sqlite"))
    manifest = parse_manifest("""
api_version: looplab.blade/v1
id: port.test.blade
version: 1.0.0
kind: port-test-kind
authority_tier: non_authority
on: {events: [port-test.started]}
enforcement: advisory
origin: {type: incident, ref: 'issue:port-test'}
selftest:
  positive: [{input: {bad: true}, expected: fail}]
  negative: [{input: {bad: false}, expected: pass}]
implementation: {adapter: python-pure, entry: 'fixture:run', digest: 'DIGEST'}
""".replace("DIGEST", sha256(b"port-test blade").hexdigest()))
    bundle = d.VerifiedBundle(manifest, d.ArtifactRef(manifest.manifest_digest))
    owner = d.OwnerGrant(work.owner)
    registry.register_kind(manifest.kind, "fixture:schema", owner)
    revision = registry.install(bundle, owner)
    registry.bind_runner(revision, lambda task: d.AcceptanceReceipt(not task.context["bad"], "fixture"), owner)
    return AdapterFixture(registry, ContractFixtures(blade_bundle=bundle))
