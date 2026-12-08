"""Default local composition root wiring all concrete LoopLab 2.0 adapters."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from looplab_v2 import create_kernel
from looplab_v2.adapters.agents.exec_backend import BackendRegistry, ExecBackend
from looplab_v2.adapters.agents.worker_pool import WorkerPool
from looplab_v2.adapters.artifacts.local_cas import LocalCASArtifactStore
from looplab_v2.adapters.authority.sqlite_store import SQLiteAuthorityStore
from looplab_v2.adapters.compute.accelerators import InventoryProvider, LocalInventoryProvider
from looplab_v2.adapters.compute.allocator import GangResourceAllocator
from looplab_v2.adapters.compute.local_process import LocalProcessBackend
from looplab_v2.adapters.delivery.mlflow_sink import MLflowSink
from looplab_v2.adapters.delivery.outbox_publisher import PublicationOutbox
from looplab_v2.adapters.isolation.backends import L0CooperativeBoundary, L1SupervisedBoundary
from looplab_v2.adapters.isolation.profiles import BoundaryBackend, ProfileIsolationProvider
from looplab_v2.adapters.knowledge.sqlite_kg import SQLiteKnowledgeStore
from looplab_v2.adapters.knowledge.sync_connectors import MarkdownWikiKnowledgeSync
from looplab_v2.blades.dispatcher import BladeDispatcher
from looplab_v2.blades.registry import FixtureLoader, SQLiteBladeRegistry
from looplab_v2.core.policy import PRESETS
from looplab_v2.core.ports import Publisher
from looplab_v2.core.service import KernelService
from looplab_v2.packs.builtin_blades import apply_preset, install_builtin_packs
from looplab_v2.protocol import dto as d
from looplab_v2.runtime.supervisor import RuntimeSupervisor, SupervisorTickReport
from looplab_v2.web.approval_controls import human_acceptance

if TYPE_CHECKING:
    from fastapi import FastAPI
    from looplab_v2.clients.http_server import HeaderAuth
    from looplab_v2.web.app import Director


@dataclass
class LocalRuntime:
    """Coherent local LoopLab 2.0 runtime backed by concrete durable adapters."""

    state_dir: Path
    namespace_id: str
    owner: d.AccessContext
    authority: SQLiteAuthorityStore
    knowledge: SQLiteKnowledgeStore
    knowledge_sync: MarkdownWikiKnowledgeSync
    artifacts: LocalCASArtifactStore
    allocator: GangResourceAllocator
    compute: LocalProcessBackend
    isolation: ProfileIsolationProvider
    agent: ExecBackend
    waves: WorkerPool
    event_sink: MLflowSink
    publications: PublicationOutbox
    blades: SQLiteBladeRegistry
    dispatcher: BladeDispatcher
    supervisor: RuntimeSupervisor
    service: KernelService

    def tick(self) -> SupervisorTickReport:
        """Advance projection, blade dispatch, outbox delivery, and stage reconciliation once."""
        return self.supervisor.tick()

    def apply_preset(
        self, preset: str, *, policy: d.PolicySnapshot | None = None, actor: d.OwnerGrant | None = None,
    ) -> tuple[d.FrozenManifest, ...]:
        """Switch built-in pack enforcement to the named preset for the active policy."""
        return apply_preset(self.blades, preset, policy=policy, actor=actor or d.OwnerGrant(self.owner))

    def sync_knowledge(self, access: d.AccessContext, *, limit: int = 500) -> d.ProjectionReceipt:
        """Project newly committed authority events into the local knowledge graph."""
        expected = self.knowledge.watermark(access.namespace_id)
        total = 0
        current = expected
        while True:
            page = self.authority.events(d.Cursor(current.last_authority_seq), limit, access)
            if not page.items:
                return d.ProjectionReceipt(current, total)
            target = d.ProjectionWatermark(access.namespace_id, page.items[-1].seq)
            receipt = self.knowledge.apply(d.ProjectionBatch(access.namespace_id, page.items, target), current)
            total += receipt.applied
            current = receipt.watermark
            if page.next_cursor is None:
                return d.ProjectionReceipt(current, total)

    def create_http_app(self, *, auth: HeaderAuth | None = None) -> FastAPI:
        from looplab_v2.clients.http_server import create_app

        return create_app(self.service, auth=auth)

    def create_web_app(
        self, *, auth: HeaderAuth | None = None, director: Director | None = None,
        attempt_detail: Callable[[d.Attempt, d.AccessContext], Mapping] | None = None,
        approve_obligation: Callable[[d.Obligation, d.AccessContext, Mapping], object] | None = None,
    ) -> FastAPI:
        from looplab_v2.web.app import create_app

        return create_app(
            self.service, auth=auth, director=director, publications=self.publications,
            attempt_detail=attempt_detail, approve_obligation=approve_obligation,
        )

    def close(self) -> None:
        with suppress(Exception):  # noqa: BLE001 — stop background supervisor before closing SQLite handles
            self.supervisor.stop(timeout_s=2.0)
        for resource in (self.knowledge_sync, self.knowledge, self.allocator, self.blades):
            close = getattr(resource, "close", None)
            if callable(close):
                with suppress(Exception):  # noqa: BLE001 — close all remaining durable handles
                    close()

    def __enter__(self) -> LocalRuntime:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def build_local_runtime(
    state_dir: str | Path, *, namespace_id: str = "local", owner_principal: str = "local-owner",
    preset: str | None = "classic-ml-fast", install_packs: bool = True,
    volatile_demo: bool = False, inventory_provider: InventoryProvider | None = None,
    prefetch_depth: int | None = None,
    isolation_backends: Mapping[d.IsolationContour, BoundaryBackend] | None = None,
    agent_registry: BackendRegistry | None = None, provider_limits: Mapping[str, int] | None = None,
    publisher: Publisher | None = None, wiki_dir: str | Path | None = None,
    fixture_loader: FixtureLoader | None = None,
    accept: Mapping[d.AcceptanceMode, Callable[[d.Obligation, d.JSONMap], d.AcceptanceReceipt]] | None = None,
    wait_for_change: Callable[[d.Cursor, float, d.AccessContext], None] | None = None,
) -> LocalRuntime:
    """Wire all concrete local adapters and return a runnable LocalRuntime."""
    root = Path(state_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)

    allocator_ref: list[GangResourceAllocator] = []

    def lookup_reservation(ref: d.ReservationRef) -> d.ReservationReceipt | None:
        return allocator_ref[0].lookup_reservation(ref) if allocator_ref else None

    authority = SQLiteAuthorityStore(
        root / "authority.sqlite", volatile_demo=volatile_demo, reservation_lookup=lookup_reservation,
    )
    incarnation = lambda: authority.health().store_incarnation_id  # noqa: E731

    default_owner = d.AccessContext(owner_principal, namespace_id, owner_principal, "owner")
    knowledge = SQLiteKnowledgeStore(root / "knowledge.sqlite")
    knowledge.grant_access(namespace_id, owner_principal)
    knowledge_sync = MarkdownWikiKnowledgeSync(
        wiki_dir if wiki_dir is not None else root / "wiki",
        knowledge,
        default_owner,
        state_path=root / "wiki_sync.sqlite",
    )
    artifacts = LocalCASArtifactStore(root / "artifacts")
    effective_prefetch = (
        prefetch_depth if prefetch_depth is not None
        else (PRESETS[preset].prefetch_depth if preset in PRESETS else 0)
    )
    allocator = GangResourceAllocator(
        inventory_provider if inventory_provider is not None else LocalInventoryProvider(),
        database=root / "allocator.sqlite",
        prefetch_depth=effective_prefetch,
        store_incarnation=incarnation,
    )
    allocator_ref.append(allocator)
    compute = LocalProcessBackend(root / "processes", allocator=allocator, store_incarnation=incarnation)
    isolation_dir = root / "isolation"
    isolation_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    boundaries: dict[d.IsolationContour, BoundaryBackend] = {
        d.IsolationContour.L0: L0CooperativeBoundary(),
        d.IsolationContour.L1: L1SupervisedBoundary(root=isolation_dir),
    }
    if isolation_backends:
        boundaries.update(isolation_backends)
    isolation = ProfileIsolationProvider(boundaries)
    agent = ExecBackend(agent_registry)
    waves = WorkerPool(agent, provider_limits=provider_limits)
    event_sink = MLflowSink(root / "mlflow_spool")
    publications = PublicationOutbox(root / "publications.sqlite")
    blades = SQLiteBladeRegistry(root / "blades.sqlite", fixture_loader=fixture_loader)
    if install_packs and preset is not None:
        install_builtin_packs(blades, preset=preset, actor=d.OwnerGrant(default_owner))
    dispatcher = BladeDispatcher(blades)

    verifiers = {d.AcceptanceMode.HUMAN_APPROVAL: human_acceptance, **(accept or {})}
    service = create_kernel(
        authority,
        knowledge=knowledge,
        knowledge_sync=knowledge_sync,
        artifacts=artifacts,
        compute=compute,
        allocator=allocator,
        isolation=isolation,
        agent=agent,
        waves=waves,
        event_sink=event_sink,
        publisher=publisher,
        blades=blades,
        accept=verifiers,
        wait_for_change=wait_for_change,
    )
    supervisor = RuntimeSupervisor(
        service,
        default_owner,
        state_path=root / "supervisor.sqlite",
        dispatcher=dispatcher,
        publications=publications,
    )
    return LocalRuntime(
        state_dir=root,
        namespace_id=namespace_id,
        owner=default_owner,
        authority=authority,
        knowledge=knowledge,
        knowledge_sync=knowledge_sync,
        artifacts=artifacts,
        allocator=allocator,
        compute=compute,
        isolation=isolation,
        agent=agent,
        waves=waves,
        event_sink=event_sink,
        publications=publications,
        blades=blades,
        dispatcher=dispatcher,
        supervisor=supervisor,
        service=service,
    )


__all__ = ["LocalRuntime", "build_local_runtime"]
