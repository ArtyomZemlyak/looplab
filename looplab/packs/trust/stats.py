"""Open-validation statistical diagnostics with deterministic paired resampling."""

from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass
from math import isfinite, sqrt
from operator import index
from statistics import NormalDist, mean, stdev

import numpy as np
from numpy.typing import NDArray

from looplab.protocol.dto import JSONMap, ScientificAssessment, to_wire
from looplab.packs.trust.alpha_spending import holm_bonferroni as holm_bonferroni

EXPLORATORY_ONLY = ScientificAssessment.EXPLORATORY_ONLY
_NORMAL = NormalDist()


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    delta: float
    lower: float
    upper: float
    confidence: float
    rows: int
    clusters: int
    assessment: ScientificAssessment = EXPLORATORY_ONLY


@dataclass(frozen=True, slots=True)
class CVStability:
    average: float
    standard_deviation: float
    worst: float
    best: float
    folds: int
    assessment: ScientificAssessment = EXPLORATORY_ONLY


@dataclass(frozen=True, slots=True)
class PowerResult:
    delta: float
    standard_error: float
    power: float
    mde: float
    clusters: int
    assessment: ScientificAssessment = EXPLORATORY_ONLY


@dataclass(frozen=True, slots=True)
class EquivalenceResult:
    delta: float
    lower: float
    upper: float
    p_value: float
    equivalent: bool
    margin: float
    assessment: ScientificAssessment = EXPLORATORY_ONLY


def _vector(values: Sequence[float]) -> NDArray[np.float64]:
    """Convert observations to a finite vector with enough rows for variance."""
    try:
        vector = np.asarray(values, dtype=np.float64)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("Expected at least two finite observations") from error
    if vector.ndim != 1 or len(vector) < 2 or not np.isfinite(vector).all():
        raise ValueError("Expected at least two finite observations")
    return vector


def _paired(
    treatment: Sequence[float], control: Sequence[float], clusters: Sequence[Hashable] | None,
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.intp]]:
    """Align paired rows and aggregate differences without breaking cluster membership."""
    treated, baseline = _vector(treatment), _vector(control)
    if len(treated) != len(baseline) or (clusters is not None and len(clusters) != len(treated)):
        raise ValueError("Treatment, control, and cluster rows must align")
    with np.errstate(over="ignore", invalid="ignore"):
        delta = treated - baseline
    if not np.isfinite(delta).all():
        raise ValueError("Paired differences must be finite")
    if clusters is None:
        return delta, delta, np.ones(len(delta), dtype=np.intp)
    groups: dict[Hashable, int] = {}
    indices = [groups.setdefault(key, len(groups)) for key in clusters]
    if len(groups) < 2:
        raise ValueError("At least two independent clusters are required")
    sums = np.bincount(indices, weights=delta)
    if not np.isfinite(sums).all():
        raise ValueError("Cluster sums must be finite")
    return delta, sums, np.bincount(indices)


