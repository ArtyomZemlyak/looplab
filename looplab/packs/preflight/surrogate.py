"""A small inverse-distance numeric surrogate with a BO-lite acquisition score."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import dist, fsum, isfinite
from operator import index
from sys import float_info

from looplab.protocol.dto import (
    Attempt,
    AttemptState,
    FrozenDTO,
    ImplementationAssessment,
    JSONMap,
    MeasurementValidity,
    ScientificAssessment,
)


@dataclass(frozen=True, slots=True)
class SurrogateSample(FrozenDTO):
    attempt: Attempt
    ruler: str
    params: JSONMap
    trust_flags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SurrogatePrediction:
    estimate: float
    nearest_distance: float
    neighbor_attempt_ids: tuple[str, ...]
    evidence_refs: tuple[str, ...]


class NumericSurrogate:
    """Fit on finite, comparable measurements and propose from explicit candidate points.

    Protected measurements are excluded unless explicitly enabled.
    """

    def __init__(
        self,
        bounds: Mapping[str, tuple[float, float]],
        *,
        ruler: str,
        endpoint: str,
        direction: str,
        neighbors: int = 5,
        warmup: int = 3,
        allow_protected: bool = False,
    ) -> None:
        try:
            neighbors, warmup = index(neighbors), index(warmup)
        except TypeError as error:
            raise ValueError("Surrogate neighbor and warmup counts must be integers") from error
        if not isinstance(allow_protected, bool):
            raise ValueError("allow_protected must be a boolean")
        if not bounds or not ruler or not endpoint or direction not in {"min", "max"} or neighbors < 1 or warmup < 1:
            raise ValueError("Invalid surrogate definition")
        for key, (low, high) in bounds.items():
            if not -float_info.max <= low < high <= float_info.max or high - low > float_info.max:
                raise ValueError(f"Surrogate bounds for {key} require a positive finite span")
        self.ruler = ruler
        self.endpoint = endpoint
        self.direction = direction
        self.neighbors = neighbors
        self.warmup = warmup
        self.allow_protected = allow_protected
        self._bounds = tuple(sorted(bounds.items()))
        self._history: tuple[tuple[tuple[float, ...], float, Attempt], ...] = ()

    def _point(self, params: JSONMap) -> tuple[float, ...] | None:
        coordinates = []
        for key, (low, high) in self._bounds:
            value = params.get(key)
            if type(value) not in {int, float} or not low <= value <= high:
                return None
            coordinates.append((value - low) / (high - low))
        return tuple(coordinates)

    def fit(self, samples: Iterable[SurrogateSample]) -> NumericSurrogate:
        observations = []
        seen = set()
        allowed = {MeasurementValidity.VALID_OBSERVED}
        if self.allow_protected is True:
            allowed.add(MeasurementValidity.VALID_PROTECTED)

        for sample in samples:
            attempt = sample.attempt
            if (
                sample.ruler != self.ruler
                or sample.trust_flags
                or attempt.state != AttemptState.SUCCEEDED
                or not attempt.evidence_refs
                or attempt.implementation_assessment != ImplementationAssessment.CLEAN
                or attempt.scientific_assessment == ScientificAssessment.RETRACTED
                or attempt.measurement_validity not in allowed
            ):
                continue
            metric = attempt.metrics.get(self.endpoint)
            point = self._point(sample.params)
            if point is None or type(metric) not in {int, float} or not -float_info.max <= metric <= float_info.max:
                continue
            if attempt.attempt_id in seen:
                raise ValueError("Duplicate surrogate attempt")
            seen.add(attempt.attempt_id)
            observations.append((point, metric, attempt))
        self._history = tuple(observations)
        return self

    def predict(self, params: JSONMap) -> SurrogatePrediction | None:
        point = self._point(params)
        history = self._history
        if point is None or len(history) < self.warmup:
            return None
        ordered = sorted(
            ((dist(point, sample_point), metric, attempt) for sample_point, metric, attempt in history),
            key=lambda row: (row[0], row[2].attempt_id),
        )
        nearest = ordered[0][0]
        if nearest == 0:
            selected = [row for row in ordered if row[0] == 0]
            weights = [1 / len(selected)] * len(selected)
        else:
            selected = ordered[:self.neighbors]
            relative = [nearest / distance for distance, _, _ in selected]
            total = fsum(relative)
            weights = [weight / total for weight in relative]
        values = [value for _, value, _ in selected]
        scale = max(map(abs, values))
        estimate = 0.0
        if scale:
            estimate = max(
                -1.0,
                min(1.0, fsum(weight * (value / scale) for weight, value in zip(weights, values, strict=True))),
            ) * scale
        return SurrogatePrediction(
            estimate,
            nearest,
            tuple(attempt.attempt_id for _, _, attempt in selected),
            tuple(sorted({ref for _, _, attempt in selected for ref in attempt.evidence_refs})),
        )

    def acquisition(self, prediction: SurrogatePrediction, *, exploration: float = 0.0) -> float:
        """Return signed expected utility with a nearest-distance exploration bonus."""
        if not 0 <= exploration <= float_info.max:
            raise ValueError("Exploration must be finite and nonnegative")
        if not (
            -float_info.max <= prediction.estimate <= float_info.max
            and 0 <= prediction.nearest_distance <= float_info.max
        ):
            raise ValueError("Prediction requires a finite estimate and a finite nonnegative distance")
        utility = prediction.estimate if self.direction == "max" else -prediction.estimate
        score = utility + exploration * prediction.nearest_distance
        if not isfinite(score):
            raise ValueError("Acquisition score must be finite")
        return score
