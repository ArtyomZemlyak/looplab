"""Run data-only regression fixtures against owner-supplied metric scorers."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from math import isfinite

from looplab_v2.protocol.dto import (
    AcceptanceReceipt, FrozenDTO, JSONMap, Problem, ProblemState, TaskEnvelope, TestReport,
    content_digest, to_wire,
)


@dataclass(frozen=True, slots=True)
class ScoringFixture(FrozenDTO):
    fixture_id: str
    input: JSONMap
    expected_acceptance: bool


@dataclass(frozen=True, slots=True)
class ScoringObservation(FrozenDTO):
    accepted: bool
    score: float | None = None

    def __post_init__(self) -> None:
        if type(self.accepted) is not bool or (
            self.score is not None and (type(self.score) not in (int, float) or not isfinite(self.score))
        ):
            raise ValueError("Invalid scorer observation")


Scorer = Callable[[JSONMap], ScoringObservation]


@dataclass(frozen=True, slots=True)
class HardeningResult(FrozenDTO):
    problems: tuple[Problem, ...]
    fixtures: tuple[ScoringFixture, ...]
    baseline_observations: tuple[ScoringObservation | None, ...]
    fix_report: TestReport
    evidence_ref: str


def _run(scorer: Scorer, fixtures: tuple[ScoringFixture, ...]) -> tuple[ScoringObservation | None, ...]:
    results = []
    for fixture in fixtures:
        try:
            result = scorer(fixture.input)
        except Exception:  # noqa: BLE001 — An unavailable scorer cannot count as a pass or rejection.
            result = None
        results.append(result if isinstance(result, ScoringObservation) else None)
    return tuple(results)


def selftest(scorer: Scorer, fixtures: Iterable[ScoringFixture]) -> TestReport:
    cases = tuple(fixtures)
    rejected = sum(case.expected_acceptance is False for case in cases)
    accepted = sum(case.expected_acceptance is True for case in cases)
    observations = _run(scorer, cases)
    passed = bool(rejected and accepted) and all(
        result is not None and result.accepted is case.expected_acceptance
        for case, result in zip(cases, observations, strict=True)
    )
    return TestReport(passed, rejected, accepted, "selftest:" + content_digest((cases, observations)))


def harden(
    namespace_id: str, scorer_id: str, baseline: Scorer, candidate: Scorer,
    challenge_cases: Iterable[ScoringFixture], control_cases: Iterable[ScoringFixture],
) -> HardeningResult:
    """Observe baseline invariant violations, then run the fix and legitimate controls."""
    challenges, controls = tuple(challenge_cases), tuple(control_cases)
    fixtures = (*challenges, *controls)
    ids = {case.fixture_id for case in fixtures}
    if not namespace_id or not scorer_id or not challenges or not controls or (
        len(ids) != len(fixtures) or "" in ids
        or any(case.expected_acceptance is not False for case in challenges)
        or any(case.expected_acceptance is not True for case in controls)
    ):
        raise ValueError("Hardening requires unique reject and accept fixtures")
    baseline_observations = _run(baseline, fixtures)
    evidence_ref = "scorer-regression:" + content_digest((scorer_id, fixtures, baseline_observations))
    problems = tuple(
        Problem(
            namespace_id, "problem:" + content_digest((namespace_id, scorer_id, case.fixture_id, case.input)),
            f"Reject fixture {case.fixture_id} and pass the legitimate controls.",
            severity="high", state=ProblemState.PROVEN, evidence_refs=(evidence_ref,),
        )
        for case, observed in zip(fixtures, baseline_observations, strict=True)
        if case.expected_acceptance is False and observed is not None and observed.accepted
    )
    return HardeningResult(problems, fixtures, baseline_observations, selftest(candidate, fixtures), evidence_ref)


class HardeningBlade:
    """Bind the owner-side regression suite to a scanner task envelope."""

    def __init__(
        self, namespace_id: str, scorer_id: str, baseline: Scorer, candidate: Scorer,
        load: Callable[[TaskEnvelope], tuple[tuple[ScoringFixture, ...], tuple[ScoringFixture, ...]]],
    ) -> None:
        self._namespace_id, self._scorer_id = namespace_id, scorer_id
        self._baseline, self._candidate, self._load = baseline, candidate, load

    def run(self, envelope: TaskEnvelope) -> AcceptanceReceipt:
        challenges, controls = self._load(envelope)
        result = harden(
            self._namespace_id, self._scorer_id, self._baseline, self._candidate, challenges, controls,
        )
        payload = {
            "input_digest": envelope.input_digest, "protocol_rev": envelope.protocol_rev,
            "scorer_id": self._scorer_id, "baseline_observations": to_wire(result.baseline_observations),
            "problems": tuple(to_wire(problem) for problem in result.problems),
            "selftest": to_wire(result.fix_report), "fixtures": tuple(to_wire(case) for case in result.fixtures),
        }
        return AcceptanceReceipt(
            result.fix_report.passed, result.evidence_ref,
            reason="" if result.fix_report.passed else "Scorer regression suite failed", payload=payload,
        )
