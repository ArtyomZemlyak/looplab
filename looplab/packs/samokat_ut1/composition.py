"""Opt-in deployment composition for explicitly selected studies."""

from collections.abc import Callable, Mapping
from pathlib import Path

from looplab.bootstrap import LocalRuntime, build_local_runtime
from looplab.packs.builtin_blades import apply_preset
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError, refuse_admission

from . import BLADE_GUARD, Services, guard_verifier, register
from .reporting_governance import RegistryJournal


def build_runtime(
    state_dir: Path, *, studies: frozenset[str], services: Services | Callable[[LocalRuntime], Services],
    registries: Mapping[str, RegistryJournal] | None = None,
    open_evaluators: Mapping[str, tuple[str, ...]] | None = None, **runtime_options,
) -> LocalRuntime:
    """Select the pack on named studies only and pin its manifests before admission."""
    if not studies:
        raise ValueError("Select the studies on which to activate the pack")
    registries = dict(registries or {})
    if not registries.keys() <= studies:
        raise ValueError("Register research journals only for selected studies")
    preset = "heavy-gpu-ddp"

    def configure(registry, owner) -> Callable[[d.Study], tuple[d.FrozenManifest, ...]]:
        def resolve(study: d.Study) -> tuple[d.FrozenManifest, ...]:
            base = apply_preset(registry, study.preset_id, actor=owner)
            if study.study_id not in studies:
                return base
            if study.preset_id != preset:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Selected studies must use the heavy-gpu-ddp preset")
            revision = d.ProtocolRevision(study.study_id, study.protocol_rev, "", "")
            policy = d.PolicySnapshot(revision)
            return (*base, *(registry.activate(selection, policy, owner) for selection in selections))
        return resolve

    extra = dict(runtime_options.pop("accept", {}))
    builtin_verifier = extra.get(d.AcceptanceMode.BLADE_RECEIPT)
    inherited_admission = runtime_options.pop("validate_admission", None)

    def validate_admission(study: d.Study, experiment: d.Experiment, stages: tuple[d.StageSpec, ...]) -> None:
        journal = registries.get(study.study_id)
        if journal is not None and any(stage.resources.accelerator_count for stage in stages):
            _, projected = journal.snapshot()
            for entry in projected["kill_list_registry"].values():
                if (entry["state"] == "ACTIVE" and entry["scope"] in {"global", experiment.scope_key}
                    and entry.get("fingerprint") == experiment.fingerprint):
                    raise refuse_admission(entry["id"], entry["evidence"][0], "The accepted registry holds this design")
        if inherited_admission is not None:
            inherited_admission(study, experiment, stages)

    def verify_guards(obligation: d.Obligation, payload: d.JSONMap) -> d.AcceptanceReceipt:
        if obligation.envelope.context.get("blade_id") == BLADE_GUARD:
            return verify_pack_guard(obligation, payload)
        if builtin_verifier is not None:
            return builtin_verifier(obligation, payload)
        return d.AcceptanceReceipt(False, retryable=True, reason="The built-in guard needs a trusted verifier")

    extra[d.AcceptanceMode.BLADE_RECEIPT] = verify_guards
    runtime = build_local_runtime(
        state_dir, preset=preset, allocator_aging_s=0, configure_blades=configure,
        open_evaluators=open_evaluators, accept=extra, validate_admission=validate_admission, **runtime_options,
    )
    try:
        configured = services(runtime) if callable(services) else services
        verify_pack_guard = guard_verifier(configured)
        selections = register(runtime.blades, d.OwnerGrant(runtime.owner), services=configured)
        for study, journal in registries.items():
            journal.project(runtime.knowledge, runtime.owner, study=study)
    except Exception:
        runtime.close()
        raise
    return runtime
