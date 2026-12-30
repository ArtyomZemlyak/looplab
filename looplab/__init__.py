"""LoopLab 2.0 scientific authority and adapter contracts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from looplab.core.ports import (
    AgentBackend, ArtifactStore, AuthorityStore, BladeRegistry, ComputeBackend,
    EventSink, IsolationProvider, KnowledgeStore, KnowledgeSync, Publisher,
    ResourceAllocator, WaveExecutor,
)
from looplab.core.service import KernelService
from looplab.protocol.dto import (
    AcceptanceMode, AcceptanceReceipt, AccessContext, Attempt, AuthoritySnapshot, Cursor, Experiment, FrozenManifest,
    JSONMap, Obligation, ProtectedAdmission, ProtectedDisclosure, StageRun, StageSpec, Study,
)

if TYPE_CHECKING:
    from looplab.bootstrap import LocalRuntime

__version__ = "2.7.3"


def create_kernel(
    authority: AuthorityStore, *, knowledge: KnowledgeStore | None = None,
    knowledge_sync: KnowledgeSync | None = None, artifacts: ArtifactStore | None = None,
    compute: ComputeBackend | None = None, allocator: ResourceAllocator | None = None,
    isolation: IsolationProvider | None = None, agent: AgentBackend | None = None,
    waves: WaveExecutor | None = None, event_sink: EventSink | None = None,
    publisher: Publisher | None = None, blades: BladeRegistry | None = None,
    accept: Mapping[AcceptanceMode, Callable[[Obligation, JSONMap], AcceptanceReceipt]] | None = None,
    wait_for_change: Callable[[Cursor, float, AccessContext], None] | None = None,
    validate_execution: Callable[[Attempt, tuple[StageSpec, ...], AccessContext], None] | None = None,
    validate_admission: Callable[[Study, Experiment, tuple[StageSpec, ...]], None] | None = None,
    verify_fidelity: Callable[[Attempt, StageRun, AccessContext], JSONMap] | None = None,
    verify_protected: Callable[[ProtectedAdmission | ProtectedDisclosure], bool] | None = None,
    resolve_blades: Callable[[Study], tuple[FrozenManifest, ...]] | None = None,
    build_report_bundle: Callable[[AuthoritySnapshot, str, AccessContext], tuple[str, JSONMap]] | None = None,
    reporting_config: Mapping[str, object] | None = None,
    record_external_publication: Callable[[Study, Obligation, AcceptanceReceipt], None] | None = None,
    list_external_publications: Callable[[str, str | None], tuple[JSONMap, ...]] | None = None,
) -> KernelService:
    """Compose the kernel with the frozen rules and the application's port adapters."""
    from looplab.core import leases, meter, policy, state_machine
    from looplab.core.service import KernelRules, KernelService

    return KernelService(
        authority, rules=KernelRules(leases, meter, policy, state_machine), knowledge=knowledge,
        knowledge_sync=knowledge_sync, artifacts=artifacts, compute=compute, allocator=allocator,
        isolation=isolation, agent=agent, waves=waves, event_sink=event_sink, publisher=publisher,
        blades=blades, accept=accept, wait_for_change=wait_for_change,
        validate_execution=validate_execution, validate_admission=validate_admission,
        resolve_blades=resolve_blades, verify_protected=verify_protected, verify_fidelity=verify_fidelity,
        build_report_bundle=build_report_bundle, reporting_config=reporting_config,
        record_external_publication=record_external_publication,
        list_external_publications=list_external_publications,
    )


def build_local_runtime(state_dir: str | Path, **kwargs: Any) -> LocalRuntime:
    """Build a default local runtime wired with concrete durable adapters."""
    from looplab.bootstrap import build_local_runtime as _build

    return _build(state_dir, **kwargs)


__all__ = ["__version__", "build_local_runtime", "create_kernel"]
