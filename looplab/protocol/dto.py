"""Immutable domain, wire, and port value objects for LoopLab 2.0."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
import json
import re
from types import MappingProxyType
from typing import Generic, TypeVar

from looplab.protocol.errors import ErrorDetail

JSONMap = Mapping[str, object]
T = TypeVar("T")


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        if any(type(key) is not str for key in value):
            raise TypeError("Object keys must be strings")
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


class FrozenDTO:
    """Freeze nested JSON collections as well as dataclass fields."""

    __slots__ = ()

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(value, (Mapping, list, tuple)):
                object.__setattr__(self, item.name, _freeze(value))


def to_wire(value: object) -> object:
    """Convert typed records into the shared JSON-compatible representation."""
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value):
        return {item.name: to_wire(getattr(value, item.name)) for item in fields(value)
                if (not item.metadata.get("omit_empty") or getattr(value, item.name))
                and (not item.metadata.get("omit_none") or getattr(value, item.name) is not None)}
    if isinstance(value, Mapping):
        return {key: to_wire(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_wire(item) for item in value]
    return value


def canonical_json(value: object) -> bytes:
    return json.dumps(to_wire(value), sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def content_digest(value: object) -> str:
    return sha256(canonical_json(value)).hexdigest()


class StudyState(StrEnum):
    OPEN = "OPEN"
    PAUSED = "PAUSED"
    DRAINING = "DRAINING"
    COMPLETED = "COMPLETED"
    ABORTING = "ABORTING"
    ABORTED = "ABORTED"
    FAILED_ADMIN = "FAILED_ADMIN"


class CardState(StrEnum):
    DRAFT = "DRAFT"
    PREPARING = "PREPARING"
    PREPARED = "PREPARED"
    ADMITTED = "ADMITTED"
    CONSUMED = "CONSUMED"
    STALE = "STALE"
    CANCELLED = "CANCELLED"
    SUPERSEDED = "SUPERSEDED"


class AttemptState(StrEnum):
    QUEUED = "QUEUED"
    READY = "READY"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    EXITED = "EXITED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"
    CRASHED = "CRASHED"
    REUSED = "REUSED"
    SKIPPED = "SKIPPED"
    SUPERSEDED = "SUPERSEDED"


class ExecutionOutcome(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CRASHED = "CRASHED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"
    REUSED = "REUSED"


class StageState(StrEnum):
    WAITING = "WAITING"
    QUEUED = "QUEUED"
    READY = "READY"
    GRANTED = "GRANTED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    EXITED = "EXITED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"
    CRASHED = "CRASHED"
    REUSED = "REUSED"
    SKIPPED = "SKIPPED"
    SUPERSEDED = "SUPERSEDED"
    BLOCKED = "BLOCKED"


class ObligationState(StrEnum):
    PENDING = "PENDING"
    CLAIMED = "CLAIMED"
    RUNNING = "RUNNING"
    RETRY_WAIT = "RETRY_WAIT"
    NEEDS_BACKFILL = "NEEDS_BACKFILL"
    SATISFIED = "SATISFIED"
    FAILED = "FAILED"
    SUPERSEDED = "SUPERSEDED"
    CANCELLED = "CANCELLED"


class ProblemState(StrEnum):
    SUSPECTED = "SUSPECTED"
    PROVEN = "PROVEN"
    PARTIALLY_MITIGATED = "PARTIALLY_MITIGATED"
    RESOLVED = "RESOLVED"
    DISMISSED = "DISMISSED"
    RETRACTED = "RETRACTED"
    REOPENED = "REOPENED"


class ScientificPolicy(StrEnum):
    EXPLORATORY = "exploratory"
    PAIRED_GATED = "paired_gated"
    CONFIRMATORY_WAVE = "confirmatory_wave"
    LOCKBOX_CERTIFIED = "lockbox_certified"


class ExecutionProvenance(StrEnum):
    UNMANAGED_ADOPTED = "UNMANAGED_ADOPTED"
    WRAPPED_OBSERVED = "WRAPPED_OBSERVED"
    STAGED_VERIFIED = "STAGED_VERIFIED"
    ISOLATED_ATTESTED = "ISOLATED_ATTESTED"


class IsolationContour(StrEnum):
    L0 = "L0"
    L1 = "L1"
    L1_SEALED = "L1-Sealed"
    L2_HOST = "L2-Host"
    L2_CONTAINER = "L2-Container"
    L2_BLIND_VAULT = "L2-Blind-Vault"


class AgentGuidanceDial(StrEnum):
    FREEHAND = "freehand"
    ADVISORY = "advisory"
    STRICT = "strict"


class MeasurementValidity(StrEnum):
    NOT_MEASURED = "NOT_MEASURED"
    UNVERIFIED_SELF_REPORTED = "UNVERIFIED_SELF_REPORTED"
    VALID_OBSERVED = "VALID_OBSERVED"
    VALID_PROTECTED = "VALID_PROTECTED"
    INVALIDATED = "INVALIDATED"


class ImplementationAssessment(StrEnum):
    NOT_CHECKED = "NOT_CHECKED"
    CLEAN = "CLEAN"
    INERT_PATH = "INERT_PATH"
    DEFECTIVE_IMPL = "DEFECTIVE_IMPL"
    LEAKAGE_DETECTED = "LEAKAGE_DETECTED"


class ScientificAssessment(StrEnum):
    PENDING = "PENDING"
    GO = "GO"
    KILL = "KILL"
    INCONCLUSIVE = "INCONCLUSIVE"
    EXPLORATORY_ONLY = "EXPLORATORY_ONLY"
    RETRACTED = "RETRACTED"


class DirectionAssessment(StrEnum):
    SUPPORTED = "SUPPORTED"
    REFUTED = "REFUTED"
    INCONCLUSIVE = "INCONCLUSIVE"
    UNTESTED_DUE_TO_IMPL = "UNTESTED_DUE_TO_IMPL"


class ImplementationStatus(StrEnum):
    VALID_IMPL = "VALID_IMPL"
    REFUTED_DESIGN_INSTANCE = "REFUTED_DESIGN_INSTANCE"
    INERT_PATH = "INERT_PATH"
    LEAKY_IMPL = "LEAKY_IMPL"


class InferentialTier(StrEnum):
    EXPLORATORY = "EXPLORATORY"
    CONFIRMATORY_WAVE = "CONFIRMATORY_WAVE"
    FINAL_LOCKBOX = "FINAL_LOCKBOX"


class AcceptanceMode(StrEnum):
    KERNEL_RECOMPUTE = "kernel_recompute"
    SCHEMA_READBACK = "schema_readback"
    WAVE_MANIFEST = "wave_manifest"
    HUMAN_APPROVAL = "human_approval"
    BLADE_RECEIPT = "blade_receipt"


class PriorityClass(StrEnum):
    MUST = "must"
    SHOULD = "should"
    INFO = "info"


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot(FrozenDTO):
    """The content digest is authoritative. Git fields are diagnostic metadata."""

    source_digest: str
    git_head_sha: str | None = None
    git_branch: str | None = None
    git_dirty: bool | None = None


@dataclass(frozen=True, slots=True)
class Namespace(FrozenDTO):
    namespace_id: str
    policy_ref: str = ""


@dataclass(frozen=True, slots=True)
class Campaign(FrozenDTO):
    campaign_id: str
    namespace_id: str
    name: str
    budget_root_id: str


@dataclass(frozen=True, slots=True)
class AccessContext(FrozenDTO):
    """Authenticated by the transport. This record never comes from command JSON."""

    principal_id: str
    namespace_id: str
    session_id: str = ""
    role: str = "worker"
    capabilities: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OwnerGrant(FrozenDTO):
    access: AccessContext


@dataclass(frozen=True, slots=True)
class Cursor(FrozenDTO):
    seq: int = 0


@dataclass(frozen=True, slots=True)
class Page(FrozenDTO, Generic[T]):
    items: tuple[T, ...] = ()
    next_cursor: Cursor | None = None


@dataclass(frozen=True, slots=True)
class AuthorityTime(FrozenDTO):
    now: datetime
    store_incarnation_id: str


@dataclass(frozen=True, slots=True)
class AuthorityQuery(FrozenDTO):
    namespace_id: str
    study_id: str | None = None
    obligation_id: str | None = None
    cursor: Cursor | None = None


@dataclass(frozen=True, slots=True)
class LockScope(FrozenDTO):
    namespace_id: str
    scope_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "scope_ids", tuple(sorted(set(self.scope_ids))))


@dataclass(frozen=True, slots=True)
class CommandKey(FrozenDTO):
    principal_id: str
    scope_id: str
    command_id: str


@dataclass(frozen=True, slots=True)
class ActionKey(FrozenDTO):
    action_id: str


@dataclass(frozen=True, slots=True)
class AuthorityEvent(FrozenDTO):
    event_id: str
    namespace_id: str
    event_type: str
    actor_principal: str
    payload: JSONMap = field(default_factory=dict)
    study_id: str | None = None
    protocol_rev: int | None = None
    seq: int = 0
    schema_version: int = 1
    authority_class: str = "authority"
    visibility_class: str = "normal"
    created_at_utc: datetime | None = None
    causation_id: str | None = None
    correlation_id: str | None = None
    hop_depth: int = 0


@dataclass(frozen=True, slots=True)
class EventPage(Page[AuthorityEvent]):
    items: tuple[AuthorityEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class CommandReceipt(FrozenDTO):
    key: CommandKey
    request_digest: str
    response: JSONMap = field(default_factory=dict)
    http_status: int = 200
    committed_seq: int = 0
    error: ErrorDetail | None = None


@dataclass(frozen=True, slots=True)
class StoreHealth(FrozenDTO):
    store_incarnation_id: str
    healthy: bool = True
    reconciliation_required: bool = False
    details: JSONMap = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DriverLease(FrozenDTO):
    study_id: str
    driver_term: int
    holder_principal: str
    holder_session_id: str
    expires_at_utc: datetime
    revoked_at_utc: datetime | None = None


@dataclass(frozen=True, slots=True)
class Study(FrozenDTO):
    study_id: str
    namespace_id: str
    domain_id: str
    task_key: str
    campaign_id: str | None = None
    state: StudyState = StudyState.OPEN
    protocol_rev: int = 1
    driver_term: int = 0
    preset_id: str = "classic-ml-fast"
    guidance_dial: AgentGuidanceDial = AgentGuidanceDial.FREEHAND
    mode: str = "interactive"
    required_evidence: tuple[str, ...] = ()
    unresolved_disclosures: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DatasetRelease(FrozenDTO):
    release_id: str
    content_sha256: str
    split_manifest_ref: str
    overlap_attestations: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProtectedBinding(FrozenDTO):
    """Public preregistration. The ticket ID carries no scoring capability."""

    namespace_id: str
    study_id: str
    protocol_rev: int
    store_incarnation_id: str
    attempt_id: str
    contract_digest: str
    release_digest: str
    input_digest: str
    slot_id: str
    lockbox_ticket: str
    tier: InferentialTier
    prediction_digest: str
    required_check_ids: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})
    primary_check_ids: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})
    ordered_arm_sequence: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class ProtectedAdmission(FrozenDTO):
    binding: ProtectedBinding
    signature: str


@dataclass(frozen=True, slots=True)
class ProtectedDisclosure(FrozenDTO):
    binding: ProtectedBinding
    artifact: ArtifactRef
    signature: str


@dataclass(frozen=True, slots=True)
class EvalContract(FrozenDTO):
    eval_contract_id: str
    closure_sha256: str
    release_id: str
    endpoint: str
    direction: str = "max"
    comparator: str = "paired"
    statistical_family: str = "default"
    inferential_tier: InferentialTier = InferentialTier.EXPLORATORY
    protected_release_digest: str | None = None
    required_check_ids: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})
    primary_check_ids: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})
    ordered_arm_sequence: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})


def validate_vector_contract(
    tier: InferentialTier, required: tuple[str, ...], primary: tuple[str, ...], arms: tuple[str, ...],
) -> None:
    for values in (required, primary, arms):
        if (not isinstance(values, tuple)
                or any(type(value) is not str or not value.strip() or len(value) > 256 for value in values)
                or len(values) != len(set(values))):
            raise ValueError("Expected distinct nonempty check and arm identifiers")
    if bool(required) != bool(primary) or not set(primary) <= set(required):
        raise ValueError("Primary checks must form a nonempty subset of required checks")
    if primary and tier == InferentialTier.EXPLORATORY:
        raise ValueError("Protected vectors require a protected evaluation tier")
    if primary and tier == InferentialTier.FINAL_LOCKBOX and not arms:
        raise ValueError("A final vector requires a frozen arm order")
    if arms and (not primary or tier != InferentialTier.FINAL_LOCKBOX):
        raise ValueError("An ordered bundle requires a final vector contract")


@dataclass(frozen=True, slots=True)
class ProtocolRevision(FrozenDTO):
    study_id: str
    protocol_rev: int
    measurement_digest: str
    admission_digest: str
    scientific_policy: ScientificPolicy = ScientificPolicy.EXPLORATORY
    eval_contracts: tuple[EvalContract, ...] = ()
    isolation_minimum: IsolationContour = IsolationContour.L0
    required_capabilities: tuple[str, ...] = ()
    budget: Budget = field(default_factory=lambda: Budget())
    prefetch_depth: int = 0
    publication_barrier: bool = False
    publishers: tuple[str, ...] = ()
    author_principal: str = ""
    reason: str = ""
    manifest_blob_ref: str | None = None
    blade_manifests: tuple[FrozenManifest, ...] = ()
    experiment_strategy: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    runtime_gate: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    pipeline_spec: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})


_STRATEGY_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")


def experiment_strategy_defaults(
    strategy: JSONMap | None = None, contract_ids: set[str] | None = None,
) -> dict[str, object]:
    """Normalize a declarative strategy specification without pinning a single search mode."""
    if strategy is None:
        strategy = {}
    if not isinstance(strategy, Mapping) or len(canonical_json(strategy)) > 16384:
        raise ValueError("Experiment strategy must be a bounded JSON object")
    result: dict[str, object] = {
        "mode": "freehand",
        "execution_mode": "advisory",
        "fast_contract_id": None,
        "full_contract_id": None,
        "target_fanout": 4,
        "min_clean_wins_to_stack": 2,
        "require_full_contract_for_base": False,
        "skill_id": None,
        "selection_notes": "",
        "anchor_attempt_id": None,
    }
    optional_keys = {
        "parameters", "tiers", "transitions", "promote_if", "stack_if", "kill_if",
        "pareto_objectives", "auto_report_obligation", "gate_spec", "reporting_policy",
    }
    if set(strategy) - set(result) - optional_keys:
        raise ValueError("Unknown experiment strategy field")
    result.update(strategy)
    mode = result["mode"]
    if not isinstance(mode, str) or not _STRATEGY_ID.fullmatch(mode):
        raise ValueError("Unknown experiment strategy mode")
    exec_mode = result["execution_mode"]
    if exec_mode not in {"advisory", "auto_unpark"}:
        raise ValueError("Strategy execution_mode must be 'advisory' or 'auto_unpark'")
    for key in ("target_fanout", "min_clean_wins_to_stack"):
        if type(result[key]) is not int or not 1 <= result[key] <= 10000:
            raise ValueError("Strategy counts must be positive bounded integers")
    for key in ("fast_contract_id", "full_contract_id"):
        value = result[key]
        if value is not None and (
            not isinstance(value, str) or not value.strip()
            or contract_ids is not None and value not in contract_ids
        ):
            raise ValueError("Strategy references an unavailable evaluation contract")
    if result["fast_contract_id"] and result["fast_contract_id"] == result["full_contract_id"]:
        raise ValueError("Fast and full contracts must be distinct")
    if type(result["require_full_contract_for_base"]) is not bool:
        raise ValueError("Invalid base promotion policy")
    if result["require_full_contract_for_base"] and not result["full_contract_id"]:
        raise ValueError("Full-contract promotion requires a configured full contract")
    skill = result["skill_id"]
    if skill is not None and (
        not isinstance(skill, str) or not re.fullmatch(r"project/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", skill)
    ):
        raise ValueError("Expected a project skill reference")
    anchor = result["anchor_attempt_id"]
    if anchor is not None and (not isinstance(anchor, str) or not anchor.strip() or len(anchor) > 256):
        raise ValueError("Invalid planning anchor")
    notes = result["selection_notes"]
    if not isinstance(notes, str) or len(notes.encode("utf-8")) > 4096 or "\0" in notes:
        raise ValueError("Selection notes must fit in four KiB")
    if "parameters" in result and not isinstance(result["parameters"], Mapping):
        raise ValueError("Strategy parameters must be declarative JSON")
    for pred_key in ("promote_if", "stack_if", "kill_if"):
        if pred_key in result and result[pred_key] is not None:
            expr = result[pred_key]
            if type(expr) is not str or not expr.strip() or len(expr) > 1024:
                raise ValueError(f"Strategy {pred_key} must be a bounded expression string")
    if "tiers" in result and result["tiers"] is not None:
        tiers = result["tiers"]
        if not isinstance(tiers, (list, tuple)) or len(tiers) > 32:
            raise ValueError("Strategy tiers must be a bounded list")
        seen_tiers: set[str] = set()
        for tier in tiers:
            if not isinstance(tier, Mapping):
                raise ValueError("Each strategy tier must be an object")
            tier_id = tier.get("id")
            if not isinstance(tier_id, str) or not _STRATEGY_ID.fullmatch(tier_id) or tier_id in seen_tiers:
                raise ValueError("Each strategy tier requires a unique valid id")
            seen_tiers.add(tier_id)
            allowed_tier = {
                "id", "contract_id", "promote_if", "stack_if", "kill_if", "next_tier", "budget_share", "notes",
            }
            if set(tier) - allowed_tier:
                raise ValueError("Unknown field in strategy tier")
            cid = tier.get("contract_id")
            if cid is not None and (
                not isinstance(cid, str) or not cid.strip()
                or contract_ids is not None and cid not in contract_ids
            ):
                raise ValueError("Strategy tier references an unavailable evaluation contract")
            for pkey in ("promote_if", "stack_if", "kill_if"):
                if pkey in tier and tier[pkey] is not None and (
                    type(tier[pkey]) is not str or not tier[pkey].strip() or len(tier[pkey]) > 1024
                ):
                    raise ValueError(f"Tier {tier_id!r} has invalid {pkey} predicate")
    if "transitions" in result and result["transitions"] is not None:
        transitions = result["transitions"]
        if not isinstance(transitions, (list, tuple)) or len(transitions) > 64:
            raise ValueError("Strategy transitions must be a bounded list")
        for edge in transitions:
            if not isinstance(edge, Mapping) or set(edge) - {"from_tier", "to_tier", "when", "action"}:
                raise ValueError("Invalid strategy transition entry")
            if not isinstance(edge.get("from_tier"), str) or not isinstance(edge.get("to_tier"), str):
                raise ValueError("Strategy transition requires from_tier and to_tier")
            if "when" in edge and edge["when"] is not None and (
                type(edge["when"]) is not str or not edge["when"].strip() or len(edge["when"]) > 1024
            ):
                raise ValueError("Strategy transition predicate must be a bounded string")
    if "pareto_objectives" in result and result["pareto_objectives"] is not None:
        objectives = result["pareto_objectives"]
        if not isinstance(objectives, (list, tuple)) or not objectives or len(objectives) > 16:
            raise ValueError("Strategy pareto_objectives must be a nonempty bounded list")
        for obj in objectives:
            if not isinstance(obj, Mapping) or set(obj) - {"metric", "direction", "constraint"}:
                raise ValueError("Invalid pareto objective specification")
            if not isinstance(obj.get("metric"), str) or not obj["metric"].strip():
                raise ValueError("Pareto objective requires a metric name")
            if obj.get("direction", "max") not in {"max", "min"}:
                raise ValueError("Pareto objective direction must be 'max' or 'min'")
            if "constraint" in obj and obj["constraint"] is not None and (
                type(obj["constraint"]) is not str or not obj["constraint"].strip() or len(obj["constraint"]) > 1024
            ):
                raise ValueError("Pareto objective constraint must be a bounded expression string")
    if "auto_report_obligation" in result and type(result["auto_report_obligation"]) is not bool:
        raise ValueError("auto_report_obligation must be a boolean")
    if "reporting_policy" in result and result["reporting_policy"] is not None:
        rpol = result["reporting_policy"]
        if not isinstance(rpol, Mapping):
            raise ValueError("reporting_policy must be a JSON object")
        allowed_rpol = {
            "auto_obligations", "enabled", "on_admit", "on_settle", "trigger_on_admitted",
            "trigger_on_settled", "max_silence_hours", "stale_report_hours",
            "redteam_every_settled_attempts", "validator_timeout_s", "target_ref", "connector_id",
            "validator_cmd", "validator_script", "renderer_script", "require_validator_pass",
            "priority_on_admit", "priority_on_settle", "priority_on_stale", "stale_severity",
            "targets", "tags",
        }
        if set(rpol) - allowed_rpol:
            raise ValueError("Unknown field in reporting_policy")
        for bkey in (
            "auto_obligations", "enabled", "on_admit", "on_settle",
            "trigger_on_admitted", "trigger_on_settled", "require_validator_pass",
        ):
            if bkey in rpol and type(rpol[bkey]) is not bool:
                raise ValueError(f"reporting_policy.{bkey} must be a boolean")
        if "redteam_every_settled_attempts" in rpol and rpol["redteam_every_settled_attempts"] is not None:
            rt_n = rpol["redteam_every_settled_attempts"]
            if type(rt_n) is not int or rt_n < 0:
                raise ValueError("reporting_policy.redteam_every_settled_attempts must be a nonnegative integer")
        if "tags" in rpol and rpol["tags"] is not None:
            raw_tags = rpol["tags"]
            if not isinstance(raw_tags, (list, tuple)) or any(
                not isinstance(t, str) or not t.strip() for t in raw_tags
            ):
                raise ValueError("reporting_policy.tags must be a list of nonempty strings")
        if "targets" in rpol and rpol["targets"] is not None:
            raw_targets = rpol["targets"]
            if not isinstance(raw_targets, (list, tuple)):
                raise ValueError("reporting_policy.targets must be a list of target objects")
            for t_item in raw_targets:
                if not isinstance(t_item, Mapping) or not isinstance(t_item.get("target_ref"), str) or not t_item["target_ref"].strip():
                    raise ValueError("Each reporting_policy.targets entry must be an object with a nonempty target_ref")
    return result


@dataclass(frozen=True, slots=True)
class Budget(FrozenDTO):
    device_hours_cap: float | None = None
    usd_cap: float | None = None
    device_hours_spent: float = 0.0
    usd_spent: float = 0.0
    device_hours_reserved: float = 0.0
    usd_reserved: float = 0.0


@dataclass(frozen=True, slots=True)
class Question(FrozenDTO):
    namespace_id: str
    question_id: str
    title: str
    problem_ids: tuple[str, ...] = ()
    budget_root_id: str | None = None


@dataclass(frozen=True, slots=True)
class Hypothesis(FrozenDTO):
    namespace_id: str
    hypothesis_id: str
    question_id: str
    prediction: str
    contrast: str
    scope: str


@dataclass(frozen=True, slots=True)
class CardDependencies(FrozenDTO):
    parent_attempt_id: str | None = None
    measurement_digest: str | None = None
    admission_digest: str | None = None
    parent_attempt_ids: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class Card(FrozenDTO):
    card_id: str
    study_id: str
    hypothesis_id: str
    card_rev: int = 1
    state: CardState = CardState.DRAFT
    depends_on: CardDependencies = field(default_factory=CardDependencies)
    workspace_ref: str | None = None
    payload_blob_ref: str | None = None
    plan: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class Experiment(FrozenDTO):
    experiment_id: str
    study_id: str
    arm_name: str
    eval_contract: EvalContract
    protocol_rev: int
    card_id: str | None = None
    control_exp_id: str | None = None
    intervention: str = ""
    contrast: str = ""
    scope_key: str = "default"
    fingerprint: str = ""
    inferential_tier: InferentialTier = InferentialTier.EXPLORATORY
    wave_id: str | None = None
    protected_binding: ProtectedBinding | None = None
    disclosed_artifact: ArtifactRef | None = None


@dataclass(frozen=True, slots=True)
class IsolationAttestation(FrozenDTO):
    contour: IsolationContour = IsolationContour.L0
    label_confidentiality: bool = False
    scorer_integrity: bool = False
    journal_integrity: bool = False
    process_containment: bool = False
    device_exclusivity: bool = False
    network_containment: bool = False
    credential_isolation: bool = False
    durability: bool = False
    nonce: str = ""
    evidence_ref: str | None = None


@dataclass(frozen=True, slots=True)
class Attempt(FrozenDTO):
    attempt_id: str
    experiment_id: str
    study_id: str
    attempt_no: int
    protocol_rev: int
    source_digest: str
    applied_config_digest: str
    state: AttemptState = AttemptState.QUEUED
    attempt_kind: str = "experiment"
    parent_attempt_id: str | None = None
    seed: int | None = None
    execution_outcome: ExecutionOutcome | None = None
    measurement_validity: MeasurementValidity = MeasurementValidity.NOT_MEASURED
    implementation_assessment: ImplementationAssessment = ImplementationAssessment.NOT_CHECKED
    scientific_assessment: ScientificAssessment = ScientificAssessment.PENDING
    inferential_tier: InferentialTier = InferentialTier.EXPLORATORY
    provenance_level: ExecutionProvenance = ExecutionProvenance.WRAPPED_OBSERVED
    isolation_attestation: IsolationAttestation = field(default_factory=IsolationAttestation)
    metrics: JSONMap = field(default_factory=dict)
    artifact_refs: tuple[ArtifactRef, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    estimated_device_hours: float = 0.0
    estimated_usd: float = 0.0
    device_hours_spent: float = 0.0
    usd_spent: float = 0.0
    source_ref: ArtifactRef | None = None
    observed_process: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    pending_cost_invocations: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})
    observed_accelerator_count: int = field(default=0, metadata={"omit_empty": True})
    progress: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    parent_attempt_ids: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})
    git_provenance: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    project_skill_index: tuple[JSONMap, ...] = field(default=(), metadata={"omit_empty": True})
    plan: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    launch_overrides: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    runtime_gate: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class StageSpec(FrozenDTO):
    stage_id: str
    role: str
    argv: tuple[str, ...] = ()
    cwd: str = "."
    needs: tuple[str, ...] = ()
    inputs: JSONMap = field(default_factory=dict)
    outputs: JSONMap = field(default_factory=dict)
    resources: ResourceSpec = field(default_factory=lambda: ResourceSpec())
    timeout_s: int | float | None = None
    cache: str = "disabled"
    checkpoint: JSONMap = field(default_factory=dict)
    evaluator_ref: str | None = None
    env: Mapping[str, str] = field(default_factory=dict, metadata={"omit_empty": True})
    argv_overrides: Mapping[str, str] = field(default_factory=dict, metadata={"omit_empty": True})
    optional: bool = field(default=False, metadata={"omit_empty": True})
    priority_boost: int = field(default=0, metadata={"omit_empty": True})
    source_ref: ArtifactRef | None = field(default=None, metadata={"omit_none": True})
    durable_publish: Mapping[str, str | tuple[str, ...]] = field(
        default_factory=dict, metadata={"omit_empty": True},
    )

    def __post_init__(self) -> None:
        FrozenDTO.__post_init__(self)
        if not isinstance(self.durable_publish, Mapping) or any(
            not isinstance(k, str)
            or not k.strip()
            or k not in self.outputs
            or not (
                (isinstance(v, str) and bool(v.strip()) and "\0" not in v)
                or (
                    isinstance(v, tuple)
                    and len(v) > 0
                    and all(isinstance(item, str) and bool(item.strip()) and "\0" not in item for item in v)
                )
            )
            for k, v in self.durable_publish.items()
        ):
            raise ValueError("durable_publish must map declared output names to non-empty target path(s)")

    def valid_environment(self) -> bool:
        """Only the runner may set resource bindings or configure the trusted evaluator."""
        return isinstance(self.env, Mapping) and (not self.env or (
            self.role != "score" and not self.evaluator_ref and all(
                re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", name)
                and not name.upper().startswith(("LOOPLAB_", "_LOOPLAB_"))
                and name not in {"LD_PRELOAD", "PYTHONSTARTUP"}
                and not (self.resources.accelerator_count and name in {
                    "MASTER_PORT", "MASTER_ADDR", "PET_MASTER_PORT", "PET_MASTER_ADDR", "PET_RDZV_ENDPOINT",
                })
                and not name.endswith(("_VISIBLE_DEVICES", "_VISIBLE_CHIPS", "_DEVICE_ORDINAL"))
                and isinstance(value, str) and "\0" not in value
                for name, value in self.env.items()
            )
        ))


@dataclass(frozen=True, slots=True)
class StageRun(FrozenDTO):
    attempt_id: str
    stage_id: str
    run_no: int
    role: str
    invocation_key: str
    state: StageState = StageState.WAITING
    spec: StageSpec | None = None
    execution_fence: ExecutionFence | None = None
    reservation_ref: ReservationRef | None = None
    boundary: BoundaryRef | None = None
    cache_key: str | None = None
    reused_from_attempt: str | None = None
    native_handle: JSONMap = field(default_factory=dict)
    output_manifest_ref: str | None = None
    checkpoint_ref: str | None = None
    cancel_requested: bool = False
    cancel_delivered: bool = False
    termination_confirmed: bool = False
    release_pending: bool = False
    observation_rev: int = field(default=0, metadata={"omit_empty": True})
    external_checkpoint: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    reserved_resource_ids: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})
    placement_rev: int = field(default=0, metadata={"omit_empty": True})
    exit_code: int | None = field(default=None, metadata={"omit_none": True})
    metrics: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    started_at_utc: datetime | None = field(default=None, metadata={"omit_none": True})
    finished_at_utc: datetime | None = field(default=None, metadata={"omit_none": True})


@dataclass(frozen=True, slots=True)
class TaskEnvelope(FrozenDTO):
    obligation_id: str
    input_digest: str
    protocol_rev: int
    output_schema_ref: str
    context: JSONMap = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AcceptanceReceipt(FrozenDTO):
    accepted: bool
    evidence_ref: str | None = None
    retryable: bool = False
    needs_backfill: bool = False
    reason: str = ""
    payload: JSONMap = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ClaimToken(FrozenDTO):
    obligation_id: str
    claim_rev: int
    holder_principal: str
    expires_at_utc: datetime
    holder_session_id: str = ""
    store_incarnation_id: str = ""


@dataclass(frozen=True, slots=True)
class Obligation(FrozenDTO):
    obligation_id: str
    namespace_id: str
    study_id: str | None
    kind: str
    envelope: TaskEnvelope
    priority_class: PriorityClass = PriorityClass.SHOULD
    state: ObligationState = ObligationState.PENDING
    acceptance: AcceptanceMode = AcceptanceMode.SCHEMA_READBACK
    blocks_transition: str | None = None
    claim_rev: int = 0
    claim: ClaimToken | None = None
    receipt: AcceptanceReceipt | None = None
    coalesce_key: str | None = None
    delivery_ref: str | None = field(default=None, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class Problem(FrozenDTO):
    namespace_id: str
    problem_id: str
    resolution_criteria: str
    severity: str = "medium"
    state: ProblemState = ProblemState.SUSPECTED
    evidence_refs: tuple[str, ...] = ()
    question_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProblemOccurrence(FrozenDTO):
    occurrence_id: str
    namespace_id: str
    problem_id: str
    study_id: str
    domain_id: str
    experiment_id: str | None = None
    attempt_id: str | None = None
    dataset_release: str | None = None
    evidence_ref: str | None = None
    state: ProblemState = ProblemState.SUSPECTED


@dataclass(frozen=True, slots=True)
class Lesson(FrozenDTO):
    namespace_id: str
    lesson_id: str
    direction_assessment: DirectionAssessment
    implementation_status: ImplementationStatus
    applicability_scope: JSONMap
    evidence_refs: tuple[str, ...]
    domain_id: str


@dataclass(frozen=True, slots=True)
class Guard(FrozenDTO):
    guard_id: str
    namespace_id: str
    domain_id: str
    scope_key: str
    guard_kind: str
    fingerprint: str
    evidence_refs: tuple[str, ...] = ()
    strikes: int = 0
    active: bool = True


@dataclass(frozen=True, slots=True)
class OutboxItem(FrozenDTO):
    key: ActionKey
    namespace_id: str
    study_id: str | None
    kind: str
    subject_id: str
    payload: JSONMap = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AuthorityChanges(FrozenDTO):
    """Upserts keyed by each entity identity, applied together with the journal."""

    studies: tuple[Study, ...] = ()
    revisions: tuple[ProtocolRevision, ...] = ()
    drivers: tuple[DriverLease, ...] = ()
    cards: tuple[Card, ...] = ()
    experiments: tuple[Experiment, ...] = ()
    attempts: tuple[Attempt, ...] = ()
    stages: tuple[StageRun, ...] = ()
    obligations: tuple[Obligation, ...] = ()
    problems: tuple[Problem, ...] = ()
    occurrences: tuple[ProblemOccurrence, ...] = ()
    guards: tuple[Guard, ...] = ()


@dataclass(frozen=True, slots=True)
class AuthoritySnapshot(AuthorityChanges):
    namespace_id: str = ""
    cursor: Cursor = field(default_factory=Cursor)
    store_incarnation_id: str = ""
    reconciliation_required: bool = False
    fact_refs: tuple[str, ...] = ()
    study_fact_refs: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    resource_meter: JSONMap = field(default_factory=dict)
    # Public ledger projection. Omit unknown or embargoed values.
    science_meter: JSONMap = field(default_factory=dict)
    settled_targets: tuple[str, ...] = ()
    reporting_debt: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class CommitPlan(FrozenDTO):
    receipt: CommandReceipt | None = None
    events: tuple[AuthorityEvent, ...] = ()
    changes: AuthorityChanges = field(default_factory=AuthorityChanges)
    outbox: tuple[OutboxItem, ...] = ()
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class CommitReceipt(FrozenDTO):
    receipt: CommandReceipt | None
    cursor: Cursor
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class ProjectionWatermark(FrozenDTO):
    namespace_id: str
    last_authority_seq: int = 0


@dataclass(frozen=True, slots=True)
class ProjectionBatch(FrozenDTO):
    namespace_id: str
    events: tuple[AuthorityEvent, ...]
    watermark: ProjectionWatermark


@dataclass(frozen=True, slots=True)
class ProjectionReceipt(FrozenDTO):
    watermark: ProjectionWatermark
    applied: int = 0


@dataclass(frozen=True, slots=True)
class GraphQuery(FrozenDTO):
    namespace_id: str
    entity_id: str | None = None
    domain_ids: tuple[str, ...] = ()
    type_ids: tuple[str, ...] = ()
    limit: int = 100
    cursor: Cursor | None = None


@dataclass(frozen=True, slots=True)
class GraphPage(Page[JSONMap]):
    entities: tuple[JSONMap, ...] = ()
    edges: tuple[JSONMap, ...] = ()


@dataclass(frozen=True, slots=True)
class RetrievalQuery(FrozenDTO):
    namespace_id: str
    text: str
    domain_ids: tuple[str, ...] = ()
    limit: int = 20
    cursor: Cursor | None = None


@dataclass(frozen=True, slots=True)
class RetrievalPage(Page[JSONMap]):
    pass


@dataclass(frozen=True, slots=True)
class SyncCursor(FrozenDTO):
    token: str


@dataclass(frozen=True, slots=True)
class PublicationTarget(FrozenDTO):
    connector_id: str
    remote_id: str
    namespace_id: str


@dataclass(frozen=True, slots=True)
class RemoteRevision(FrozenDTO):
    target: PublicationTarget
    version: str
    digest: str
    content: str | None = None


@dataclass(frozen=True, slots=True)
class ChangePage(FrozenDTO):
    items: tuple[RemoteRevision, ...] = ()
    next_cursor: SyncCursor | None = None


@dataclass(frozen=True, slots=True)
class SyncIntent(FrozenDTO):
    target: PublicationTarget
    entity_id: str
    base_version: str | None
    base_digest: str | None
    content: str


@dataclass(frozen=True, slots=True)
class EditorialBatch(FrozenDTO):
    intents: tuple[SyncIntent, ...] = ()


@dataclass(frozen=True, slots=True)
class SyncReceipt(FrozenDTO):
    revisions: tuple[RemoteRevision, ...] = ()
    conflicts: tuple[PublicationTarget, ...] = ()


@dataclass(frozen=True, slots=True)
class ArtifactRef(FrozenDTO):
    sha256: str


@dataclass(frozen=True, slots=True)
class BlobSpec(FrozenDTO):
    media_type: str = "application/octet-stream"
    size_bytes: int | None = None
    expected_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class BlobPut(BlobSpec):
    metadata: JSONMap = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ArtifactMetadata(FrozenDTO):
    ref: ArtifactRef
    size_bytes: int
    media_type: str = "application/octet-stream"
    metadata: JSONMap = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ArtifactReceipt(FrozenDTO):
    ref: ArtifactRef
    size_bytes: int
    verified: bool


@dataclass(frozen=True, slots=True)
class ByteRange(FrozenDTO):
    """Half-open byte range."""

    start: int
    end: int | None = None


@dataclass(frozen=True, slots=True)
class MaterializationTarget(FrozenDTO):
    path: str
    read_only: bool = True
    ephemeral: bool = field(default=False, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class MaterializationReceipt(FrozenDTO):
    ref: ArtifactRef
    target: MaterializationTarget
    verified: bool


@dataclass(frozen=True, slots=True)
class ResourceSpec(FrozenDTO):
    cpu_cores: int = 1
    ram_mib: int = 0
    accelerator_vendor: str | None = None
    accelerator_model: str | None = None
    accelerator_count: int = 0
    accelerator_memory_mib: int = 0
    gang: int | bool = False
    topology: str | None = None
    tpu_slice: str | None = None
    slurm_partition: str | None = None
    exclusive: bool = False
    reserve_node: bool = field(default=False, metadata={"omit_empty": True})
    gpu_indices: tuple[int, ...] = field(default=(), metadata={"omit_empty": True})
    host_id: str | None = field(default=None, metadata={"omit_none": True})
    node_reservation_mode: str | None = field(default=None, metadata={"omit_none": True})
    host_affinity: str | None = field(default=None, metadata={"omit_none": True})

    def __post_init__(self) -> None:
        FrozenDTO.__post_init__(self)
        if type(self.accelerator_count) is int and self.accelerator_count == 0:
            object.__setattr__(self, "accelerator_count", sum(self.gpu_groups))

        if self.host_id is not None and (not isinstance(self.host_id, str) or not self.host_id.strip()):
            raise ValueError("host_id must be a nonempty string when specified")

        if self.node_reservation_mode is not None and self.node_reservation_mode not in {
            "opportunistic", "backfill", "drain",
        }:
            raise ValueError("node_reservation_mode must be one of 'opportunistic', 'backfill', or 'drain'")

        if self.host_affinity is not None:
            if not isinstance(self.host_affinity, str) or (
                self.host_affinity not in {"any", "same_host"}
                and not (self.host_affinity.startswith("stage:") and self.host_affinity[6:].strip())
            ):
                raise ValueError(
                    "host_affinity must be 'any', 'same_host', or 'stage:<stage_id>' "
                    f"(got {self.host_affinity!r}; to pin a named host use host_id={self.host_affinity!r})"
                )

        if self.gpu_indices and (
            not isinstance(self.gpu_indices, tuple) or len(self.gpu_indices) != self.accelerator_count
            or any(type(index) is not int or index < 0 for index in self.gpu_indices)
            or len(set(self.gpu_indices)) != len(self.gpu_indices)
        ):
            raise ValueError("GPU indices must be distinct nonnegative integers matching accelerator_count")

    @property
    def gpu_groups(self) -> tuple[int, ...]:
        topology = (self.topology or "").strip().lower().removesuffix(" ddp").strip()
        if topology == "gpu":
            return (self.accelerator_count or 1,)
        if topology.endswith("gpu") and topology[:-3].strip().isascii() and topology[:-3].strip().isdecimal():
            return (int(topology[:-3].strip()),)
        if "+" in topology:
            parts = [part.strip() for part in topology.split("+")]
            if all(part.isascii() and part.isdecimal() for part in parts):
                return tuple(int(part) for part in parts)
        return ()

    @property
    def node_exclusive(self) -> bool:
        """Scheduler reservation alone never attests physical device isolation."""
        return self.exclusive or self.reserve_node


@dataclass(frozen=True, slots=True)
class PoolRef(FrozenDTO):
    pool_id: str


@dataclass(frozen=True, slots=True)
class InventorySnapshot(FrozenDTO):
    pool: PoolRef
    inventory_rev: str
    resources: tuple[JSONMap, ...] = ()


@dataclass(frozen=True, slots=True)
class PlacementRequest(FrozenDTO):
    resources: ResourceSpec
    pool: PoolRef


@dataclass(frozen=True, slots=True)
class AllocationPlan(FrozenDTO):
    pool: PoolRef
    inventory_rev: str
    resource_ids: tuple[str, ...]
    request: ResourceSpec


@dataclass(frozen=True, slots=True)
class NoPlacement(FrozenDTO):
    reason: str
    retryable: bool = True


@dataclass(frozen=True, slots=True)
class AllocationRef(FrozenDTO):
    allocation_id: str


@dataclass(frozen=True, slots=True)
class ReservationRef(FrozenDTO):
    reservation_id: str


@dataclass(frozen=True, slots=True)
class ReservationReceipt(FrozenDTO):
    ref: ReservationRef
    plan: AllocationPlan


@dataclass(frozen=True, slots=True)
class AllocationSnapshot(FrozenDTO):
    ref: ReservationRef
    state: str
    resource_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ExecutionFence(FrozenDTO):
    store_incarnation_id: str
    execution_fence: int


@dataclass(frozen=True, slots=True)
class ReleaseProof(FrozenDTO):
    invocation_key: str
    fence: ExecutionFence
    evidence_ref: str
    tree_terminated: bool = False
    never_spawned: bool = False


@dataclass(frozen=True, slots=True)
class ReleaseReceipt(FrozenDTO):
    ref: ReservationRef
    released: bool


@dataclass(frozen=True, slots=True)
class BoundaryRef(FrozenDTO):
    boundary_id: str


@dataclass(frozen=True, slots=True)
class IsolationRequest(FrozenDTO):
    contour: IsolationContour = IsolationContour.L0
    required_capabilities: tuple[str, ...] = ()
    resources: ResourceSpec = field(default_factory=ResourceSpec)


@dataclass(frozen=True, slots=True)
class BoundaryPlan(FrozenDTO):
    request: IsolationRequest
    invocation_key: str
    fence: ExecutionFence
    parameters: JSONMap = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class IsolationCapabilities(FrozenDTO):
    contours: tuple[IsolationContour, ...] = ()
    capabilities: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BoundaryReceipt(FrozenDTO):
    ref: BoundaryRef
    nonce: str


@dataclass(frozen=True, slots=True)
class TeardownReceipt(FrozenDTO):
    ref: BoundaryRef
    destroyed: bool
    evidence_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ComputeCapabilities(FrozenDTO):
    backends: tuple[str, ...] = ()
    accelerator_vendors: tuple[str, ...] = ()
    features: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ExecutionGrant(FrozenDTO):
    invocation_key: str
    request_digest: str
    fence: ExecutionFence
    reservation: ReservationRef
    boundary: BoundaryRef
    stage: StageSpec


@dataclass(frozen=True, slots=True)
class ExecutionRef(FrozenDTO):
    invocation_key: str
    native_id: str
    boot_id: str


@dataclass(frozen=True, slots=True)
class ExecutionLookup(FrozenDTO):
    invocation_key: str
    fence: ExecutionFence
    native_ref: ExecutionRef | None = None


@dataclass(frozen=True, slots=True)
class LaunchReceipt(FrozenDTO):
    ref: ExecutionRef
    fence: ExecutionFence
    state: StageState = StageState.STARTING


@dataclass(frozen=True, slots=True)
class ExecutionObservation(FrozenDTO):
    invocation_key: str
    fence: ExecutionFence
    state: StageState
    ref: ExecutionRef | None = None
    exit_code: int | None = None
    output_manifest_ref: str | None = None
    release_proof: ReleaseProof | None = None
    elapsed_s: float | None = None
    progress: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    timed_out: bool = field(default=False, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class CancelGrant(FrozenDTO):
    target: ExecutionRef
    fence: ExecutionFence


@dataclass(frozen=True, slots=True)
class CancelReceipt(FrozenDTO):
    requested: bool
    delivered: bool = False
    termination_confirmed: bool = False
    checkpoint: str = "not_collected"
    evidence_ref: str | None = None


@dataclass(frozen=True, slots=True)
class AgentCapabilities(FrozenDTO):
    providers: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    features: tuple[str, ...] = ()
    unavailable_providers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AgentInvocation(FrozenDTO):
    envelope: TaskEnvelope
    provider: str
    model: str
    claim: ClaimToken
    timeout_s: float
    budget_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class AgentInvocationRef(FrozenDTO):
    invocation_id: str


@dataclass(frozen=True, slots=True)
class AgentObservation(FrozenDTO):
    ref: AgentInvocationRef
    state: str
    output: JSONMap = field(default_factory=dict)
    evidence_ref: str | None = None
    spent_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class WaveOrder(FrozenDTO):
    wave_id: str
    invocations: tuple[AgentInvocation, ...]
    quorum: int


@dataclass(frozen=True, slots=True)
class WaveRef(FrozenDTO):
    wave_id: str


@dataclass(frozen=True, slots=True)
class WaveReceipt(FrozenDTO):
    wave: WaveRef
    state: str
    observations: tuple[AgentObservation, ...] = ()
    manifest_ref: str | None = None


@dataclass(frozen=True, slots=True)
class DeliveryBatch(FrozenDTO):
    events: tuple[AuthorityEvent, ...]
    cursor: Cursor


@dataclass(frozen=True, slots=True)
class DeliveryReceipt(FrozenDTO):
    cursor: Cursor
    delivered: int
    durably_queued: bool = False


@dataclass(frozen=True, slots=True)
class ApprovedPublication(FrozenDTO):
    target: PublicationTarget
    content_ref: ArtifactRef
    approval_ref: str
    base_version: str | None = None
    attachments: tuple[JSONMap, ...] = field(default=(), metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class PublicationReceipt(FrozenDTO):
    target: PublicationTarget
    version: str
    digest: str


@dataclass(frozen=True, slots=True)
class ReadbackReceipt(FrozenDTO):
    target: PublicationTarget
    version: str
    digest: str
    verified: bool


@dataclass(frozen=True, slots=True)
class Trigger(FrozenDTO):
    event_type: str
    namespace_id: str
    study_id: str | None = None
    subject_id: str | None = None
    context: JSONMap = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BladeSelection(FrozenDTO):
    blade_id: str
    version: str


@dataclass(frozen=True, slots=True)
class PolicySnapshot(FrozenDTO):
    revision: ProtocolRevision
    selections: tuple[BladeSelection, ...] = ()


@dataclass(frozen=True, slots=True)
class FrozenManifest(FrozenDTO):
    blade_id: str
    version: str
    kind: str
    manifest_digest: str
    code_digest: str
    enforcement: str = "off"
    blocks: tuple[str, ...] = ()
    manifest: JSONMap = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BladeRevision(FrozenDTO):
    selection: BladeSelection
    manifest_digest: str
    code_digest: str
    lifecycle: str = "shadow"


@dataclass(frozen=True, slots=True)
class VerifiedBundle(FrozenDTO):
    manifest: FrozenManifest
    bundle_ref: ArtifactRef


@dataclass(frozen=True, slots=True)
class FixtureRef(FrozenDTO):
    artifact: ArtifactRef


@dataclass(frozen=True, slots=True)
class TestReport(FrozenDTO):
    passed: bool
    positive_count: int
    negative_count: int
    evidence_ref: str | None = None


@dataclass(frozen=True, slots=True)
class StagePlacement(FrozenDTO):
    """Authority-side handoff from the placement consumer to the launch outbox."""

    stage_key: str
    reservation: ReservationReceipt
    boundary: BoundaryReceipt
    attestation: IsolationAttestation
    store_incarnation_id: str
    idempotency_key: str
    placement_rev: int = field(default=0, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class StageCustodyUpdate(FrozenDTO):
    invocation_key: str
    fence: ExecutionFence
    idempotency_key: str
    release: ReleaseProof | None = None
    cancellation: CancelReceipt | None = None


@dataclass(frozen=True, slots=True)
class StageEvidence(FrozenDTO):
    measurement_validity: MeasurementValidity = MeasurementValidity.NOT_MEASURED
    metrics: JSONMap = field(default_factory=dict)
    artifact_refs: tuple[ArtifactRef, ...] = ()
    evidence_ref: str | None = None
    device_hours_spent: float = 0.0
    usd_spent: float = 0.0
    external_checkpoint: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class StageUpdate(FrozenDTO):
    observation: ExecutionObservation
    idempotency_key: str
    evidence: StageEvidence = field(default_factory=StageEvidence)
