"""Episodic CASE memory and evidence-bound M6 comparison and lesson projections."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite

from looplab_v2.core.policy import KillList
from looplab_v2.protocol.dto import (
    AcceptanceReceipt, Attempt, AttemptState, Experiment, FrozenDTO, Guard, ImplementationAssessment, JSONMap,
    MeasurementValidity, Problem, ProblemOccurrence, ProblemState, ScientificAssessment, Study,
    TaskEnvelope, content_digest, to_wire,
)

from .hybrid_merge import lexical_scores


@dataclass(frozen=True, slots=True)
class Case(FrozenDTO):
    """One authorized episode, scoped to a task and the ruler that generated its outcome."""

    case_id: str
    task_key: str
    ruler: str
    direction: str
    context: str
    intervention: str
    outcome: str
    evidence_refs: tuple[str, ...]
    metric: float | None = None

    def __post_init__(self) -> None:
        FrozenDTO.__post_init__(self)
        if (
            not all((self.case_id, self.task_key, self.ruler, self.context, self.intervention,
                     self.outcome, self.evidence_refs))
            or not all(self.evidence_refs)
            or self.direction not in {"min", "max"}
            or (self.metric is not None and not isfinite(self.metric))
        ):
            raise ValueError("A CASE requires a scoped, evidence-bound episode")


def retrieve_cases(
    query: str, cases: Iterable[Case], *, task_key: str, ruler: str, direction: str, limit: int = 5,
) -> tuple[Case, ...]:
    """Recall similar authorized episodes on the same measurement ruler."""
    compatible = {
        row.case_id: row for row in cases
        if (row.task_key, row.ruler, row.direction) == (task_key, ruler, direction)
    }
    scores = lexical_scores(query, {
        key: f"{row.context} {row.intervention}" for key, row in compatible.items()
    })
    return tuple(compatible[key] for key in sorted(scores, key=lambda key: (-scores[key], key))
                 [:max(0, limit)])


@dataclass(frozen=True, slots=True)
class ComparisonInput:
    experiment: Experiment
    attempt: Attempt
    trust_flags: tuple[str, ...] = ()


class PairOutcome(StrEnum):
    GAIN = "gain"
    REGRESSION = "regression"
    TIE = "tie"
    NULL = "null"
    DEBUG = "debug"


@dataclass(frozen=True, slots=True)
class ComparisonPair:
    candidate_id: str
    control_id: str
    outcome: PairOutcome
    delta: float | None
    evidence_refs: tuple[str, ...]


def _valid_measurement(row: Attempt) -> bool:
    return row.state == AttemptState.SUCCEEDED and row.measurement_validity in {
        MeasurementValidity.VALID_OBSERVED, MeasurementValidity.VALID_PROTECTED,
    }


def _comparison_scope(row: ComparisonInput) -> tuple[object, ...]:
    exp, attempt = row.experiment, row.attempt
    return (exp.study_id, exp.protocol_rev, exp.scope_key, exp.eval_contract, attempt.inferential_tier,
            attempt.seed)


def _can_compare(row: ComparisonInput) -> bool:
    """Require a measured observation backed by evidence and free of trust flags."""
    return not row.trust_flags and bool(row.attempt.evidence_refs) and _valid_measurement(row.attempt)


def _index_comparisons(
    records: Iterable[ComparisonInput],
) -> tuple[dict[str, ComparisonInput], dict[str, list[ComparisonInput]]]:
    """Validate identities and index usable controls newest first within each experiment."""
    rows: dict[str, ComparisonInput] = {}
    controls: dict[str, list[ComparisonInput]] = {}
    for row in records:
        attempt, exp = row.attempt, row.experiment
        if (attempt.experiment_id, attempt.study_id, attempt.protocol_rev) != (
            exp.experiment_id, exp.study_id, exp.protocol_rev,
        ):
            raise ValueError("Attempt identity does not match the experiment")
        if attempt.attempt_id in rows:
            raise ValueError("Duplicate comparison attempt")
        rows[attempt.attempt_id] = row
        if _can_compare(row):
            controls.setdefault(exp.experiment_id, []).append(row)
    for candidates in controls.values():
        candidates.sort(key=lambda row: (-row.attempt.attempt_no, row.attempt.attempt_id))
    return rows, controls


def _matched_control(
    candidate: ComparisonInput, rows: dict[str, ComparisonInput], controls: dict[str, list[ComparisonInput]],
) -> Attempt | None:
    """Use lineage when compatible with the designated control experiment."""
    scope = _comparison_scope(candidate)
    parent = rows.get(candidate.attempt.parent_attempt_id or "")
    control_id = candidate.experiment.control_exp_id
    if control_id and (parent is None or parent.experiment.experiment_id != control_id):
        parent = next(
            (row for row in controls.get(control_id, ()) if _comparison_scope(row) == scope),
            None,
        )
    if (
        parent is not None and not parent.trust_flags and parent.attempt.evidence_refs
        and _comparison_scope(parent) == scope
    ):
        return parent.attempt
    return None


def _comparison_pair(candidate: ComparisonInput, control: Attempt) -> ComparisonPair | None:
    """Classify a matched pair from the observed endpoint and implementation evidence."""
    child = candidate.attempt
    if child.implementation_assessment in _FAILED_IMPL:
        return None
    contract = candidate.experiment.eval_contract
    if contract.direction not in {"min", "max"}:
        raise ValueError("Invalid metric direction")
    left, right = child.metrics.get(contract.endpoint), control.metrics.get(contract.endpoint)
    left_valid = type(left) in {int, float} and isfinite(left)
    delta = None
    if control.state in {AttemptState.FAILED, AttemptState.CRASHED} and left_valid:
        outcome = PairOutcome.DEBUG
    elif not _valid_measurement(control) or control.implementation_assessment in _FAILED_IMPL:
        return None
    elif not left_valid or type(right) not in {int, float} or not isfinite(right):
        outcome = PairOutcome.NULL
    else:
        delta = left - right if contract.direction == "max" else right - left
        if not isfinite(delta):
            return None
        outcome = PairOutcome.GAIN if delta > 0 else PairOutcome.REGRESSION if delta < 0 else PairOutcome.TIE
    refs = tuple(dict.fromkeys((*child.evidence_refs, *control.evidence_refs)))
    return ComparisonPair(child.attempt_id, control.attempt_id, outcome, delta, refs)


def _sample_strata(
    strata: dict[PairOutcome, deque[ComparisonPair]], k: int | None,
) -> tuple[ComparisonPair, ...]:
    """Take one pair per outcome in each pass until the sample is full."""
    result = []
    remaining = sum(map(len, strata.values())) if k is None else max(0, k)
    while remaining and strata:
        for category in tuple(strata):
            bucket = strata[category]
            if bucket:
                result.append(bucket.popleft())
                remaining -= 1
            if not bucket:
                del strata[category]
            if not remaining:
                break
    return tuple(result)


def select_comparison_pairs(
    records: Iterable[ComparisonInput], k: int | None = None,
    *, exclude: Iterable[tuple[str, str]] = (),
) -> tuple[ComparisonPair, ...]:
    """Use matched controls or lineage and stratify limited samples by observed outcome."""
    rows, controls = _index_comparisons(records)
    skipped = set(exclude)
    strata: dict[PairOutcome, deque[ComparisonPair]] = {outcome: deque() for outcome in (
        PairOutcome.NULL, PairOutcome.TIE, PairOutcome.DEBUG, PairOutcome.GAIN, PairOutcome.REGRESSION,
    )}
    for candidate_id, candidate in sorted(rows.items()):
        if not _can_compare(candidate):
            continue
        control = _matched_control(candidate, rows, controls)
        if control is None or candidate_id == control.attempt_id or (candidate_id, control.attempt_id) in skipped:
            continue
        pair = _comparison_pair(candidate, control)
        if pair is not None:
            strata[pair.outcome].append(pair)
    return _sample_strata(strata, k)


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


@dataclass(frozen=True, slots=True)
class Lesson(FrozenDTO):
    lesson_id: str
    direction_assessment: DirectionAssessment
    implementation_status: ImplementationStatus
    applicability_scope: JSONMap
    evidence_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        FrozenDTO.__post_init__(self)
        if not self.lesson_id or not self.applicability_scope or not self.evidence_refs or not all(self.evidence_refs):
            raise ValueError("Lessons require scope and evidence")
        if not isinstance(self.direction_assessment, DirectionAssessment) or not isinstance(
            self.implementation_status, ImplementationStatus,
        ):
            raise ValueError("Lessons require typed assessments")
        if (self.implementation_status == ImplementationStatus.VALID_IMPL) == (
            self.direction_assessment == DirectionAssessment.UNTESTED_DUE_TO_IMPL
        ):
            raise ValueError("Implementation failures leave the direction untested")


_FAILED_IMPL = {
    ImplementationAssessment.DEFECTIVE_IMPL: ImplementationStatus.REFUTED_DESIGN_INSTANCE,
    ImplementationAssessment.INERT_PATH: ImplementationStatus.INERT_PATH,
    ImplementationAssessment.LEAKAGE_DETECTED: ImplementationStatus.LEAKY_IMPL,
}


@dataclass(frozen=True, slots=True)
class LessonEffects:
    lesson: Lesson
    problem: Problem | None = None
    occurrence: ProblemOccurrence | None = None
    direction_strike: Guard | None = None


def classify_lesson(
    study: Study, experiment: Experiment, attempt: Attempt, *, evidence_ref: str,
    resolution_criteria: str = "Demonstrate the repaired implementation under a matched check.",
    guards: tuple[Guard, ...] = (),
) -> LessonEffects | None:
    """Project an accepted implementation or comparison finding onto two independent axes."""
    if (study.study_id, experiment.study_id, experiment.experiment_id, experiment.protocol_rev) != (
        attempt.study_id, attempt.study_id, attempt.experiment_id, attempt.protocol_rev,
    ):
        raise ValueError("Evidence scope does not match the attempt")
    if not evidence_ref or evidence_ref not in attempt.evidence_refs:
        raise ValueError("The evidence reference must bind the accepted finding")
    if attempt.scientific_assessment == ScientificAssessment.RETRACTED:
        return None
    impl = attempt.implementation_assessment
    scope = {
        "domain_id": study.domain_id, "scope_key": experiment.scope_key,
        "release_id": experiment.eval_contract.release_id,
        "eval_contract_id": experiment.eval_contract.eval_contract_id,
        "fingerprint": experiment.fingerprint,
    }
    strike = problem = occurrence = None
    if impl in _FAILED_IMPL:
        if not resolution_criteria.strip():
            raise ValueError("Problem resolution criteria are required")
        status = _FAILED_IMPL[impl]
        direction = DirectionAssessment.UNTESTED_DUE_TO_IMPL
        problem_id = "problem:" + content_digest((
            study.namespace_id, study.domain_id, experiment.scope_key, experiment.fingerprint,
            attempt.source_digest, attempt.applied_config_digest, status,
        ))
        problem = Problem(study.namespace_id, problem_id, resolution_criteria,
                          state=ProblemState.PROVEN, evidence_refs=(evidence_ref,))
        occurrence = ProblemOccurrence(
            "occurrence:" + content_digest((problem_id, attempt.attempt_id, evidence_ref)),
            study.namespace_id, problem_id, study.study_id, study.domain_id, experiment.experiment_id,
            attempt.attempt_id, experiment.eval_contract.release_id, evidence_ref, ProblemState.PROVEN,
        )
    elif impl == ImplementationAssessment.CLEAN and _valid_measurement(attempt):
        status = ImplementationStatus.VALID_IMPL
        direction = DirectionAssessment.INCONCLUSIVE
        if attempt.measurement_validity == MeasurementValidity.VALID_PROTECTED:
            if attempt.scientific_assessment == ScientificAssessment.GO:
                direction = DirectionAssessment.SUPPORTED
            elif attempt.scientific_assessment == ScientificAssessment.KILL:
                direction = DirectionAssessment.REFUTED
                if experiment.fingerprint:
                    strike = KillList.strike(
                        guards, study.namespace_id, study.domain_id, experiment.scope_key,
                        experiment.fingerprint, evidence_ref,
                    )
    else:
        return None
    lesson_id = "lesson:" + content_digest((study.namespace_id, attempt.attempt_id, evidence_ref,
                                           status, direction, scope))
    return LessonEffects(Lesson(lesson_id, direction, status, scope, (evidence_ref,)),
                         problem, occurrence, strike)


@dataclass(frozen=True, slots=True)
class LessonFinding:
    flagged: bool
    guidance: str
    advisory: bool = True


def lesson_guard(lesson: Lesson, *, asserts_direction_refuted: bool) -> LessonFinding:
    """Advise on the scope of a lesson claim without applying any authority changes."""
    if asserts_direction_refuted and lesson.direction_assessment != DirectionAssessment.REFUTED:
        return LessonFinding(True, "Scope the lesson to the tested design and its implementation evidence.")
    return LessonFinding(False, "The claim agrees with the recorded assessment.")


class LessonBlade:
    """Derive a scoped lesson from an accepted finding loaded by the knowledge worker."""

    def __init__(
        self, load: Callable[[TaskEnvelope], tuple[Study, Experiment, Attempt, str] | None],
    ) -> None:
        self._load = load

    def run(self, envelope: TaskEnvelope) -> AcceptanceReceipt:
        inputs = self._load(envelope)
        if inputs is None:
            return AcceptanceReceipt(False, needs_backfill=True, reason="Accepted finding unavailable.")
        study, experiment, attempt, evidence_ref = inputs
        if (study.namespace_id, study.study_id, attempt.protocol_rev) != (
            envelope.context.get("namespace_id"), envelope.context.get("study_id"), envelope.protocol_rev,
        ) or envelope.context.get("attempt_id", attempt.attempt_id) != attempt.attempt_id:
            return AcceptanceReceipt(False, needs_backfill=True, reason="Finding belongs to a different scope.")
        effects = classify_lesson(study, experiment, attempt, evidence_ref=evidence_ref)
        if effects is None:
            return AcceptanceReceipt(True, "lesson-review:" + content_digest((envelope, evidence_ref)),
                                     reason="The finding supports no current lesson.")
        payload = {"lesson": to_wire(effects.lesson), "input_digest": envelope.input_digest,
                   "protocol_rev": envelope.protocol_rev}
        if effects.problem is not None:
            payload.update(problem=to_wire(effects.problem), problem_occurrence=to_wire(effects.occurrence))
        return AcceptanceReceipt(True, "lesson-review:" + content_digest((envelope, payload)),
                                 payload=payload)
