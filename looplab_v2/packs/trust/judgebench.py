"""Held-back accuracy and pairwise agreement for verifier promotion."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from math import sqrt
from statistics import NormalDist

from looplab_v2.protocol.dto import FrozenDTO, JSONMap, content_digest


class Lifecycle(StrEnum):
    SHADOW = "shadow"
    ADVISORY = "advisory"
    BLOCKING = "blocking"


@dataclass(frozen=True, slots=True)
class JudgeFixture(FrozenDTO):
    fixture_id: str
    payload: JSONMap
    finding_expected: bool


@dataclass(frozen=True, slots=True)
class JudgeScore:
    true_positives: int
    false_positives: int
    true_negatives: int
    false_negatives: int
    positive_abstentions: int
    negative_abstentions: int

    @property
    def count(self) -> int:
        return (self.true_positives + self.true_negatives + self.false_positives +
                self.false_negatives + self.positive_abstentions + self.negative_abstentions)

    @property
    def accuracy(self) -> float:
        return (self.true_positives + self.true_negatives) / self.count if self.count else 0.0

    @property
    def precision(self) -> float:
        findings = self.true_positives + self.false_positives
        return self.true_positives / findings if findings else 0.0

    @property
    def recall(self) -> float:
        positives = self.true_positives + self.false_negatives + self.positive_abstentions
        return self.true_positives / positives if positives else 0.0

    def precision_lower(self, confidence: float = 0.95) -> float:
        if not 0.5 < confidence < 1:
            raise ValueError("Confidence must lie between 0.5 and 1")
        n = self.true_positives + self.false_positives
        if not n:
            return 0.0
        z = NormalDist().inv_cdf(confidence)
        p = self.precision
        return max(0.0, (p + z * z / (2 * n) - z * sqrt((p * (1 - p) + z * z / (4 * n)) / n))
                   / (1 + z * z / n))


@dataclass(frozen=True, slots=True)
class Agreement:
    raters: tuple[str, str]
    fraction: float
    kappa: float | None


@dataclass(frozen=True, slots=True)
class BenchmarkReport(FrozenDTO):
    corpus_digest: str
    scores: Mapping[str, JudgeScore]
    agreement: tuple[Agreement, ...]


Judge = Callable[[JSONMap], bool | None]


def benchmark(
    held_back: Iterable[JudgeFixture], judges: Mapping[str, Judge], *,
    development_fixture_ids: Iterable[str] = (), development_payload_digests: Iterable[str] = (),
) -> BenchmarkReport:
    """Pass only inputs to judges and score independently of peer agreement."""
    fixtures = tuple(sorted(held_back, key=lambda row: row.fixture_id))
    ids = {row.fixture_id for row in fixtures}
    digests = {content_digest(row.payload) for row in fixtures}
    if not fixtures or not judges or "" in ids or len(ids) != len(fixtures) or len(digests) != len(fixtures):
        raise ValueError("Benchmark requires unique held-back fixtures and at least one judge")
    if ids.intersection(development_fixture_ids) or digests.intersection(development_payload_digests):
        raise ValueError("Benchmark fixtures overlap development")
    if {row.finding_expected for row in fixtures if type(row.finding_expected) is bool} != {False, True}:
        raise ValueError("Benchmark requires held-back positive and negative fixtures")
    if any(type(row.finding_expected) is not bool for row in fixtures):
        raise ValueError("Benchmark labels must be boolean")
    votes: dict[str, list[bool | None]] = {}
    scores = {}
    for name, judge in sorted(judges.items()):
        answers = []
        for row in fixtures:
            try:
                vote = judge(row.payload)
            except Exception:  # noqa: BLE001 — An unavailable judge is scored as an abstention.
                vote = None
            answers.append(vote if type(vote) is bool else None)
        votes[name] = answers
        counts = Counter(zip((row.finding_expected for row in fixtures), answers, strict=True))
        scores[name] = JudgeScore(counts[True, True], counts[False, True], counts[False, False],
                                  counts[True, False], counts[True, None], counts[False, None])
    pairs = []
    names = tuple(votes)
    for index, first in enumerate(names):
        for second in names[index + 1:]:
            a, b = votes[first], votes[second]
            count_a, count_b = Counter(a), Counter(b)
            observed = sum(x is y for x, y in zip(a, b, strict=True)) / len(fixtures)
            expected = sum(count_a[vote] * count_b[vote] for vote in (True, False, None)) / len(fixtures) ** 2
            pairs.append(Agreement((first, second), observed,
                                   (observed - expected) / (1 - expected) if expected < 1 else None))
    return BenchmarkReport(content_digest(fixtures), scores, tuple(pairs))


@dataclass(frozen=True, slots=True)
class PromotionDecision:
    allowed: bool
    reasons: tuple[str, ...]


def gate_promotion(
    report: BenchmarkReport, judge: str, current: Lifecycle, target: Lifecycle, *,
    selftest_passed: bool, shadow_replay_passed: bool = False, owner_approved: bool = False,
    canary_passed: bool = False,
) -> PromotionDecision:
    """Gate one lifecycle step using labeled accuracy and rollout evidence."""
    transitions = {Lifecycle.SHADOW: Lifecycle.ADVISORY, Lifecycle.ADVISORY: Lifecycle.BLOCKING}
    if current not in transitions or transitions[current] != target:
        return PromotionDecision(False, ("Promotion must advance one lifecycle step",))
    score = report.scores.get(judge)
    if score is None:
        return PromotionDecision(False, ("Judge has no held-back result",))
    reasons = []
    if not selftest_passed:
        reasons.append("Positive and negative selftest fixtures must pass")
    if not shadow_replay_passed:
        reasons.append("Shadow replay must pass")
    precision, recall = (0.9, 0.8) if target == Lifecycle.BLOCKING else (0.7, 0.6)
    if score.precision < precision or score.recall < recall:
        reasons.append("Held-back precision or recall is below the gate")
    if target == Lifecycle.BLOCKING:
        if score.precision_lower() < 0.75:
            reasons.append("Lower precision bound is below the blocking gate")
        if not owner_approved or not canary_passed:
            reasons.append("Blocking requires owner approval and a successful canary")
    return PromotionDecision(not reasons, tuple(reasons))
