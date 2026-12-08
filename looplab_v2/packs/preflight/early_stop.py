"""Conservative loss trajectory, ASHA same-rung monitor, and fidelity calibration."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import combinations
from math import ceil, fsum, hypot, isfinite
from statistics import median

from looplab_v2.protocol.dto import MeasurementValidity, content_digest


@dataclass(frozen=True, slots=True)
class LossPoint:
    progress: float
    loss: float


@dataclass(frozen=True, slots=True)
class LossTrajectory:
    trend: str
    points: int
    anomalous: bool

    @property
    def vetoes_stop(self) -> bool:
        return self.trend == "descending" and not self.anomalous


def loss_trajectory(
    points: Sequence[LossPoint], *, window: int = 6, min_relative_change: float = 0.02,
) -> LossTrajectory:
    """Summarize candidate-reported loss for a one-way veto on intervention."""
    if window < 4 or not isfinite(min_relative_change) or min_relative_change < 0:
        raise ValueError("Invalid loss trajectory controls")
    recent = points[-window:]
    if any(not isfinite(point.progress) or point.progress < 0 or not isfinite(point.loss) for point in recent):
        return LossTrajectory("unknown", len(recent), True)
    if any(left.progress >= right.progress for left, right in zip(recent[:-1], recent[1:], strict=True)):
        return LossTrajectory("unknown", len(recent), True)
    if len(recent) < 4:
        return LossTrajectory("unknown", len(recent), False)
    first, last = recent[0].loss, recent[-1].loss
    scale = max(abs(first), abs(last), 1e-12)
    change = last / scale - first / scale
    deltas = [
        right.loss > left.loss
        for left, right in zip(recent[:-1], recent[1:], strict=True)
        if right.loss != left.loss
    ]
    if change < -min_relative_change and deltas and sum(deltas) <= len(deltas) / 3:
        trend = "descending"
    elif change > min_relative_change and deltas and sum(deltas) >= 2 * len(deltas) / 3:
        trend = "ascending"
    else:
        trend = "flat_or_mixed"
    return LossTrajectory(trend, len(recent), False)


@dataclass(frozen=True, slots=True)
class RungSample:
    attempt_id: str
    ruler: str
    resource: int
    resource_unit: str
    value: float
    evidence_ref: str
    validity: MeasurementValidity = MeasurementValidity.NOT_MEASURED
    trust_flags: tuple[str, ...] = ()

    @property
    def rung(self) -> tuple[str, int, str]:
        return self.ruler, self.resource, self.resource_unit

    @property
    def usable(self) -> bool:
        return (
            bool(self.attempt_id and self.ruler and self.resource_unit and self.evidence_ref)
            and type(self.resource) is int and self.resource > 0
            and type(self.value) in (int, float) and isfinite(self.value) and not self.trust_flags
            and self.validity in {MeasurementValidity.VALID_OBSERVED, MeasurementValidity.VALID_PROTECTED}
        )


class AshaDecision(StrEnum):
    INSUFFICIENT = "insufficient"
    CONTINUE = "continue"
    REVIEW = "review"
    STOP_RECOMMENDED = "stop_recommended"


@dataclass(frozen=True, slots=True)
class StopReview:
    input_digest: str
    recommends_stop: bool
    confidence: float
    evidence_ref: str


@dataclass(frozen=True, slots=True)
class AshaResult:
    decision: AshaDecision
    reason: str
    peers: int
    cutoff: float | None = None
    input_digest: str | None = None


def asha_rung_monitor(
    sample: RungSample, peers: Iterable[RungSample], *, direction: str, rungs: Sequence[int],
    reduction_factor: int = 3, min_peers: int = 3, trajectory: LossTrajectory | None = None,
    enabled: bool = False, review: StopReview | None = None, review_threshold: float = 0.9,
) -> AshaResult:
    """Rank against current, independently observed samples from the same rung."""
    if (direction not in {"min", "max"} or reduction_factor < 2 or min_peers < 2
            or not rungs or any(type(rung) is not int or rung < 1 for rung in rungs)
            or tuple(sorted(set(rungs))) != tuple(rungs) or not 0 <= review_threshold <= 1):
        raise ValueError("Invalid ASHA controls")

    if not sample.usable or sample.resource not in rungs:
        return AshaResult(AshaDecision.INSUFFICIENT, "Current observed rung is unavailable.", 0)
    if sample.resource == rungs[-1]:
        return AshaResult(AshaDecision.CONTINUE, "The sample reached the final rung.", 0)
    matched: dict[str, RungSample] = {}
    for peer in peers:
        if peer.usable and peer.rung == sample.rung and peer.attempt_id != sample.attempt_id:
            if peer.attempt_id in matched and matched[peer.attempt_id] != peer:
                raise ValueError("Conflicting records for a peer at the same rung")
            matched[peer.attempt_id] = peer
    n = len(matched)
    if n < max(min_peers, reduction_factor):
        return AshaResult(AshaDecision.INSUFFICIENT, "Too few comparable peers at this rung.", n)
    scores = sorted((peer.value for peer in matched.values()), reverse=direction == "max")
    cutoff = scores[ceil(n / reduction_factor) - 1]
    digest = content_digest((sample, tuple(sorted(matched.items())), direction, tuple(rungs),
                             reduction_factor, min_peers, review_threshold, trajectory))
    worse = sample.value < cutoff if direction == "max" else sample.value > cutoff
    if not worse:
        return AshaResult(AshaDecision.CONTINUE, "The sample meets the rung cutoff.", n, cutoff, digest)
    if trajectory is not None and trajectory.vetoes_stop:
        return AshaResult(AshaDecision.CONTINUE, "Candidate-reported loss is still descending.", n, cutoff, digest)
    if (enabled and review is not None and review.input_digest == digest and review.recommends_stop
            and review.evidence_ref and review_threshold <= review.confidence <= 1.0):
        return AshaResult(AshaDecision.STOP_RECOMMENDED, "A current review concurs with rung underperformance.",
                          n, cutoff, digest)
    return AshaResult(AshaDecision.REVIEW, "Observed rung underperformance needs current review.",
                      n, cutoff, digest)


@dataclass(frozen=True, slots=True)
class FidelityPair:
    candidate_id: str
    cheap: RungSample
    full: RungSample


@dataclass(frozen=True, slots=True)
class FidelityAgreement:
    cohort_digest: str
    scope: str
    concordant: int
    discordant: int
    ties: int
    agreement: float | None
    spearman: float | None
    cross_boundary_pairs: int
    cross_boundary_agreement: float | None
    calibrated: bool
    missing_candidates: tuple[str, ...]


def _ranks(values: Sequence[float]) -> tuple[float, ...]:
    positions: dict[float, list[int]] = defaultdict(list)
    for rank, value in enumerate(sorted(values)):
        positions[value].append(rank)
    averages = {value: float(median(ranks)) for value, ranks in positions.items()}
    return tuple(averages[value] for value in values)


def _spearman(left: Sequence[float], right: Sequence[float]) -> float | None:
    if len(left) < 3:
        return None
    center = (len(left) - 1) / 2
    a = tuple(rank - center for rank in _ranks(left))
    b = tuple(rank - center for rank in _ranks(right))
    norm = hypot(*a) * hypot(*b)
    return max(-1.0, min(1.0, fsum(x * y for x, y in zip(a, b, strict=True)) / norm)) if norm else None


def fidelity_agreement(
    pairs: Iterable[FidelityPair], *, roster: Mapping[str, str], cheap_rung: tuple[str, int, str],
    full_rung: tuple[str, int, str], min_agreement: float = 0.8, min_pairs: int = 3,
) -> FidelityAgreement:
    """Describe observed agreement and calibrate only on complete retained/rejected cohorts."""
    if (cheap_rung[0] == full_rung[0] or not 0 < min_agreement <= 1 or min_pairs < 1
            or set(roster.values()) - {"retained", "rejected"}
            or any(not ruler or type(resource) is not int or resource < 1 or not unit
                   for ruler, resource, unit in (cheap_rung, full_rung))):
        raise ValueError("Invalid calibration rulers, thresholds or cohort dispositions")
    observed = {}
    seen = set()
    attempts = set()
    for pair in pairs:
        key = pair.candidate_id
        if key not in roster or key in seen:
            raise ValueError("Calibration pairs must belong to distinct frozen cohort members")
        seen.add(key)
        if (pair.cheap.rung == cheap_rung and pair.full.rung == full_rung and pair.cheap.usable
                and pair.full.usable and pair.full.validity == MeasurementValidity.VALID_PROTECTED):
            identities = {(sample.attempt_id, sample.rung) for sample in (pair.cheap, pair.full)}
            if identities & attempts or pair.cheap.evidence_ref == pair.full.evidence_ref:
                raise ValueError("Calibration requires distinct cheap and full measurements per candidate")
            attempts.update(identities)
            observed[key] = pair

    concordant = discordant = ties = cross = cross_concordant = 0
    ordered = [observed[key] for key in sorted(observed)]
    for left, right in combinations(ordered, 2):
        cheap_left, cheap_right = left.cheap.value, right.cheap.value
        full_left, full_right = left.full.value, right.full.value
        if cheap_left == cheap_right or full_left == full_right:
            ties += 1
            continue
        agrees = (cheap_left > cheap_right) == (full_left > full_right)
        concordant += agrees
        discordant += not agrees
        if roster[left.candidate_id] != roster[right.candidate_id]:
            cross += 1
            cross_concordant += agrees
    total = concordant + discordant
    agreement = concordant / total if total else None
    cross_agreement = cross_concordant / cross if cross else None
    missing = tuple(sorted(set(roster) - observed.keys()))
    if set(roster.values()) == {"retained", "rejected"} and not missing:
        scope = "complete_retained_and_rejected_cohort"
    elif {roster[key] for key in observed} == {"retained"}:
        scope = "promoted_only"
    else:
        scope = "incomplete_cohort"
    calibrated = (
        scope == "complete_retained_and_rejected_cohort" and total >= min_pairs
        and agreement is not None and agreement >= min_agreement
        and cross_agreement is not None and cross_agreement >= min_agreement
    )
    digest = content_digest((roster, cheap_rung, full_rung, min_agreement, min_pairs, tuple(ordered)))
    return FidelityAgreement(digest, scope, concordant, discordant, ties, agreement,
                             _spearman([row.cheap.value for row in ordered], [row.full.value for row in ordered]),
                             cross, cross_agreement, calibrated, missing)
