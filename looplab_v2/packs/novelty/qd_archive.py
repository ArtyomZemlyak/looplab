"""MAP-Elites archive with independent audit and certified selection."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from math import isfinite

from looplab_v2.protocol.dto import (
    Attempt, AttemptState, FrozenDTO, ImplementationAssessment, JSONMap,
    MeasurementValidity, ScientificAssessment, canonical_json,
)


@dataclass(frozen=True, slots=True)
class ArchiveEntry(FrozenDTO):
    attempt: Attempt
    ruler: str
    descriptors: JSONMap
    feasible: bool = True
    trust_flags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class NicheElite:
    niche: tuple[tuple[str, int | str], ...]
    entry: ArchiveEntry
    metric: float


@dataclass(frozen=True, slots=True)
class ArchiveViews:
    audit_view: tuple[NicheElite, ...]
    certified_breeding_pool: tuple[NicheElite, ...]
    audit_occupancy: int
    certified_occupancy: int


class DiversityArchive:
    """Build per-ruler elites on declared behavioral dimensions."""

    def __init__(
        self, *, ruler: str, endpoint: str, direction: str, resolution: float = 1.0,
        dimensions: tuple[str, ...],
    ) -> None:
        if (not ruler or not endpoint or direction not in {"min", "max"} or not isfinite(resolution)
                or resolution <= 0 or not dimensions or not all(dimensions)
                or len(set(dimensions)) != len(dimensions)):
            raise ValueError("Invalid QD archive definition")
        self.ruler = ruler
        self.endpoint = endpoint
        self.direction = direction
        self.resolution = resolution
        self.dimensions = tuple(sorted(dimensions))

    def _niche(self, descriptors: JSONMap) -> tuple[tuple[str, int | str], ...]:
        coordinates = []
        for dimension in self.dimensions:
            value = descriptors[dimension]
            if type(value) in (float, int):
                # Rational arithmetic keeps finite coordinates bucketable even when
                # dividing the corresponding floats would overflow.
                numerator, denominator = value.as_integer_ratio()
                width_numerator, width_denominator = self.resolution.as_integer_ratio()
                bucket = (numerator * width_denominator) // (denominator * width_numerator)
            else:
                bucket = canonical_json(value).decode("utf-8")
            coordinates.append((dimension, bucket))
        return tuple(coordinates)

    def _rank(self, elite: NicheElite) -> tuple[float, str]:
        utility = elite.metric if self.direction == "max" else -elite.metric
        return -utility, elite.entry.attempt.attempt_id

    def build(self, entries: Iterable[ArchiveEntry]) -> ArchiveViews:
        audit: dict[tuple, NicheElite] = {}
        certified: dict[tuple, NicheElite] = {}
        for entry in entries:
            attempt = entry.attempt
            metric = attempt.metrics.get(self.endpoint)
            if (entry.ruler != self.ruler or not entry.feasible or attempt.state != AttemptState.SUCCEEDED
                    or type(metric) not in (float, int) or not isfinite(metric)
                    or not all(dimension in entry.descriptors for dimension in self.dimensions)):
                continue
            try:
                niche = self._niche(entry.descriptors)
            except (TypeError, ValueError, OverflowError):
                # Malformed descriptors cannot define a real niche.
                continue
            elite = NicheElite(niche, entry, metric)
            if niche not in audit or self._rank(elite) < self._rank(audit[niche]):
                audit[niche] = elite
            eligible = (
                not entry.trust_flags and attempt.measurement_validity == MeasurementValidity.VALID_PROTECTED
                and attempt.implementation_assessment == ImplementationAssessment.CLEAN
                and attempt.scientific_assessment != ScientificAssessment.RETRACTED
                and bool(attempt.evidence_refs)
            )
            if eligible and (niche not in certified or self._rank(elite) < self._rank(certified[niche])):
                certified[niche] = elite
        return ArchiveViews(tuple(sorted(audit.values(), key=self._rank)),
                            tuple(sorted(certified.values(), key=self._rank)), len(audit), len(certified))
