"""Detect current niche collapse and propose a nonblocking research wave."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from math import fsum, isfinite, log

from looplab.protocol.dto import (
    AcceptanceMode, AcceptanceReceipt, Obligation, Study, TaskEnvelope, content_digest, to_wire,
)


@dataclass(frozen=True, slots=True)
class NicheVisit:
    experiment_id: str
    niche_ids: tuple[str, ...]
    evidence_ref: str
    delta: float | None = None
    ci95: tuple[float, float] | None = None
    comparison_scope: str | None = None
    implementation_assessment: str = "NOT_CHECKED"


@dataclass(frozen=True, slots=True)
class LockInSignal:
    diversity: float | None
    dominant_niche: str | None
    current_streak: int
    tagged: int
    samples: int
    fired: bool
    diagnosis: str = "insufficient_history"


def lock_in_signal(
    visits: Sequence[NicheVisit], *, window: int = 12, minimum_samples: int = 4,
    threshold: float = 0.45, min_tagged_fraction: float = 0.75,
) -> LockInSignal:
    """Compute normalized Shannon diversity over niche signatures in the recent window."""
    if not 2 <= minimum_samples <= window or not 0 < threshold <= 1 or not 0 < min_tagged_fraction <= 1:
        raise ValueError("Invalid lock-in controls")
    recent = visits[-window:]
    if len({visit.experiment_id for visit in recent}) != len(recent):
        raise ValueError("Lock-in visits require distinct experiments")
    niches = [set(row.niche_ids) - {""} if row.evidence_ref else set() for row in recent]
    signatures = Counter(tuple(sorted(tags)) for tags in niches if tags)
    tagged = signatures.total()
    weights: Counter[str] = Counter()
    for tags in niches:
        for tag in sorted(tags):
            weights[tag] += 1 / len(tags)
    if not weights:
        return LockInSignal(None, None, 0, tagged, len(recent), False)
    dominant = min(weights, key=lambda tag: (-weights[tag], tag))
    streak = 0
    for tags in reversed(niches):
        if dominant not in tags:
            break
        streak += 1
    diversity = None
    if tagged >= 2:
        distribution = tuple(signatures[signature] / tagged for signature in sorted(signatures))
        diversity = max(0.0, min(1.0, -fsum(p * log(p) for p in distribution) / log(tagged)))
    enough = (diversity is not None and tagged >= minimum_samples
              and tagged / len(recent) >= min_tagged_fraction)
    fired = enough and diversity < threshold
    diagnosis = "insufficient_history" if not enough else ("low_diversity" if fired else "diverse")
    if fired:
        same = [row for row in recent if row.evidence_ref and dominant in row.niche_ids]
        defects = {"DEFECTIVE_IMPL", "INERT_PATH", "LEAKAGE_DETECTED"}
        if sum(row.implementation_assessment in defects for row in same) >= 2:
            diagnosis, fired = "implementation_errors", False
        elif any(row.delta is not None or row.ci95 is not None for row in same):
            measured = [row for row in same if row.implementation_assessment not in defects]
            comparable = (len(measured) >= minimum_samples and len({row.comparison_scope for row in measured}) == 1
                          and all(row.comparison_scope and row.ci95 and len(row.ci95) == 2
                                  and all(type(x) in (float, int) and isfinite(x) for x in (*row.ci95, row.delta))
                                  and row.ci95[0] <= row.delta <= row.ci95[1] for row in measured))
            if not comparable:
                diagnosis, fired = "noisy_or_incomparable", False
            elif any(row.ci95[0] > 0 for row in measured):
                diagnosis, fired = "progress", False
            elif any(row.ci95[1] > 0 for row in measured):
                diagnosis, fired = "noisy_or_incomparable", False
            else:
                diagnosis = "plateau"
    return LockInSignal(diversity, dominant, streak, tagged, len(recent), fired, diagnosis)


def research_wave_obligation(
    study: Study, visits: Sequence[NicheVisit], *, window: int = 12, minimum_samples: int = 4,
    threshold: float = 0.45, min_tagged_fraction: float = 0.75,
) -> Obligation | None:
    signal = lock_in_signal(visits, window=window, minimum_samples=minimum_samples, threshold=threshold,
                            min_tagged_fraction=min_tagged_fraction)
    if not signal.fired:
        return None
    recent = visits[-window:]
    context = {
        "reason": "recent niche diversity fell below threshold",
        "dominant_niche": signal.dominant_niche, "diversity": signal.diversity, "threshold": threshold,
        "current_streak": signal.current_streak, "tagged": signal.tagged, "samples": signal.samples,
        "experiment_ids": tuple(visit.experiment_id for visit in recent),
        "evidence_refs": tuple(visit.evidence_ref for visit in recent if visit.evidence_ref),
    }
    digest = content_digest((study.namespace_id, study.study_id, study.protocol_rev, context, tuple(recent)))
    obligation_id = "research_wave:" + digest
    scope = content_digest((study.namespace_id, study.study_id, study.protocol_rev, signal.dominant_niche))
    return Obligation(
        obligation_id, study.namespace_id, study.study_id, "research_wave",
        TaskEnvelope(obligation_id, digest, study.protocol_rev, "looplab.research-wave/v1", context),
        acceptance=AcceptanceMode.WAVE_MANIFEST, coalesce_key="research_wave:" + scope,
    )


class LockInBlade:
    """Offer a nonblocking wave obligation to the host from its current ordered history."""

    def __init__(
        self, load: Callable[[TaskEnvelope], tuple[Study, Sequence[NicheVisit]] | None],
        *, window: int = 12, minimum_samples: int = 4, threshold: float = 0.45,
    ) -> None:
        self._load = load
        self._window = window
        self._minimum_samples = minimum_samples
        self._threshold = threshold

    def run(self, envelope: TaskEnvelope) -> AcceptanceReceipt:
        inputs = self._load(envelope)
        if inputs is None:
            return AcceptanceReceipt(False, needs_backfill=True, reason="Niche history unavailable.")
        study, visits = inputs
        if (study.namespace_id, study.study_id, study.protocol_rev) != (
            envelope.context.get("namespace_id"), envelope.context.get("study_id"), envelope.protocol_rev,
        ):
            return AcceptanceReceipt(False, needs_backfill=True, reason="Niche history belongs to a different scope.")
        obligation = research_wave_obligation(
            study, visits, window=self._window, minimum_samples=self._minimum_samples,
            threshold=self._threshold,
        )
        return AcceptanceReceipt(
            True, "lock-in-review:" + content_digest((envelope, tuple(visits[-self._window:]), obligation)),
            payload={"obligation": to_wire(obligation), "input_digest": envelope.input_digest,
                     "protocol_rev": envelope.protocol_rev},
        )
