"""Observational summaries for authorized, explicitly matched global Concept contrasts."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from math import isfinite
from statistics import median


@dataclass(frozen=True, order=True, slots=True)
class ConceptContext:
    domain_id: str
    task_family: str
    data_regime: str
    implementation: str
    fidelity: str
    endpoint: str
    ruler: str
    control: str
    inferential_tier: str
    evidence_validity: str
    direction: str


@dataclass(frozen=True, slots=True)
class ConceptObservation:
    observation_id: str
    context: ConceptContext
    concept_ids: tuple[str, ...] | None
    value: float
    evidence_ref: str
    matched_control_id: str | None = None
    trust_flags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ConceptEffect:
    concept_id: str
    context: ConceptContext
    median_delta: float
    positive: int
    negative: int
    ties: int
    pairs: tuple[tuple[str, str], ...]
    evidence_refs: tuple[str, ...]
    interpretation: str = "observational"


def concept_effects(concept_id: str, observations: Iterable[ConceptObservation]) -> tuple[ConceptEffect, ...]:
    """Compare focal presence to explicit controls with matching contexts and other tags."""
    if not concept_id:
        raise ValueError("A global Concept identity is required")
    rows = {}
    seen = set()
    for row in observations:
        if row.observation_id in seen:
            raise ValueError("Duplicate observation")
        seen.add(row.observation_id)
        if (row.observation_id and row.evidence_ref and row.concept_ids is not None
                and row.context.direction in {"min", "max"} and row.context.ruler and not row.trust_flags
                and row.context.evidence_validity in {"VALID_OBSERVED", "VALID_PROTECTED"}
                and isfinite(row.value)):
            rows[row.observation_id] = row

    pairs: dict[ConceptContext, list[tuple[ConceptObservation, ConceptObservation, float]]] = defaultdict(list)
    used_controls = set()
    for row in sorted(rows.values(), key=lambda item: item.observation_id):
        tags = set(row.concept_ids or ())
        if concept_id not in tags or row.matched_control_id in used_controls:
            continue
        control = rows.get(row.matched_control_id or "")
        if control is None or control.context != row.context:
            continue
        if tags - {concept_id} != set(control.concept_ids or ()):
            continue
        delta = row.value - control.value if row.context.direction == "max" else control.value - row.value
        if isfinite(delta):
            pairs[row.context].append((row, control, delta))
            used_controls.add(control.observation_id)

    results = []
    for context, matches in sorted(pairs.items()):
        deltas = [delta for _, _, delta in matches]
        # Scaling the middle two avoids overflow for large, finite values.
        ordered = sorted(deltas)
        middle = len(ordered) // 2
        center = median(ordered) if len(ordered) % 2 else ordered[middle - 1] / 2 + ordered[middle] / 2
        results.append(ConceptEffect(
            concept_id, context, center, sum(delta > 0 for delta in deltas),
            sum(delta < 0 for delta in deltas), sum(delta == 0 for delta in deltas),
            tuple((row.observation_id, control.observation_id) for row, control, _ in matches),
            tuple(sorted({item.evidence_ref for row, control, _ in matches for item in (row, control)})),
        ))
    return tuple(results)
