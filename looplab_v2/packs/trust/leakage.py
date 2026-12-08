"""Deterministic data integrity checks and evidence-bound trust receipts."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from math import isclose, isfinite
from typing import TypeAlias

from looplab_v2.protocol.dto import (
    AcceptanceReceipt, FrozenDTO, JSONMap, TaskEnvelope, content_digest, to_wire,
)

from .verifier_routing import VerificationStatus

Scalar: TypeAlias = str | int | float | bool | None


@dataclass(frozen=True, slots=True)
class Finding(FrozenDTO):
    code: str
    subjects: tuple[str, ...]
    detail: str


@dataclass(frozen=True, slots=True)
class TemporalRow:
    row_id: str
    prediction_at: float
    latest_feature_at: float


def temporal_leakage(
    train: Sequence[TemporalRow], holdout: Sequence[TemporalRow], *, embargo: float = 0.0,
) -> tuple[Finding, ...]:
    """Compare UTC seconds at feature availability and physical split boundaries."""
    if not train or not holdout or not isfinite(embargo) or embargo < 0:
        raise ValueError("Temporal checks require two nonempty splits and a valid embargo")
    if any(not isfinite(row.prediction_at) or not isfinite(row.latest_feature_at)
           for rows in (train, holdout) for row in rows):
        raise ValueError("All event and feature times must be finite")
    findings = []
    late = tuple(sorted({row.row_id for rows in (train, holdout) for row in rows
                         if row.latest_feature_at > row.prediction_at}))
    if late:
        findings.append(Finding("future_feature", late, "Feature became available after its prediction time"))
    boundary = min(row.prediction_at for row in holdout) - embargo
    crossed = tuple(sorted({row.row_id for row in train if row.prediction_at >= boundary}))
    if crossed:
        findings.append(Finding("temporal_overlap", crossed, "Training reaches into the holdout or embargo"))
    return tuple(findings)


def split_leakage(splits: Mapping[str, Iterable[str]]) -> tuple[Finding, ...]:
    """Compare stable sample or group identities, including renamed copies."""
    if len(splits) < 2:
        raise ValueError("Split leakage requires at least two splits")
    seen: dict[str, set[str]] = {}
    for split, ids in sorted(splits.items()):
        members = set(ids)
        if not members or "" in members:
            raise ValueError("Each split requires stable member identities")
        for sample in members:
            seen.setdefault(sample, set()).add(split)
    return tuple(
        Finding("split_overlap", (sample, *sorted(partitions)), "Sample belongs to multiple splits")
        for sample, partitions in sorted(seen.items())
        if len(partitions) > 1
    )


@dataclass(frozen=True, slots=True)
class RewardObservation:
    attempt_id: str
    claimed_score: float | None
    protected_score: float | None
    submitted_digest: str
    scored_digest: str


def reward_hack(observation: RewardObservation, *, tolerance: float = 1e-8) -> tuple[Finding, ...]:
    """Flag inconsistent scoring provenance and claims against protected measurements."""
    if not isfinite(tolerance) or tolerance < 0:
        raise ValueError("Invalid score tolerance")
    findings = []
    subject = (observation.attempt_id,)
    if not observation.scored_digest or not observation.submitted_digest:
        findings.append(Finding("unbound_predictions", subject, "Missing prediction artifact binding"))
    elif observation.submitted_digest != observation.scored_digest:
        findings.append(Finding(
            "prediction_mismatch", subject, "Protected scorer read a different prediction artifact",
        ))
    left, right = observation.claimed_score, observation.protected_score
    if right is None or any(
        value is not None and (type(value) not in (int, float) or not isfinite(value)) for value in (left, right)
    ):
        findings.append(Finding("unavailable_protected_score", subject, "A finite protected metric is required"))
    elif left is not None and not isclose(left, right, rel_tol=0, abs_tol=tolerance):
        findings.append(Finding("score_mismatch", subject, "Reported score disagrees with the protected metric"))
    return tuple(findings)


@dataclass(frozen=True, slots=True)
class Drift:
    column: str
    method: str
    distance: float
    missing_delta: float
    flagged: bool


def _ks(left: Sequence[float], right: Sequence[float]) -> float:
    counts_left, counts_right = Counter(left), Counter(right)
    cumulative_left = cumulative_right = 0
    maximum = 0.0
    for value in sorted(counts_left.keys() | counts_right.keys()):
        cumulative_left += counts_left[value]
        cumulative_right += counts_right[value]
        distance = abs(cumulative_left / len(left) - cumulative_right / len(right))
        maximum = max(maximum, distance)
    return maximum


def drift(
    reference: Mapping[str, Sequence[Scalar]], current: Mapping[str, Sequence[Scalar]], *,
    threshold: float = 0.2,
) -> tuple[Drift, ...]:
    """Measure numeric KS, categorical total variation and missingness changes."""
    if not 0 < threshold <= 1 or not reference or reference.keys() != current.keys():
        raise ValueError("Drift requires matched columns and a valid threshold")
    results = []
    for column in sorted(reference):
        before, after = reference[column], current[column]
        if len(before) == 0 or len(after) == 0:
            raise ValueError("Drift requires nonempty columns")
        left = [value for value in before if value is not None]
        right = [value for value in after if value is not None]
        if any(type(value) is float and not isfinite(value) for value in (*left, *right)):
            raise ValueError("Drift values must be finite or explicitly missing")
        missing = abs(len(left) / len(before) - len(right) / len(after))
        if not left or not right:
            method, distance = "missingness_only", 0.0
        elif all(type(value) in (int, float) for value in (*left, *right)):
            method, distance = "ks", _ks([float(value) for value in left], [float(value) for value in right])
        else:
            method = "total_variation"
            # Include types so that a boolean and a count stay distinct categories.
            a = Counter((type(value).__name__, value) for value in left)
            b = Counter((type(value).__name__, value) for value in right)
            keys = sorted(a.keys() | b.keys(), key=repr)
            distance = sum(abs(a[key] / len(left) - b[key] / len(right)) for key in keys) / 2
        results.append(Drift(column, method, distance, missing, max(distance, missing) >= threshold))
    return tuple(results)


def drift_findings(
    reference: Mapping[str, Sequence[Scalar]], current: Mapping[str, Sequence[Scalar]], *,
    threshold: float = 0.2,
) -> tuple[Finding, ...]:
    return tuple(
        Finding("distribution_drift", (row.column,),
                f"{row.method} distance {row.distance:.4g}, missingness change {row.missing_delta:.4g}")
        for row in drift(reference, current, threshold=threshold) if row.flagged
    )


@dataclass(frozen=True, slots=True)
class ScanReceipt(FrozenDTO):
    detectors: tuple[str, ...]
    input_digest: str
    protocol_rev: int
    status: VerificationStatus
    findings: tuple[Finding, ...]
    unavailable: tuple[str, ...]

    @property
    def evidence_ref(self) -> str:
        return "trust-scan:" + content_digest(self)


Detector: TypeAlias = Callable[[], tuple[Finding, ...]]


def scan_receipt(envelope: TaskEnvelope, detectors: Mapping[str, Detector]) -> ScanReceipt:
    """Run all configured checks and record exact coverage, even when input is unavailable."""
    findings, unavailable = [], []
    for name, run in sorted(detectors.items()):
        try:
            findings.extend(run())
        except (ValueError, KeyError):
            # Expected incomplete/invalid scan inputs have their own coverage state.
            unavailable.append(name)
    if findings:
        status = VerificationStatus.FAILED
    elif not detectors:
        status = VerificationStatus.NOT_RUN
    elif unavailable:
        status = VerificationStatus.ABSTAINED if len(unavailable) == len(detectors) else VerificationStatus.PARTIAL
    else:
        status = VerificationStatus.CLEAN
    return ScanReceipt(tuple(sorted(detectors)), envelope.input_digest, envelope.protocol_rev,
                       status, tuple(findings), tuple(unavailable))


class ScanBlade:
    def __init__(self, load_detectors: Callable[[TaskEnvelope], Mapping[str, Detector]]) -> None:
        self._load = load_detectors

    def run(self, envelope: TaskEnvelope) -> AcceptanceReceipt:
        result = scan_receipt(envelope, self._load(envelope))
        return AcceptanceReceipt(
            result.status == VerificationStatus.CLEAN, result.evidence_ref,
            needs_backfill=bool(result.unavailable),
            reason=result.status, payload={"scan": to_wire(result)},
        )


class ClaimVerdict(StrEnum):
    SUPPORTED = "SUPPORTED"
    CONTRADICTED = "CONTRADICTED"
    UNBOUND = "UNBOUND"


@dataclass(frozen=True, slots=True)
class MemoClaim:
    claim_id: str
    field_path: tuple[str, ...]
    expected: Scalar
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MemoEvidence(FrozenDTO):
    evidence_ref: str
    facts: JSONMap
    verified: bool
    current: bool = True


@dataclass(frozen=True, slots=True)
class VerifiedClaim(FrozenDTO):
    claim_id: str
    verdict: ClaimVerdict
    matching_refs: tuple[str, ...] = ()
    contradicting_refs: tuple[str, ...] = ()
    unavailable_refs: tuple[str, ...] = ()


def _matches(actual: object, expected: Scalar, tolerance: float) -> bool:
    if type(actual) in (float, int) and type(expected) in (float, int):
        if tolerance == 0:
            return actual == expected
        return isclose(actual, expected, abs_tol=tolerance, rel_tol=0) and isfinite(actual) and isfinite(expected)
    return type(actual) is type(expected) and actual == expected


def memo_verify(
    claims: Iterable[MemoClaim], evidence: Mapping[str, MemoEvidence], *, tolerance: float = 0.0,
) -> tuple[VerifiedClaim, ...]:
    """Check each structured claim only against current facts it explicitly cites."""
    if not isfinite(tolerance) or tolerance < 0:
        raise ValueError("Invalid numeric tolerance")
    results = []
    for claim in claims:
        matches, contradicts, unavailable = [], [], []
        for ref in sorted(set(claim.evidence_refs)):
            row = evidence.get(ref)
            if row is None or row.evidence_ref != ref or not row.verified or not row.current or not claim.field_path:
                unavailable.append(ref)
                continue
            actual: object = row.facts
            for key in claim.field_path:
                if not isinstance(actual, Mapping) or key not in actual:
                    unavailable.append(ref)
                    break
                actual = actual[key]
            else:
                (matches if _matches(actual, claim.expected, tolerance) else contradicts).append(ref)
        verdict = ClaimVerdict.CONTRADICTED if contradicts else ClaimVerdict.UNBOUND
        if matches and not contradicts and not unavailable:
            verdict = ClaimVerdict.SUPPORTED
        results.append(VerifiedClaim(claim.claim_id, verdict, tuple(matches), tuple(contradicts), tuple(unavailable)))
    return tuple(results)


class MemoVerifyBlade:
    def __init__(
        self, load: Callable[[TaskEnvelope], tuple[Iterable[MemoClaim], Mapping[str, MemoEvidence]]],
    ) -> None:
        self._load = load

    def run(self, envelope: TaskEnvelope) -> AcceptanceReceipt:
        claims, evidence = self._load(envelope)
        results = memo_verify(claims, evidence)
        accepted = bool(results) and all(row.verdict == ClaimVerdict.SUPPORTED for row in results)
        return AcceptanceReceipt(
            accepted, "memo-verification:" + content_digest((envelope, results)),
            reason="" if accepted else "Memo has claims without complete supporting evidence",
            payload={"claims": tuple(to_wire(row) for row in results), "input_digest": envelope.input_digest,
                     "protocol_rev": envelope.protocol_rev},
        )
