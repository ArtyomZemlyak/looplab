"""Default local composition root wiring all concrete LoopLab 2.0 adapters."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from functools import cache
from pathlib import Path
import os
from typing import TYPE_CHECKING

from looplab import create_kernel
from looplab.adapters.agents.exec_backend import BackendRegistry, ExecBackend
from looplab.adapters.agents.worker_pool import WorkerPool
from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
from looplab.adapters.artifacts.parquet_store import ParquetStore
from looplab.adapters.authority.sqlite_store import SQLiteAuthorityStore, check_local_filesystem
from looplab.adapters.compute.accelerators import InventoryProvider, LocalInventoryProvider
from looplab.adapters.compute.allocator import GangResourceAllocator
from looplab.adapters.compute.local_process import LocalProcessBackend
from looplab.adapters.delivery.mlflow_sink import MLflowSink
from looplab.adapters.delivery.outbox_publisher import PublicationOutbox
from looplab.adapters.isolation.backends import L0CooperativeBoundary, L1SupervisedBoundary
from looplab.adapters.isolation.profiles import BoundaryBackend, ProfileIsolationProvider
from looplab.adapters.knowledge.sqlite_kg import SQLiteKnowledgeStore
from looplab.adapters.knowledge.sync_connectors import MarkdownWikiKnowledgeSync
from looplab.blades.dispatcher import BladeDispatcher
from looplab.blades.registry import FixtureLoader, SQLiteBladeRegistry
from looplab.core.policy import PRESETS
from looplab.core.ports import Publisher
from looplab.core.service import KernelService
from looplab.packs.builtin_blades import apply_preset, install_builtin_packs
from looplab.protocol import dto as d
from looplab.runtime.acceptance import SchemaReadbackVerifier, WaveManifestVerifier
from looplab.runtime.managed_stage import ManagedStageFiles
from looplab.runtime.paired_comparison import LocalComparison
from looplab.runtime.project_config import ProjectConfig, discover_project_config
from looplab.runtime.supervisor import RuntimeSupervisor, SupervisorTickReport
from looplab.web.approval_controls import human_acceptance

if TYPE_CHECKING:
    from fastapi import FastAPI
    from looplab.clients.http_server import HeaderAuth
    from looplab.web.app import Director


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
    schema_verifier: SchemaReadbackVerifier | None = None
    stage_files: ManagedStageFiles | None = None
    project_config: ProjectConfig | None = None
    external_pack_errors: tuple[dict[str, str], ...] = ()

    def register_schema(self, schema_ref: str, schema: Mapping[str, object]) -> None:
        """Register a named JSON Schema on the local SCHEMA_READBACK acceptance verifier."""
        if self.schema_verifier is None:
            raise RuntimeError("No schema readback verifier is attached to this runtime")
        self.schema_verifier.register(schema_ref, schema)

    def register_report_validator(
        self,
        schema_ref: str,
        validator: Callable[[d.Obligation, Mapping[str, object]], d.AcceptanceReceipt | Mapping[str, object] | None],
    ) -> None:
        """Register a deterministic project validator invoked during SCHEMA_READBACK acceptance."""
        if self.schema_verifier is None:
            raise RuntimeError("No schema readback verifier is attached to this runtime")
        self.schema_verifier.register_validator(schema_ref, validator)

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
        from looplab.clients.http_server import create_app

        app = create_app(self.service, auth=auth)
        app.state.external_pack_errors = self.external_pack_errors
        return app

    def create_web_app(
        self, *, auth: HeaderAuth | None = None, director: Director | None = None,
        attempt_detail: Callable[[d.Attempt, d.AccessContext], Mapping] | None = None,
        approve_obligation: Callable[[d.Obligation, d.AccessContext, Mapping], object] | None = None,
    ) -> FastAPI:
        from looplab.web.app import create_app

        app = create_app(
            self.service, auth=auth, director=director, publications=self.publications,
            attempt_detail=attempt_detail, approve_obligation=approve_obligation, run_blade=self.supervisor.run_blade,
        )
        app.state.external_pack_errors = self.external_pack_errors
        return app

    def close(self) -> None:
        """Stop background work before closing every persistent adapter handle."""
        if not self.supervisor.stop(timeout_s=2.0):
            raise TimeoutError("The runtime supervisor is still draining; call close again after it stops")
        with ExitStack() as cleanup:
            cleanup.callback(self.blades.close)
            cleanup.callback(self.allocator.close)
            cleanup.callback(self.knowledge.close)
            cleanup.callback(self.knowledge_sync.close)

    def __enter__(self) -> LocalRuntime:
        """Return the constructed runtime for use in a context manager."""
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _build_knowledge(
    root: Path, owner: d.AccessContext, wiki_dir: str | Path | None, cleanup: ExitStack, incarnation: str,
) -> tuple[SQLiteKnowledgeStore, MarkdownWikiKnowledgeSync]:
    """Open the knowledge store and its wiki journal, registering both for rollback."""
    # A restored journal can reuse sequence numbers with different content.
    # Preserve the old projection and rebuild into the current generation.
    knowledge = SQLiteKnowledgeStore(root / f"knowledge-{incarnation}.sqlite")
    cleanup.callback(knowledge.close)
    knowledge.grant_access(owner.namespace_id, owner.principal_id)
    sync = MarkdownWikiKnowledgeSync(
        wiki_dir if wiki_dir is not None else root / "wiki",
        knowledge, owner, state_path=root / "wiki_sync.sqlite",
    )
    cleanup.callback(sync.close)
    return knowledge, sync


def _install_external_packs(runtime: LocalRuntime) -> tuple[dict[str, str], ...]:
    """Invoke external domain pack installers registered via `entry_points(group='looplab.packs')`."""
    from importlib.metadata import entry_points

    errors: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    eps = sorted(entry_points(group="looplab.packs"), key=lambda ep: (ep.name, ep.value))
    for ep in eps:
        identity = (ep.name, ep.value)
        if identity in seen:
            continue
        seen.add(identity)
        try:
            target = ep.load()
            installer = target if callable(target) else getattr(target, "install", None)
            if callable(installer):
                installer(runtime)
        except Exception as exc:  # noqa: BLE001 — broken external pack must not break runtime bootstrap
            errors.append({"pack": ep.name, "entry_point": ep.value, "error": f"{type(exc).__name__}: {exc}"})
    return tuple(errors)


def _build_isolation(
    root: Path, overrides: Mapping[d.IsolationContour, BoundaryBackend] | None,
) -> ProfileIsolationProvider:
    """Create the standard local contours and apply operator-supplied backends."""
    isolation_dir = root / "isolation"
    isolation_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    boundaries: dict[d.IsolationContour, BoundaryBackend] = {
        d.IsolationContour.L0: L0CooperativeBoundary(),
        d.IsolationContour.L1: L1SupervisedBoundary(root=isolation_dir),
    }
    if overrides:
        boundaries.update(overrides)
    return ProfileIsolationProvider(boundaries, state_dir=isolation_dir / ".boundaries")


def build_local_runtime(
    state_dir: str | Path, *, namespace_id: str = "local", owner_principal: str = "local-owner",
    preset: str | None = "classic-ml-fast", install_packs: bool = True,
    volatile_demo: bool = False, inventory_provider: InventoryProvider | None = None,
    prefetch_depth: int | None = None, allocator_path: str | Path | None = None, allocator_aging_s: float = 30,
    isolation_backends: Mapping[d.IsolationContour, BoundaryBackend] | None = None,
    agent_registry: BackendRegistry | None = None, provider_limits: Mapping[str, int] | None = None,
    publisher: Publisher | None = None, wiki_dir: str | Path | None = None,
    publisher_factory: Callable[[PublicationOutbox, LocalCASArtifactStore, d.AccessContext], Publisher] | None = None,
    validate_admission: Callable[[d.Study, d.Experiment, tuple[d.StageSpec, ...]], None] | None = None,
    fixture_loader: FixtureLoader | None = None,
    accept: Mapping[d.AcceptanceMode, Callable[[d.Obligation, d.JSONMap], d.AcceptanceReceipt]] | None = None,
    open_evaluators: Mapping[str, tuple[str, ...]] | None = None,
    workspace: str | Path | None = None,
    configure_blades: Callable[
        [SQLiteBladeRegistry, d.OwnerGrant], Callable[[d.Study], tuple[d.FrozenManifest, ...]],
    ] | None = None,
    verify_protected: Callable[[d.ProtectedAdmission | d.ProtectedDisclosure], bool] | None = None,
    protected_execution: Callable[[d.Attempt, tuple[d.StageSpec, ...], d.AccessContext], None] | None = None,
    wait_for_change: Callable[[d.Cursor, float, d.AccessContext], None] | None = None,
) -> LocalRuntime:
    """Wire all concrete local adapters and return a runnable LocalRuntime."""
    if publisher is not None and publisher_factory is not None:
        raise ValueError("Configure a publisher or its factory once")
    root = Path(state_dir).resolve()
    check_local_filesystem(root, volatile_demo=volatile_demo)
    root.mkdir(parents=True, exist_ok=True)

    allocator: GangResourceAllocator | None = None

    def lookup_reservation(ref: d.ReservationRef) -> d.ReservationReceipt | None:
        return allocator.lookup_reservation(ref) if allocator is not None else None

    def incarnation() -> str:
        return authority.health().store_incarnation_id

    authority = SQLiteAuthorityStore(
        root / "authority.sqlite", volatile_demo=volatile_demo, reservation_lookup=lookup_reservation,
    )
    default_owner = d.AccessContext(owner_principal, namespace_id, owner_principal, "owner")
    effective_prefetch = (
        prefetch_depth if prefetch_depth is not None
        else (PRESETS[preset].prefetch_depth if preset in PRESETS else 0)
    )

    with ExitStack() as cleanup:
        knowledge, knowledge_sync = _build_knowledge(root, default_owner, wiki_dir, cleanup, incarnation())
        artifacts = LocalCASArtifactStore(root / "artifacts")
        if allocator_path is None:
            configured_allocator = os.getenv("LOOPLAB_ALLOCATOR_PATH")
            allocator_path = (
                Path(configured_allocator).resolve()
                if configured_allocator and inventory_provider is None and not volatile_demo
                else root / "allocator.sqlite"
            )
        if str(allocator_path) != ":memory:":
            allocator_file = Path(allocator_path).resolve()
            check_local_filesystem(allocator_file.parent, volatile_demo=volatile_demo)
            allocator_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            allocator_path = allocator_file
        inventory = inventory_provider
        if inventory is None:
            inventory = LocalInventoryProvider(accelerators=() if volatile_demo else None)
        allocator = GangResourceAllocator(
            inventory, database=allocator_path, prefetch_depth=effective_prefetch, store_incarnation=incarnation,
            aging_s=allocator_aging_s,
        )
        cleanup.callback(allocator.close)
        compute = LocalProcessBackend(root / "processes", allocator=allocator, store_incarnation=incarnation)
        isolation = _build_isolation(root, isolation_backends)
        agent = ExecBackend(agent_registry, state_path=root / "agent_invocations.sqlite")
        waves = WorkerPool(agent, provider_limits=provider_limits, state_path=root / "waves.sqlite")
        event_sink = MLflowSink(root / "mlflow_spool")
        publications = PublicationOutbox(root / "publications.sqlite")
        if publisher_factory is not None:
            publisher = publisher_factory(publications, artifacts, default_owner)
        blades = SQLiteBladeRegistry(root / "blades.sqlite", fixture_loader=fixture_loader)
        cleanup.callback(blades.close)
        if install_packs and preset is not None:
            install_builtin_packs(blades, preset=preset, actor=d.OwnerGrant(default_owner))
        dispatcher = BladeDispatcher(blades)
        project_dir_raw = workspace if workspace is not None else os.getenv("LOOPLAB_PROJECT_DIR")
        project_config = (
            discover_project_config(Path(project_dir_raw))
            if project_dir_raw is not None and str(project_dir_raw).strip()
            else None
        )
        merged_open_evaluators: dict[str, tuple[str, ...]] = {}
        if project_config is not None:
            merged_open_evaluators.update(project_config.open_evaluators)
        if open_evaluators:
            merged_open_evaluators.update(open_evaluators)
        stage_files = ManagedStageFiles(
            root / "stage-work", artifacts, protected_execution=protected_execution,
            open_evaluators=merged_open_evaluators or None,
            open_evaluator_specs=project_config.evaluator_specs if project_config is not None else None,
        )
        resolve_blades = (
            (lambda study: apply_preset(blades, study.preset_id if study.preset_id in PRESETS else "classic-ml-fast",
                                        actor=d.OwnerGrant(default_owner)))
            if install_packs and preset is not None else None
        )

        if configure_blades is not None:
            resolve_blades = configure_blades(blades, d.OwnerGrant(default_owner))

        schema_verifier = SchemaReadbackVerifier(artifacts, default_owner)
        wave_verifier = WaveManifestVerifier(waves, artifacts, default_owner)
        verifiers = {
            d.AcceptanceMode.HUMAN_APPROVAL: human_acceptance,
            d.AcceptanceMode.KERNEL_RECOMPUTE: LocalComparison(authority, ParquetStore(artifacts), default_owner),
            d.AcceptanceMode.SCHEMA_READBACK: schema_verifier,
            d.AcceptanceMode.WAVE_MANIFEST: wave_verifier,
            **(accept or {}),
        }
        service = create_kernel(
            authority, knowledge=knowledge, knowledge_sync=knowledge_sync, artifacts=artifacts, compute=compute,
            allocator=allocator, isolation=isolation, agent=agent, waves=waves, event_sink=event_sink,
            publisher=publisher, blades=blades, accept=verifiers, wait_for_change=wait_for_change,
            validate_execution=stage_files.validate, validate_admission=validate_admission,
            verify_fidelity=stage_files.verify_fidelity,
            resolve_blades=resolve_blades, verify_protected=verify_protected,
        )
        supervisor = RuntimeSupervisor(
            service, default_owner, state_path=root / "supervisor.sqlite",
            dispatcher=dispatcher, publications=publications, stage_files=stage_files,
        )
        service.publication_preview = supervisor.publication_preview
        @cache
        def legacy_positions() -> tuple[int, ...]:
            return authority.legacy_public_positions(namespace_id)

        def translate(position: int) -> int:
            return bisect_right(legacy_positions(), position) if position > 0 else position

        knowledge.migrate_feed_cursor(namespace_id, translate)
        supervisor.migrate_feed_cursor(translate)
        runtime = LocalRuntime(
            state_dir=root, namespace_id=namespace_id, owner=default_owner, authority=authority, knowledge=knowledge,
            knowledge_sync=knowledge_sync, artifacts=artifacts, allocator=allocator, compute=compute,
            isolation=isolation, agent=agent, waves=waves, event_sink=event_sink, publications=publications,
            blades=blades, dispatcher=dispatcher, supervisor=supervisor, service=service,
            schema_verifier=schema_verifier, stage_files=stage_files, project_config=project_config,
        )
        if install_packs:
            runtime.external_pack_errors = _install_external_packs(runtime)
        cleanup.pop_all()
        return runtime


__all__ = ["LocalRuntime", "build_local_runtime"]
