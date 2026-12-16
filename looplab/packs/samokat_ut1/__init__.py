"""Opt-in pack for the chronological Unified-OneRec research pipeline."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from looplab.blades.registry import SQLiteBladeRegistry, parse_manifest
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

from . import ml_pipeline, reporting_governance, research_redteam

Runner = Callable[[d.TaskEnvelope], d.AcceptanceReceipt]
PACK = "samokat-ut1"
BLADE_GUARD = "ut1-cpu-guards"


@dataclass(frozen=True, slots=True)
class Services:
    """Owner-bound runners. Each returns a verified result from its private execution environment."""

    read_cpu_evidence: Callable[[str], Mapping | None]
    redteam: Runner
    literature: Runner
    reporting: Runner


def guard_verifier(
    services: Services, *, policy_for: Callable[[str], Mapping] | None = None,
) -> Callable[[d.Obligation, d.JSONMap], d.AcceptanceReceipt]:
    """Resolve staged guard evidence by frozen envelope identity, independently of the worker ACK."""
    def verify(obligation: d.Obligation, payload: d.JSONMap) -> d.AcceptanceReceipt:
        envelope = obligation.envelope
        if envelope.context.get("blade_id") != BLADE_GUARD or payload.get("input_digest") != envelope.input_digest:
            return d.AcceptanceReceipt(False, reason="Guard receipt does not bind this frozen stage")
        evidence = services.read_cpu_evidence(envelope.input_digest)
        if evidence is None or evidence.get("input_digest") != envelope.input_digest:
            return d.AcceptanceReceipt(False, retryable=True, reason="Current CPU evidence is unavailable")
        context = envelope.context
        if "source_digest" in context and (
            not context.get("source_ref") or context["source_ref"].get("sha256") != context["source_digest"]
            or evidence.get("source_digest") != context["source_digest"]
        ):
            return d.AcceptanceReceipt(False, reason="CPU guard did not verify the frozen source")
        policy = policy_for(context.get("applied_config_digest", "")) if policy_for else {}
        pinned = context.get("stage_policy_digest")
        if pinned and (not policy or d.content_digest(policy) != pinned):
            return d.AcceptanceReceipt(False, reason="Pinned CPU policy is missing or inconsistent")
        if context.get("source_ref") and not ml_pipeline.train_eval_contract_parity(
            evidence.get("train_contract"), evidence.get("eval_contract"),
        ):
            return d.AcceptanceReceipt(False, reason="Missing or inconsistent training and evaluation conditions")
        binding = policy.get("param_contract") or context.get("param_contract")
        expected = context.get("expected_manifest_sha256")
        param_manifest = evidence.get("param_manifest")
        if expected and (
            not binding or not isinstance(param_manifest, Mapping)
            or param_manifest.get("manifest_sha256") != expected
        ):
            return d.AcceptanceReceipt(False, reason="Unexpected parameter manifest")
        try:
            contract = (
                binding if isinstance(binding, ml_pipeline.ModelParamContract)
                else ml_pipeline.ModelParamContract(**binding) if isinstance(binding, Mapping)
                else None
            )
            if binding is not None and contract is None:
                return d.AcceptanceReceipt(False, reason="Malformed parameter contract binding")
        except (TypeError, ValueError):
            return d.AcceptanceReceipt(False, reason="Malformed parameter contract binding")
        return ml_pipeline.cpu_guards(
            evidence, param_contract=contract,
            require_packing_invariance=bool(policy.get("require_packing_invariance", False)),
            minimum_packing_units=policy.get("minimum_packing_units", 1), cart_cap=policy.get("cart_cap", 32),
        )
    return verify


def _cpu_runner(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    if envelope.protocol_rev == 0:
        evidence = _selftest_context()
        if envelope.context.get("selftest") != "positive":
            evidence["ddp_backend"] = "wrong"
        return ml_pipeline.cpu_guards(evidence)
    return ml_pipeline.cpu_guards(envelope.context)


def _selftest_context() -> d.JSONMap:
    digest = "f" * 64
    baseline = dict.fromkeys(("features", "candidates", "order", "prediction"), "before")
    cases = ("late_event", "future_label", "future_catalog", "future_join", "test_popularity", "gt_filter")
    tensor_names = [f"tensor-{index}" for index in range(465)]
    contract = {"event_order": "chronological", "max_input_length": 256, "max_output_length": 20,
                "readout": "topk", "vocabulary": "v1", "preprocessor": "v1", "cohort": "open"}
    return {
        "train_contract": contract, "eval_contract": dict(contract),
        "step_0": {"examples": ["a"], "max_abs": 0.0, "input_parity": True},
        "gloo_ranks": [
            {"rank": rank, "exit": 0, "samples": [rank], "weights_digest": digest, "gradient_digest": digest}
            for rank in range(2)
        ],
        "ddp_backend": "gloo", "frozen_steps": [dict.fromkeys(tensor_names, digest)] * 4,
        "frozen_tensor_names": tensor_names, "optimizer_tensors": ["updated"],
        "trainable_steps": [{"updated": "1" * 64}, {"updated": "2" * 64}],
        "frozen_gradients": [],
        "shared_storage": [], "head_intersections": [], "composition_case": True,
        "cart_cases": [{"before_size": 33, "after_size": 32, "future_hits": 0, "truncated_hits": 0}],
        "banned_cases": [{"eligible": 1, "banned": ["x"], "top5": ["y"]}],
        "causal_cases": [
            {"case": case, "cutoff": 1, "baseline": baseline, "future_mutated": baseline,
             "input_before": "original", "input_after": "intervention",
             "features": [{"event_time": 0, "available_time": 1, "scope": "allowed", "target_derived": False}]}
            for case in cases
        ],
    }


def install(
    registry: SQLiteBladeRegistry, policy: d.PolicySnapshot, actor: d.OwnerGrant, *, services: Services,
) -> tuple[d.FrozenManifest, ...]:
    """Install, run fixtures and activate the pack on one explicitly selected study revision."""
    selections = register(registry, actor, services=services)
    return tuple(registry.activate(selection, policy, actor) for selection in selections)


def register(
    registry: SQLiteBladeRegistry, actor: d.OwnerGrant, *, services: Services,
) -> tuple[d.BladeSelection, ...]:
    """Rebind executable adapters on startup before replaying pinned studies."""
    source = Path(__file__).parent
    code_digest = d.content_digest([
        (path.relative_to(source).as_posix(), sha256(path.read_bytes()).hexdigest())
        for path in sorted(source.rglob("*")) if path.is_file() and path.suffix in {".py", ".md"}
    ])
    bindings = (
        (BLADE_GUARD, "validator", {"events": ["attempt.snapshot_frozen"]}, _cpu_runner),
        ("ut1-redteam", "cognition", {"cron": research_redteam.CRON, "manual": True}, services.redteam),
        ("ut1-deep-research", "cognition", {"manual": True}, services.literature),
        ("ut1-reporting", "projector", {"manual": True}, services.reporting),
    )
    installed = []
    for blade_id, kind, triggers, runner in bindings:
        blocking = blade_id == BLADE_GUARD
        passing, failing = {"selftest": "positive"}, {"selftest": "negative"}
        manifest = parse_manifest(d.canonical_json({
            "api_version": "looplab.blade/v1", "id": blade_id, "version": "2.1.0",
            "authority_tier": "authority" if blocking else "non_authority",
            "pack": f"pack:{PACK}", "kind": kind, "implementation": {"adapter": "python-pure", "entry": blade_id},
            "on": triggers, "blocks": ["accelerator_lease_grant"] if blocking else [],
            "enforcement": 'blocking_if("accelerator_count > 0")' if blocking else "async",
            "origin": {"type": "user_request", "ref": "docs/samokat-pipeline.md"},
            "selftest": {"positive": [{"input": failing, "expected": "fail"}],
                         "negative": [{"input": passing, "expected": "pass"}]},
            "timeout_s": 60, "budget_usd": 0.0,
            "fallback": {"action": "hold_transition" if blocking else "skip_recorded",
                         "reason": "Evidence unavailable"},
        }), code_digest=code_digest)
        ref = d.ArtifactRef(manifest.manifest_digest)
        revision = registry.install(d.VerifiedBundle(manifest, ref), actor)
        registry.bind_runner(revision, runner, actor)
        if not registry.selftest(revision, d.FixtureRef(ref)).passed:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Pack selftest failed for {blade_id}")
        installed.append(revision.selection)
    return tuple(installed)


__all__ = ["Services", "guard_verifier", "install", "ml_pipeline", "reporting_governance", "research_redteam"]
