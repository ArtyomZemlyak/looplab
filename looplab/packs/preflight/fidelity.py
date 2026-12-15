"""Measure agreement between proxy and target experiments against their own controls."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from math import sqrt
from sys import float_info
from typing import TypeGuard

from looplab.protocol.dto import (
    Attempt,
    AttemptState,
    FrozenDTO,
    ImplementationAssessment,
    MeasurementValidity,
    ScientificAssessment,
)


class YardstickStatus(StrEnum):
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    TRUSTED = "TRUSTED"
    DEGRADED = "DEGRADED"
    YARDSTICK_DRIFT = "YARDSTICK_DRIFT"


@dataclass(frozen=True, slots=True)
class FidelityPair(FrozenDTO):
    """Signed improvements for one endpoint, with optional attempt provenance."""

    endpoint: str
    proxy_delta: float
    target_delta: float
    direction: str = "max"
    proxy_attempt_id: str = ""
    target_attempt_id: str = ""
    proxy_control_id: str = ""
    target_control_id: str = ""


@dataclass(frozen=True, slots=True)
class FidelityReport(FrozenDTO):
    """Agreement statistics, with undefined rates and correlations represented by None."""

    status: YardstickStatus
    endpoint: str | None
    direction: str | None
    n_pairs: int
    spearman_rho: float | None
    sign_agreement: float | None
    sign_pairs: int
    proxy_wins: int
    false_winners: int
    false_winner_rate: float | None
    window_size: int
    window_spearman_rho: float | None
    window_drop: float | None
    proxy_noise_eps: float
    target_noise_eps: float


def _finite(value: object) -> TypeGuard[int | float]:
    return type(value) in {int, float} and -float_info.max <= value <= float_info.max


def _validate_endpoint(endpoint: str, direction: str) -> None:
    if not isinstance(endpoint, str) or not endpoint.strip() or direction not in ("min", "max"):
        raise ValueError("A nonempty endpoint and a min or max direction are required")


def _delta(
    attempt: Attempt,
    control: Attempt,
    endpoint: str,
    direction: str,
    allowed: set[MeasurementValidity],
) -> float | None:
    for item in (attempt, control):
        if (
            item.state != AttemptState.SUCCEEDED
            or item.implementation_assessment != ImplementationAssessment.CLEAN
            or item.scientific_assessment == ScientificAssessment.RETRACTED
            or item.measurement_validity not in allowed
        ):
            return None
    value = attempt.metrics.get(endpoint)
    baseline = control.metrics.get(endpoint)
    if not _finite(value) or not _finite(baseline):
        return None
    improvement = baseline - value if direction == "min" else value - baseline
    return float(improvement) if _finite(improvement) else None


def build_fidelity_pairs(
    comparisons: Iterable[tuple[Attempt, Attempt, Attempt, Attempt]],
    *,
    endpoint: str,
    direction: str = "max",
    allow_protected: bool = False,
) -> tuple[FidelityPair, ...]:
    """Build chronological pairs from explicitly matched experiments.

    Each row contains (proxy, proxy_control, target, target_control).
    The caller supplies matches in oldest-to-newest order. Invalid rows are
    excluded as a whole. Controls may be shared across different experiments.
    """
    _validate_endpoint(endpoint, direction)
    if not isinstance(allow_protected, bool):
        raise ValueError("allow_protected must be a boolean")
    allowed = {MeasurementValidity.VALID_OBSERVED}
    if allow_protected:
        allowed.add(MeasurementValidity.VALID_PROTECTED)

    pairs = []
    seen: set[str] = set()
    for proxy, proxy_control, target, target_control in comparisons:
        proxy_delta = _delta(proxy, proxy_control, endpoint, direction, allowed)
        target_delta = _delta(target, target_control, endpoint, direction, allowed)
        if proxy_delta is None or target_delta is None:
            continue
        if proxy.attempt_id == proxy_control.attempt_id or target.attempt_id == target_control.attempt_id:
            raise ValueError("An experiment cannot be its own control")
        if proxy.attempt_id == target.attempt_id or proxy.attempt_id in seen or target.attempt_id in seen:
            raise ValueError("Duplicate fidelity experiment")
        seen.update((proxy.attempt_id, target.attempt_id))
        pairs.append(
            FidelityPair(
                endpoint=endpoint,
                proxy_delta=proxy_delta,
                target_delta=target_delta,
                direction=direction,
                proxy_attempt_id=proxy.attempt_id,
                target_attempt_id=target.attempt_id,
                proxy_control_id=proxy_control.attempt_id,
                target_control_id=target_control.attempt_id,
            )
        )
    return tuple(pairs)


def _centered_ranks(values: tuple[float, ...]) -> list[int]:
    """Return doubled, centered average ranks, preserving ties exactly."""
    size = len(values)
    order = sorted(range(size), key=values.__getitem__)
    ranks = [0] * size
    start = 0
    while start < size:
        stop = start + 1
        while stop < size and values[order[stop]] == values[order[start]]:
            stop += 1
        rank = start + stop - size
        for position in range(start, stop):
            ranks[order[position]] = rank
        start = stop
    return ranks


def _spearman(pairs: tuple[FidelityPair, ...]) -> float | None:
    proxy = _centered_ranks(tuple(pair.proxy_delta for pair in pairs))
    target = _centered_ranks(tuple(pair.target_delta for pair in pairs))
    denominator = sqrt(sum(x * x for x in proxy) * sum(y * y for y in target))
    if not denominator:
        return None
    numerator = sum(x * y for x, y in zip(proxy, target, strict=True))
    return max(-1.0, min(1.0, numerator / denominator))


def evaluate_yardstick_fidelity(
    pairs: Iterable[FidelityPair],
    *,
    proxy_noise_eps: float = 0.0,
    target_noise_eps: float = 0.0,
    min_pairs: int = 6,
    window_size: int = 6,
) -> FidelityReport:
    """Evaluate one endpoint in chronological order, oldest first.

    Sign agreement requires both changes to exceed their respective noise
    bands. A proxy win is false unless the target also wins beyond its band.
    Window drop is full-history rho minus rho over the latest complete window.
    Undefined statistics cannot establish trust. Drift takes precedence.
    """
    if any(not _finite(eps) or eps < 0 for eps in (proxy_noise_eps, target_noise_eps)):
        raise ValueError("Noise thresholds must be finite and nonnegative")
    if any(type(count) is not int or count < 2 for count in (min_pairs, window_size)):
        raise ValueError("Pair and window counts must be integers of at least two")

    history = tuple(pairs)
    size = len(history)
    endpoint = history[0].endpoint if history else None
    direction = history[0].direction if history else None
    sign_pairs = agreements = proxy_wins = false_winners = 0
    seen: set[str] = set()

    for pair in history:
        _validate_endpoint(pair.endpoint, pair.direction)
        if pair.endpoint != endpoint or pair.direction != direction:
            raise ValueError("Fidelity pairs must share an endpoint and direction")
        for attempt_id in (pair.proxy_attempt_id, pair.target_attempt_id):
            if attempt_id:
                if attempt_id in seen:
                    raise ValueError("Duplicate fidelity experiment")
                seen.add(attempt_id)
        proxy, target = pair.proxy_delta, pair.target_delta
        if not _finite(proxy) or not _finite(target):
            raise ValueError("Fidelity deltas must be finite numbers")
        if abs(proxy) > proxy_noise_eps and abs(target) > target_noise_eps:
            sign_pairs += 1
            agreements += (proxy > 0) == (target > 0)
        if proxy > proxy_noise_eps:
            proxy_wins += 1
            false_winners += target <= target_noise_eps

    rho = _spearman(history)
    agreement = agreements / sign_pairs if sign_pairs else None
    false_rate = false_winners / proxy_wins if proxy_wins else None
    recent = _spearman(history[-window_size:]) if size >= window_size else None
    drop = rho - recent if rho is not None and recent is not None and size > window_size else None

    if proxy_wins >= 4 and false_rate is not None and false_rate >= 0.75:
        status = YardstickStatus.YARDSTICK_DRIFT
    elif size < min_pairs:
        status = YardstickStatus.INSUFFICIENT_DATA
    elif (
        (rho is not None and rho < 0.40)
        or (false_rate is not None and false_rate >= 0.50)
        or (drop is not None and drop >= 0.35)
    ):
        status = YardstickStatus.YARDSTICK_DRIFT
    elif (
        rho is not None and rho >= 0.70
        and (size < window_size or recent is not None)
        and agreement is not None and agreement >= 0.80
        and false_rate is not None and false_rate <= 0.20
    ):
        status = YardstickStatus.TRUSTED
    else:
        status = YardstickStatus.DEGRADED

    return FidelityReport(
        status=status,
        endpoint=endpoint,
        direction=direction,
        n_pairs=size,
        spearman_rho=rho,
        sign_agreement=agreement,
        sign_pairs=sign_pairs,
        proxy_wins=proxy_wins,
        false_winners=false_winners,
        false_winner_rate=false_rate,
        window_size=window_size,
        window_spearman_rho=recent,
        window_drop=drop,
        proxy_noise_eps=float(proxy_noise_eps),
        target_noise_eps=float(target_noise_eps),
    )
