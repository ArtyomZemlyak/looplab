"""Canonical 4+2 command models and the shared JSON request decoder."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import MISSING, Field, dataclass, field, fields
from datetime import datetime
from enum import StrEnum
from math import isfinite
from types import MappingProxyType, UnionType
from typing import Annotated, Literal, NamedTuple, Union, get_args, get_origin, get_type_hints

from looplab.protocol.dto import (
    ProtectedAdmission, ProtectedDisclosure, ImplementationAssessment, ScientificAssessment,
    AgentGuidanceDial, ArtifactRef, CardDependencies, Cursor, DirectionAssessment, EvalContract,
    FrozenDTO, ImplementationStatus, InferentialTier, IsolationContour, JSONMap, ProblemState,
    ScientificPolicy, StageSpec, TaskEnvelope, canonical_json,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

Identifier = Annotated[str, ("minLength", 1), ("maxLength", 256)]
PathText = Annotated[str, ("minLength", 1), ("maxLength", 4096)]
NonNegative = Annotated[float, ("minimum", 0)]
PositiveInt = Annotated[int, ("minimum", 1)]
Timeout = Annotated[float, ("minimum", 0), ("maximum", 3600)]
LeaseTTL = Annotated[float, ("minimum", 1), ("maximum", 28800)]


@dataclass(frozen=True, slots=True)
class CreateStudySpec(FrozenDTO):
    study_id: Identifier
    task_key: Identifier
    campaign_id: Identifier | None = None
    required_evidence: tuple[Identifier, ...] = ()


@dataclass(frozen=True, slots=True)
class ProtocolSpec(FrozenDTO):
    scientific_policy: ScientificPolicy = ScientificPolicy.EXPLORATORY
    eval_contracts: tuple[EvalContract, ...] = ()
    isolation_minimum: IsolationContour = IsolationContour.L0
    required_capabilities: tuple[Identifier, ...] = ()
    prefetch_depth: Annotated[int, ("minimum", 0)] | None = None
    device_hours_cap: NonNegative | None = None
    usd_cap: NonNegative | None = None
    publication_barrier: bool = False
    publishers: tuple[Identifier, ...] = ()
    experiment_strategy: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class StartCommand(FrozenDTO):
    study_id: Identifier | None = None
    create_spec: CreateStudySpec | None = None
    domain: Identifier | None = None
    protocol: ProtocolSpec | None = None
    preset: Identifier | None = None
    mode: Literal["interactive", "isolated"] = "interactive"
    takeover: bool = False
    idempotency_key: Identifier | None = None


@dataclass(frozen=True, slots=True)
class CardPayload(FrozenDTO):
    card_id: Identifier
    hypothesis_id: Identifier
    depends_on: CardDependencies = field(default_factory=CardDependencies)
    workspace_ref: Identifier | None = None
    payload_blob_ref: Identifier | None = None
    prepared: bool = False
    card_rev: PositiveInt | None = None


@dataclass(frozen=True, slots=True)
class ArtifactPayload(FrozenDTO):
    artifact: ArtifactRef
    fact_ref: Identifier | None = None


@dataclass(frozen=True, slots=True)
class ExperimentPayload(FrozenDTO):
    experiment_id: Identifier
    attempt_id: Identifier
    arm_name: Identifier
    eval_contract_id: Identifier
    source_digest: Identifier
    applied_config_digest: Identifier
    stages: tuple[StageSpec, ...]
    card_id: Identifier | None = None
    control_exp_id: Identifier | None = None
    intervention: str = ""
    contrast: str = ""
    scope_key: Identifier = "default"
    seed: int | None = None
    estimated_device_hours: NonNegative = 0.0
    estimated_usd: NonNegative = 0.0
    inferential_tier: InferentialTier = InferentialTier.EXPLORATORY
    wave_id: Identifier | None = None
    source_ref: ArtifactRef | None = None
    protected_admission: ProtectedAdmission | None = None
    parent_attempt_ids: tuple[Identifier, ...] = field(default=(), metadata={"omit_empty": True})
    git_provenance: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    project_skill_index: tuple[JSONMap, ...] = field(default=(), metadata={"omit_empty": True})
    start_parked: bool = field(default=False, metadata={"omit_empty": True})
    priority: int = field(default=0, metadata={"omit_empty": True})
    retry_of_attempt_id: Identifier | None = field(default=None, metadata={"omit_none": True})
    reuse_stages: Mapping[str, JSONMap] = field(default_factory=dict, metadata={"omit_empty": True})
    allow_completed_study: bool = field(default=False, metadata={"omit_empty": True})
    plan_metadata: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class EvalPayload(FrozenDTO):
    attempt_id: Identifier
    parent_attempt_id: Identifier
    eval_contract_id: Identifier
    stages: tuple[StageSpec, ...]
    experiment_id: Identifier | None = None
    estimated_device_hours: NonNegative = 0.0
    estimated_usd: NonNegative = 0.0

    protected_admission: ProtectedAdmission | None = None


@dataclass(frozen=True, slots=True)
class AmendPayload(FrozenDTO):
    reason: Identifier
    protocol: ProtocolSpec | None = None
    preset: Identifier | None = None
    guidance: AgentGuidanceDial | None = None
    blade_enforcement: Mapping[str, Literal["off", "async", "advisory", "blocking"]] = field(default_factory=dict)
    plan: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class AdoptPayload(FrozenDTO):
    experiment_id: Identifier
    attempt_id: Identifier
    arm_name: Identifier
    eval_contract_id: Identifier
    source_digest: Identifier
    applied_config_digest: Identifier
    artifacts: tuple[ArtifactRef, ...] = ()
    self_reported_metrics: JSONMap = field(default_factory=dict)
    observed_exit_code: int | None = None
    wrapped: bool = False
    observe_only: bool = False
    observed_pid: PositiveInt | None = field(default=None, metadata={"omit_empty": True})
    observed_process_start_time: NonNegative | None = field(default=None, metadata={"omit_empty": True})
    observed_boot_id: Identifier | None = field(default=None, metadata={"omit_empty": True})
    observed_run_dir: PathText | None = field(default=None, metadata={"omit_empty": True})
    observed_device_hours: NonNegative = field(default=0.0, metadata={"omit_empty": True})
    observed_accelerator_count: Annotated[int, ("minimum", 0)] = field(default=0, metadata={"omit_empty": True})
    progress: JSONMap = field(default_factory=dict, metadata={"omit_empty": True})
    update_existing: bool = field(default=False, metadata={"omit_empty": True})
    parent_attempt_ids: tuple[Identifier, ...] = field(default=(), metadata={"omit_empty": True})
    control_exp_id: Identifier | None = field(default=None, metadata={"omit_empty": True})
    card_id: Identifier | None = field(default=None, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class ProblemPayload(FrozenDTO):
    problem_id: Identifier
    state: ProblemState = ProblemState.SUSPECTED
    resolution_criteria: Annotated[str, ("minLength", 1)] | None = None
    severity: Literal["low", "medium", "high", "critical"] | None = None
    evidence_ref: Identifier | None = None
    criteria_met: bool = False
    question_ids: tuple[Identifier, ...] = ()


@dataclass(frozen=True, slots=True)
class LessonPayload(FrozenDTO):
    lesson_id: Identifier
    direction_assessment: DirectionAssessment
    implementation_status: ImplementationStatus
    applicability_scope: Annotated[JSONMap, ("minProperties", 1)]
    evidence_refs: Annotated[tuple[Identifier, ...], ("minItems", 1)]

    def __post_init__(self) -> None:
        FrozenDTO.__post_init__(self)
        if "looplab_branch" in self.applicability_scope:
            raise ValueError("Use the authority verdict command for scientific decisions")


@dataclass(frozen=True, slots=True)
class VerdictPayload(FrozenDTO):
    """Wire arguments for updating an existing attempt, without a new domain record."""

    attempt_id: Identifier
    scientific_assessment: ScientificAssessment
    implementation_assessment: ImplementationAssessment
    summary: Annotated[str, ("minLength", 1), ("maxLength", 4096)]
    evidence_refs: Annotated[tuple[Identifier, ...], ("minItems", 1)]
    tactical_decision: Literal["PIVOT"] | None = field(default=None, metadata={"omit_empty": True})

    def __post_init__(self) -> None:
        FrozenDTO.__post_init__(self)
        if self.scientific_assessment not in {
            ScientificAssessment.GO, ScientificAssessment.KILL, ScientificAssessment.INCONCLUSIVE,
        }:
            raise ValueError("Unsupported scientific decision")
        if (
            self.tactical_decision is not None
            and (
                self.tactical_decision != "PIVOT"
                or self.scientific_assessment != ScientificAssessment.INCONCLUSIVE
            )
        ):
            raise ValueError("Tactical PIVOT must pair with INCONCLUSIVE scientific assessment")
        if self.implementation_assessment == ImplementationAssessment.NOT_CHECKED:
            raise ValueError("An explicit implementation assessment is required")
        if (self.scientific_assessment in {ScientificAssessment.GO, ScientificAssessment.KILL}
                and self.implementation_assessment != ImplementationAssessment.CLEAN):
            raise ValueError("GO and hypothesis KILL require a clean implementation")
        if (not self.summary.strip() or not self.evidence_refs
                or len(set(self.evidence_refs)) != len(self.evidence_refs)
                or any(not ref.strip() or ref == self.attempt_id for ref in self.evidence_refs)):
            raise ValueError("A verdict requires distinct attributed evidence")


@dataclass(frozen=True, slots=True)
class _Submit(FrozenDTO):
    study_id: Identifier
    idempotency_key: Identifier | None = field(default=None, kw_only=True)
    protocol_rev: PositiveInt | None = field(default=None, kw_only=True)
    driver_term: PositiveInt | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class SubmitCard(_Submit):
    payload: CardPayload
    kind: Literal["card"] = "card"


@dataclass(frozen=True, slots=True)
class SubmitArtifact(_Submit):
    payload: ArtifactPayload
    kind: Literal["artifact"] = "artifact"


@dataclass(frozen=True, slots=True)
class SubmitExperiment(_Submit):
    payload: ExperimentPayload
    kind: Literal["experiment"] = "experiment"


@dataclass(frozen=True, slots=True)
class SubmitEval(_Submit):
    payload: EvalPayload
    kind: Literal["eval"] = "eval"


@dataclass(frozen=True, slots=True)
class SubmitAmend(_Submit):
    payload: AmendPayload
    kind: Literal["amend"] = "amend"


@dataclass(frozen=True, slots=True)
class SubmitAdopt(_Submit):
    payload: AdoptPayload
    kind: Literal["adopt"] = "adopt"


@dataclass(frozen=True, slots=True)
class SubmitProblem(_Submit):
    payload: ProblemPayload
    kind: Literal["problem"] = "problem"


@dataclass(frozen=True, slots=True)
class SubmitLesson(_Submit):
    payload: LessonPayload
    kind: Literal["lesson"] = "lesson"


@dataclass(frozen=True, slots=True)
class SubmitVerdict(_Submit):
    payload: VerdictPayload
    kind: Literal["verdict"] = "verdict"


@dataclass(frozen=True, slots=True)
class SubmitDisclosure(_Submit):
    payload: ProtectedDisclosure
    kind: Literal["protected_disclosure"] = "protected_disclosure"


SubmitCommand = (
    SubmitCard | SubmitArtifact | SubmitExperiment | SubmitEval | SubmitAmend | SubmitAdopt
    | SubmitProblem | SubmitLesson | SubmitVerdict | SubmitDisclosure
)


@dataclass(frozen=True, slots=True)
class AckCommand(FrozenDTO):
    obligation_id: Identifier
    claim_rev: PositiveInt
    status: Literal["ok", "partial", "failed"]
    envelope: TaskEnvelope
    payload: JSONMap = field(default_factory=dict)
    idempotency_key: Identifier | None = None


@dataclass(frozen=True, slots=True)
class Finding(FrozenDTO):
    text: str
    fact_refs: tuple[Identifier, ...] = ()


@dataclass(frozen=True, slots=True)
class FinishCommand(FrozenDTO):
    study_id: Identifier
    intent: Literal["complete", "abort"]
    summary: str
    fact_refs: tuple[Identifier, ...] = ()
    findings: tuple[Finding, ...] = ()
    force_reason: str | None = None
    protocol_rev: PositiveInt | None = None
    driver_term: PositiveInt | None = None
    idempotency_key: Identifier | None = None
    require_verdicts: bool = field(default=False, metadata={"omit_empty": True})
    skip_report_obligations: bool = field(default=False, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class StatusCommand(FrozenDTO):
    study_id: Identifier | None = None
    detail: Literal["meter", "full"] = "meter"
    cursor: Cursor | None = None
    scope_key: Identifier = "default"


@dataclass(frozen=True, slots=True)
class NextCommand(FrozenDTO):
    study_id: Identifier | None = None
    kinds: tuple[Identifier, ...] = ()
    claim: bool = False
    timeout_s: Timeout = 0
    idempotency_key: Identifier | None = None
    lease_ttl_s: LeaseTTL | None = None
    renew_obligation_id: Identifier | None = None
    claim_rev: PositiveInt | None = None
    target_obligation_id: Identifier | None = field(default=None, metadata={"omit_empty": True})


@dataclass(frozen=True, slots=True)
class WaitCommand(FrozenDTO):
    targets: tuple[Identifier, ...] = ()
    after_cursor: Cursor | None = None
    timeout_s: Timeout = 120
    mode: Literal["all", "any"] = "all"
    study_id: Identifier | None = field(default=None, metadata={"omit_none": True})
    on_stage: tuple[Identifier, ...] = field(default=(), metadata={"omit_empty": True})


Command = StartCommand | SubmitCommand | AckCommand | FinishCommand | StatusCommand | NextCommand | WaitCommand


class CommandSpec(NamedTuple):
    request: object
    description: str
    writes: bool


COMMANDS = MappingProxyType({
    "start": CommandSpec(StartCommand, "Create or join an explicit study and acquire its driver seat.", True),
    "submit": CommandSpec(
        SubmitCommand,
        "Submit study work, evidence, amendments, problems, lessons, or protected disclosures.",
        True,
    ),
    "ack": CommandSpec(AckCommand, "Acknowledge a claimed obligation with acceptance evidence.", True),
    "finish": CommandSpec(FinishCommand, "Request study completion or abort.", True),
    "status": CommandSpec(StatusCommand, "Read the compact meter or a full projection.", False),
    "next": CommandSpec(
        NextCommand | WaitCommand, "Peek or claim an obligation, or wait for targets to settle.", False,
    ),
})


def verb_spec(verb: str) -> CommandSpec:
    if verb == "wait":
        return CommandSpec(WaitCommand, COMMANDS["next"].description, False)
    try:
        return COMMANDS[verb]
    except KeyError:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Unknown command verb") from None


def request_fields(model: type[FrozenDTO]) -> list[tuple[Field[object], object, bool]]:
    hints = get_type_hints(model, include_extras=True)
    return [
        (item, hints[item.name], item.default is MISSING and item.default_factory is MISSING
         or item.name == "kind" and issubclass(model, _Submit))
        for item in fields(model)
    ]


def _check_bound(value: object, rule: str, limit: int) -> bool:
    if rule == "minimum":
        return value >= limit
    if rule == "maximum":
        return value <= limit
    if rule in {"minLength", "minItems", "minProperties"}:
        return len(value) >= limit
    if rule == "maxLength":
        return len(value) <= limit
    raise AssertionError(f"Unknown schema constraint {rule}")


def decode_value(model: object, value: object, path: str = "$") -> object:
    """Decode using the same annotations used to generate transport schemas."""
    origin, args = get_origin(model), get_args(model)
    if origin is Annotated:
        decoded = decode_value(args[0], value, path)
        for rule, limit in args[1:]:
            if not _check_bound(decoded, rule, limit):
                raise ValueError(f"{path} violates {rule} {limit}")
        return decoded
    if origin in (UnionType, Union):
        if model == SubmitCommand and isinstance(value, Mapping):
            for variant in args:
                if value.get("kind") == get_args(get_type_hints(variant)["kind"])[0]:
                    return decode_value(variant, value, path)
            raise ValueError(f"{path}.kind must identify a submit variant")
        if isinstance(value, Mapping) and args == (NextCommand, WaitCommand):
            is_wait = any(key in value for key in ("targets", "mode", "on_stage", "after_cursor"))
            return decode_value(WaitCommand if is_wait else NextCommand, value, path)
        for variant in args:
            try:
                return decode_value(variant, value, path)
            except ValueError:
                continue
        raise ValueError(f"{path} does not match an allowed type")
    if origin is Literal:
        if any(type(value) is type(item) and value == item for item in args):
            return value
        raise ValueError(f"{path} does not match an allowed value")
    if origin is tuple and type(value) in (tuple, list):
        return tuple(decode_value(args[0], item, f"{path}[{i}]") for i, item in enumerate(value))
    if origin is Mapping and isinstance(value, Mapping):
        canonical_json(value)
        if args and args[1] is not object:
            return {decode_value(args[0], k, path): decode_value(args[1], v, path) for k, v in value.items()}
        return value
    if isinstance(model, type) and issubclass(model, StrEnum):
        return model(value)
    if isinstance(model, type) and issubclass(model, FrozenDTO) and isinstance(value, Mapping):
        model_fields = request_fields(model)
        if set(value) - {item.name for item, _, _ in model_fields}:
            raise ValueError(f"{path} contains unknown fields")
        kwargs = {}
        for item, annotation, required in model_fields:
            if item.name in value:
                kwargs[item.name] = decode_value(annotation, value[item.name], f"{path}.{item.name}")
            elif required:
                raise ValueError(f"{path}.{item.name} is required")
        return model(**kwargs)
    if model is datetime and isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError(f"{path} requires an ISO 8601 timestamp") from None
        if timestamp.utcoffset() is None:
            raise ValueError(f"{path} requires a time zone")
        return timestamp
    if model is float and type(value) in (int, float) and isfinite(value):
        return float(value)
    if type(value) is model:
        return value
    raise ValueError(f"{path} has an invalid type")


def parse_command(verb: str, arguments: JSONMap) -> Command:
    """Validate a version-1 command, including cross-field request constraints."""
    try:
        canonical_json(arguments)
        command = decode_value(verb_spec(verb).request, arguments)
    except (ValueError, TypeError, RecursionError, OverflowError) as error:
        # Field-path validation errors are authored above. Serialization failures and
        # enum conversion errors can include the raw input, which is not a wire diagnostic.
        message = str(error) if str(error).startswith("$") else "Invalid command arguments"
        raise ProtocolError(ErrorCode.INVALID_REQUEST, message) from None
    if isinstance(command, StartCommand):
        creating = command.create_spec is not None
        if creating == (command.study_id is not None):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Choose exactly one of study_id and create_spec")
        if creating and command.domain is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Creating a study requires a domain")
    if isinstance(command, WaitCommand) and not command.targets and command.study_id is None:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Wait requires at least one target or a study_id")
    return command