def paired_bootstrap(
    treatment: Sequence[float], control: Sequence[float], *,
    clusters: Sequence[Hashable] | None = None, replicates: int = 2000, confidence: float = 0.95,
    seed: int = 0,
) -> BootstrapResult:
    """Resample whole paired clusters and estimate the row-weighted mean difference."""
    try:
        replicates = index(replicates)
    except TypeError as error:
        raise ValueError("Bootstrap replicates must be an integer") from error
    if replicates < 2 or not 0 < confidence < 1:
        raise ValueError("Invalid bootstrap parameters")
    delta, sums, counts = _paired(treatment, control, clusters)
    rng = np.random.default_rng(seed)
    if np.all(delta == delta[0]):
        value = float(delta[0])
        return BootstrapResult(value, value, value, confidence, len(delta), len(sums))
    estimates = np.empty(replicates)
    # Bound temporary draw-matrix memory independently of the replicate count.
    batch_size = max(1, min(256, 1_000_000 // len(sums)))
    with np.errstate(over="ignore", invalid="ignore"):
        for start in range(0, replicates, batch_size):
            batch = min(batch_size, replicates - start)
            draw = rng.integers(len(sums), size=(batch, len(sums)))
            estimates[start:start + batch] = sums[draw].sum(axis=1) / counts[draw].sum(axis=1)
        if not np.isfinite(estimates).all():
            raise ValueError("Bootstrap resample means must be finite")
        tail = (1 - confidence) / 2
        lower, upper = np.quantile(estimates, [tail, 1 - tail])
        estimate = float(delta.mean())
    if not all(map(isfinite, (estimate, lower, upper))):
        raise ValueError("Bootstrap estimate and interval must be finite")
    return BootstrapResult(estimate, float(lower), float(upper), confidence, len(delta), len(sums))


def cv_stability(scores: Sequence[float], *, direction: str = "max") -> CVStability:
    values = _vector(scores).tolist()
    if direction not in {"max", "min"}:
        raise ValueError("Direction must be max or min")
    ordered = sorted(values, reverse=direction == "min")
    try:
        deviation = stdev(values)
    except OverflowError as error:
        raise ValueError("Fold standard deviation must be finite") from error
    return CVStability(mean(values), deviation, ordered[0], ordered[-1], len(values))


def _paired_error(
    treatment: Sequence[float], control: Sequence[float], clusters: Sequence[Hashable] | None,
) -> tuple[float, float, int]:
    """Compute a paired estimate and its cluster-robust standard error."""
    delta, sums, counts = _paired(treatment, control, clusters)
    groups = len(sums)
    if np.all(delta == delta[0]):
        return float(delta[0]), 0.0, groups
    with np.errstate(over="ignore", invalid="ignore"):
        estimate = float(delta.mean())
        influence = sums - counts * estimate
    if not isfinite(estimate) or not np.isfinite(influence).all():
        raise ValueError("Paired estimate and cluster residuals must be finite")
    scale = float(np.abs(influence).max())
    if scale == 0:
        return estimate, 0.0, groups
    # Normalize before squaring so very small residuals retain their variance.
    scaled = influence / scale
    error = sqrt(float(scaled @ scaled) * groups / (groups - 1)) / len(delta)
    return estimate, error * scale, groups


def decision_power(
    treatment: Sequence[float], control: Sequence[float], *,
    delta: float, clusters: Sequence[Hashable] | None = None, alpha: float = 0.05, target: float = 0.8,
) -> PowerResult:
    """Plug-in normal-approximation power and minimum detectable effect."""
    if not isfinite(delta) or delta < 0 or not 0 < alpha < target < 1:
        raise ValueError("Invalid effect, alpha or target power")
    if alpha / 2 == 0:
        raise ValueError("Alpha is too small for a two-sided critical value")
    _, se, groups = _paired_error(treatment, control, clusters)
    critical = -_NORMAL.inv_cdf(alpha / 2)

    def power(standardized: float) -> float:
        return _NORMAL.cdf(standardized - critical) + _NORMAL.cdf(-standardized - critical)

    low, high = 0.0, critical + max(1.0, _NORMAL.inv_cdf(target))
    for _ in range(60):
        middle = (low + high) / 2
        if power(middle) < target:
            low = middle
        else:
            high = middle
    achieved = power(delta / se) if se else (1.0 if delta else alpha)
    mde = high * se
    if not isfinite(mde):
        raise ValueError("Minimum detectable effect must be finite")
    return PowerResult(delta, se, achieved, mde, groups)


def tost_equivalence(
    treatment: Sequence[float], control: Sequence[float], *,
    margin: float, clusters: Sequence[Hashable] | None = None, alpha: float = 0.05,
) -> EquivalenceResult:
    """Two one-sided normal tests with symmetric, predeclared equivalence bounds."""
    if not isfinite(margin) or margin <= 0 or not 0 < alpha < 0.5:
        raise ValueError("Invalid equivalence margin or alpha")
    delta, se, _ = _paired_error(treatment, control, clusters)
    half_width = -_NORMAL.inv_cdf(alpha) * se
    lower, upper = delta - half_width, delta + half_width
    if not isfinite(lower) or not isfinite(upper):
        raise ValueError("Equivalence interval must be finite")
    if se:
        p = max(_NORMAL.cdf(-(delta + margin) / se), _NORMAL.cdf((delta - margin) / se))
    else:
        p = 0.0 if abs(delta) < margin else 0.5 if abs(delta) == margin else 1.0
    return EquivalenceResult(delta, lower, upper, p, p < alpha, margin)


def p_value(delta: float, standard_error: float = 1.0) -> float:
    """Two-sided normal-test probability for an estimate and its standard error."""
    from math import erfc

    if (isinstance(delta, bool) or isinstance(standard_error, bool)
        or not isfinite(delta) or not isfinite(standard_error) or standard_error < 0):
        raise ValueError("Expected a finite estimate and nonnegative standard error")
    if standard_error == 0:
        return 1.0 if delta == 0 else 0.0
    return erfc(abs(delta / standard_error) / sqrt(2.0))


def paired_p_value(
    treatment: Sequence[float], control: Sequence[float], *,
    clusters: Sequence[Hashable] | None = None,
) -> float:
    """Two-sided probability using the same paired variance estimator as power."""
    estimate, error, _ = _paired_error(treatment, control, clusters)
    return p_value(estimate, error)


def paired_scoring(
    control: Sequence[Mapping[str, object]], treatment: Sequence[Mapping[str, object]], *,
    seed: int = 0, replicates: int = 2000, confidence: float = 0.95,
    identity_keys: Sequence[str] = ("release", "mode", "cohort", "endpoint", "row_key"),
    comparable_keys: Sequence[str] = ("gt", "eligible", "mask", "support", "normalization"),
    cluster_key: str = "cluster",
    value_key: str = "value",
    eligible_key: str = "eligible",
) -> dict[tuple[str, ...], JSONMap]:
    """Align paired populations by row key and compute cluster-resampled bootstrap CIs per metric slice."""
    if len(identity_keys) < 2:
        raise ValueError("identity_keys must contain at least one slice key and a final row_key")

    def index_rows(rows: Sequence[Mapping[str, object]]) -> dict[tuple[str, ...], Mapping[str, object]]:
        keyed: dict[tuple[str, ...], Mapping[str, object]] = {}
        for row in rows:
            key = tuple(str(row[name]) for name in identity_keys if name in row)
            if len(key) != len(identity_keys) or key in keyed or not all(item.strip() for item in key):
                raise ValueError("Scored rows contain incomplete or duplicate keys")
            keyed[key] = row
        return keyed

    left, right = index_rows(control), index_rows(treatment)
    if not left or left.keys() != right.keys():
        raise ValueError("Paired scoring requires equal row-key populations")
    groups: dict[tuple[str, ...], list[tuple[float, float, Hashable]]] = {}
    for key in sorted(left):
        before, after = left[key], right[key]
        for name in comparable_keys:
            if (name in before or name in after) and before.get(name) != after.get(name):
                raise ValueError(f"Paired rows differ on invariant field {name!r}")
        c_before = before.get(cluster_key, before.get("user"))
        c_after = after.get(cluster_key, after.get("user"))
        if c_before != c_after or c_before is None:
            raise ValueError("Paired rows have missing or mismatched cluster identity")
        if before.get(eligible_key, True):
            groups.setdefault(key[:-1], []).append((float(before[value_key]), float(after[value_key]), c_before))
    result: dict[tuple[str, ...], JSONMap] = {}
    for slice_key, rows in groups.items():
        before_vals, after_vals, cluster_ids = zip(*rows, strict=True)
        ci = paired_bootstrap(
            after_vals, before_vals, clusters=cluster_ids, seed=seed, replicates=replicates, confidence=confidence,
        )
        result[slice_key] = {**to_wire(ci), "n_train_runs": 1, "between_run_variance_known": False}
    return result
