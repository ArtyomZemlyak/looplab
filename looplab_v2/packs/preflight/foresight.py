"""FOREAGENT-style predict-before-execute ranking and distinct best-of-N receipts."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from math import fsum, isfinite

from looplab_v2.protocol.dto import (
    Attempt, AttemptState, EvalContract, Experiment, FrozenDTO, ImplementationAssessment, JSONMap,
    MeasurementValidity, Problem, ProblemState, ScientificAssessment, content_digest,
)

from ..memory.lessons import Case, retrieve_cases
from .surrogate import NumericSurrogate, SurrogatePrediction


@dataclass(frozen=True, slots=True)
class Candidate(FrozenDTO):
    candidate_id: str
    statement: str
    params: JSONMap = field(default_factory=dict)
    exposed_problem_ids: tuple[str, ...] = ()
    code_closure_digest: str = ""
    applied_config_digest: str = ""


@dataclass(frozen=True, slots=True)
class ForecastInput:
    candidate: Candidate
    cases: tuple[Case, ...]
    problems: tuple[Problem, ...]
    surrogate: SurrogatePrediction | None


@dataclass(frozen=True, slots=True)
class CandidatePrediction:
    candidate_id: str
    utility: float
    case_ids: tuple[str, ...]
    problem_ids: tuple[str, ...]
    surrogate: SurrogatePrediction | None
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PredictionReceipt:
    input_digest: str
    namespace_id: str
    task_key: str
    ruler: str
    direction: str
    candidates: tuple[Candidate, ...]
    ranking: tuple[CandidatePrediction, ...]
    winner_id: str


def predict_before_execute(
    candidates: Iterable[Candidate], *, namespace_id: str, task_key: str, ruler: str, direction: str,
    cases: Iterable[Case] = (), problems: Iterable[Problem] = (), surrogate: NumericSurrogate | None = None,
    judge: Callable[[tuple[ForecastInput, ...]], Mapping[str, float]] | None = None,
    exploration: float = 0.0,
) -> PredictionReceipt:
    """Fuse a comparable numeric prior, episodic evidence and open implementation problems.

    An optional listwise judge returns utilities in [0, 1] from the same authorized evidence.
    """
    proposals = tuple(sorted(candidates, key=lambda row: row.candidate_id))
    if (not proposals or any(not row.candidate_id or not row.statement.strip() for row in proposals)
            or len({row.candidate_id for row in proposals}) != len(proposals)
            or not namespace_id or not task_key or not ruler or direction not in {"min", "max"}
            or not isfinite(exploration) or exploration < 0):
        raise ValueError("Prediction requires a unique candidate roster and known measurement scope")
    if surrogate is not None and (surrogate.ruler, surrogate.direction) != (ruler, direction):
        raise ValueError("Surrogate ruler or direction does not match the prediction")
    episodes = tuple(cases)
    active = {problem.problem_id: problem for problem in problems if problem.namespace_id == namespace_id
              and problem.state in {ProblemState.PROVEN, ProblemState.REOPENED, ProblemState.PARTIALLY_MITIGATED}
              and problem.evidence_refs}
    inputs = tuple(ForecastInput(
        row, retrieve_cases(row.statement, episodes, task_key=task_key, ruler=ruler, direction=direction),
        tuple(active[key] for key in sorted(set(row.exposed_problem_ids) & active.keys())),
        surrogate.predict(row.params) if surrogate else None,
    ) for row in proposals)
    judged = judge(inputs) if judge else {}
    ids = {row.candidate_id for row in proposals}
    if set(judged) - ids or any(type(score) not in (int, float) or not 0 <= score <= 1
                                for score in judged.values()):
        raise ValueError("Judge utilities must belong to the candidate roster and lie in [0, 1]")

    numeric = {
        row.candidate.candidate_id: surrogate.acquisition(row.surrogate, exploration=exploration)
        for row in inputs if surrogate is not None and row.surrogate is not None
    }
    historical = {}
    for row in inputs:
        metrics = [case.metric for case in row.cases if case.metric is not None]
        if metrics:
            scale = max(map(abs, metrics)) or 1.0
            mean = fsum(value / scale for value in metrics) / len(metrics)
            historical[row.candidate.candidate_id] = (mean if direction == "max" else -mean) * scale

    def percentiles(scores: Mapping[str, float]) -> dict[str, float]:
        utilities = sorted(set(scores.values()))
        if len(utilities) < 2:
            return dict.fromkeys(scores, 0.5)
        ranks = {score: rank / (len(utilities) - 1) for rank, score in enumerate(utilities)}
        return {key: ranks[score] for key, score in scores.items()}

    numeric_rank, historical_rank = percentiles(numeric), percentiles(historical)
    predictions = []
    for row in inputs:
        key = row.candidate.candidate_id
        prior = (0.50 * numeric_rank.get(key, 0.5) + 0.25 * historical_rank.get(key, 0.5)
                 + 0.25 * judged.get(key, 0.5))
        penalty = 0.25 * min(len(row.problems), 2)
        refs = {ref for source in (*row.cases, *row.problems) for ref in source.evidence_refs}
        if row.surrogate is not None:
            refs.update(row.surrogate.evidence_refs)
        predictions.append(CandidatePrediction(
            key, prior - penalty, tuple(case.case_id for case in row.cases),
            tuple(problem.problem_id for problem in row.problems), row.surrogate, tuple(sorted(refs)),
        ))
    ranking = tuple(sorted(predictions, key=lambda row: (-row.utility, row.candidate_id)))
    digest = content_digest((namespace_id, task_key, ruler, direction, inputs, judged, exploration))
    return PredictionReceipt(digest, namespace_id, task_key, ruler, direction, proposals, ranking,
                             ranking[0].candidate_id)


@dataclass(frozen=True, slots=True)
class Evaluation:
    candidate_id: str
    experiment: Experiment
    attempt: Attempt
    trust_flags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RankedMeasurement:
    candidate_id: str
    attempt_id: str
    experiment_id: str
    study_id: str
    protocol_rev: int
    eval_contract: EvalContract
    value: float
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PilotReceipt:
    prediction_digest: str
    ruler: str
    ranking: tuple[RankedMeasurement, ...]
    winner_id: str


@dataclass(frozen=True, slots=True)
class FullFidelityReceipt:
    prediction_digest: str
    ruler: str
    ranking: tuple[RankedMeasurement, ...]
    winner_id: str


def _rank_measurements(
    prediction: PredictionReceipt, evaluations: Iterable[Evaluation], *, ruler: str, protected: bool,
) -> tuple[RankedMeasurement, ...]:
    roster = {row.candidate_id: row for row in prediction.candidates}
    seen_candidates = set()
    seen_attempts = set()
    ranking = []
    scope = None
    for row in evaluations:
        exp, attempt = row.experiment, row.attempt
        candidate = roster.get(row.candidate_id)
        if candidate is None or row.candidate_id in seen_candidates or attempt.attempt_id in seen_attempts:
            raise ValueError("Each measurement must bind a distinct ranked candidate and attempt")
        seen_candidates.add(row.candidate_id)
        seen_attempts.add(attempt.attempt_id)
        contract = exp.eval_contract
        measurement_scope = (exp.study_id, exp.protocol_rev, exp.scope_key, contract,
                             attempt.inferential_tier, attempt.seed)
        if (contract.eval_contract_id != ruler or contract.direction != prediction.direction
                or (scope is not None and scope != measurement_scope)
                or (attempt.experiment_id, attempt.study_id, attempt.protocol_rev) != (
                    exp.experiment_id, exp.study_id, exp.protocol_rev,
                )
                or not candidate.code_closure_digest or not candidate.applied_config_digest
                or (attempt.source_digest, attempt.applied_config_digest) != (
                    candidate.code_closure_digest, candidate.applied_config_digest,
                )):
            raise ValueError("Measurement does not match the declared ruler, scope, or candidate code")
        scope = measurement_scope
        value = attempt.metrics.get(contract.endpoint)
        validities = {MeasurementValidity.VALID_PROTECTED}
        if not protected:
            validities.add(MeasurementValidity.VALID_OBSERVED)
        if (row.trust_flags or attempt.state != AttemptState.SUCCEEDED or not attempt.evidence_refs
                or attempt.measurement_validity not in validities or type(value) not in (int, float)
                or not isfinite(value) or attempt.scientific_assessment == ScientificAssessment.RETRACTED
                or attempt.implementation_assessment in {
                    ImplementationAssessment.DEFECTIVE_IMPL, ImplementationAssessment.INERT_PATH,
                    ImplementationAssessment.LEAKAGE_DETECTED,
                }):
            continue
        if protected and attempt.implementation_assessment != ImplementationAssessment.CLEAN:
            continue
        ranking.append(RankedMeasurement(
            row.candidate_id, attempt.attempt_id, exp.experiment_id, attempt.study_id,
            attempt.protocol_rev, contract, value, attempt.evidence_refs,
        ))
    sign = -1 if prediction.direction == "max" else 1
    return tuple(sorted(ranking, key=lambda row: (sign * row.value, row.candidate_id)))


def select_pilot_winner(
    prediction: PredictionReceipt, evaluations: Iterable[Evaluation], *, pilot_ruler: str,
) -> PilotReceipt | None:
    if not pilot_ruler or pilot_ruler == prediction.ruler:
        raise ValueError("Pilot and full-fidelity rulers must be distinct")
    ranking = _rank_measurements(prediction, evaluations, ruler=pilot_ruler, protected=False)
    return PilotReceipt(prediction.input_digest, pilot_ruler, ranking, ranking[0].candidate_id) if ranking else None


def select_full_fidelity_winner(
    prediction: PredictionReceipt, evaluations: Iterable[Evaluation],
) -> FullFidelityReceipt | None:
    ranking = _rank_measurements(prediction, evaluations, ruler=prediction.ruler, protected=True)
    return (FullFidelityReceipt(prediction.input_digest, prediction.ruler, ranking, ranking[0].candidate_id)
            if ranking else None)
