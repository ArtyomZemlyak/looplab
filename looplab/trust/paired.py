"""Paired comparison of two models on ONE shared evaluation set, clustered by user (doc 81).

The question a campaign asks is "is model T better than model C on the same frozen test, and by how
much?". When both were scored on the SAME queries, the per-query difference removes the between-query
variance an unpaired standard error keeps (`core/fitness.py` is that unpaired scale), and when one
user contributes several queries the queries are not independent — the standard error must be taken
over USERS (clusters), not queries. This module is that arithmetic and nothing else: pure Python, no
I/O, no numpy requirement (numpy is used only, when importable, to make the optional cluster
bootstrap fast), deterministic for a given seed.

Two metric shapes, the two a recommender/retrieval campaign reports (MiniOneRec 2026-10-13/14 used
both on its shared 40k test):

* ``mean`` — a per-query value (recall@K of that query, a weighted hit share, a loss): the metric is
  the plain mean over queries, the contrast the mean of per-query differences;
* ``ratio`` — a per-query numerator and denominator (hits and targets): the metric is
  ``sum(num) / sum(den)`` (a MICRO average), the contrast a difference of two ratios, its standard
  error by the delta method (linearization), so queries with many targets weigh in proportion.

Standard errors are cluster-robust with the usual small-sample factor ``G / (G - 1)``; intervals are
normal-approximation (``z = 1.959964``) with a two-sided normal p-value. Holm's step-down adjustment
is applied over a DECLARED family only — the caller names the family; this module never decides
which contrasts were pre-registered together.
"""
from __future__ import annotations

import math
import random
from statistics import mean
from typing import Iterable, Optional, Sequence

Z95 = 1.959963984540054
METHOD_VERSION = "looplab-paired-v1"
# A bootstrap over many clusters is G draws per replicate; in pure Python (no numpy) it is bounded so
# a request can never pin a server worker for minutes. With numpy the bound is far higher.
PURE_BOOTSTRAP_MAX_DRAWS = 4_000_000
NUMPY_BOOTSTRAP_MAX_DRAWS = 400_000_000


class PairedInputError(ValueError):
    """The vectors cannot be compared (lengths differ, no cluster, a zero denominator total, …)."""


def _cluster_index(clusters: Sequence) -> tuple[list[int], int]:
    """Map each query's cluster label to a dense index; returns (index per query, cluster count)."""
    seen: dict = {}
    index = []
    for label in clusters:
        index.append(seen.setdefault(label, len(seen)))
    return index, len(seen)


def _finite(values: Iterable[float], what: str) -> list[float]:
    out = []
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise PairedInputError(f"{what} holds an invalid numeric value") from exc
        if not math.isfinite(number):
            raise PairedInputError(f"{what} holds a non-finite value")
        out.append(number)
    return out


def _mean(values: Sequence[float]) -> float:
    first = values[0]
    if all(value == first for value in values):
        return first
    try:
        return math.fsum(values) / len(values)
    except OverflowError:
        # A finite mean may exist even when the intermediate unscaled sum cannot fit.
        return mean(values)


def _sum(values: Sequence[float]) -> float:
    try:
        return math.fsum(values)
    except (OverflowError, ValueError) as exc:
        raise PairedInputError("metric total is not representable") from exc


def _cluster_se(influence: Sequence[float], index: Sequence[int], groups: int, scale: float) -> float:
    """Cluster-robust SE of a linear statistic: sqrt(G/(G-1) * sum_g (sum_{i in g} z_i)^2) / scale."""
    if groups < 2:
        return float("nan")
    sums = [0.0] * groups
    for z, g in zip(influence, index):
        sums[g] += z / scale
    if any(not math.isfinite(total) for total in sums):
        raise PairedInputError("cluster influence is not representable")
    return math.hypot(*sums) * math.sqrt(groups / (groups - 1))


def normal_p_two_sided(estimate: float, se: float) -> float:
    if not math.isfinite(estimate) or not math.isfinite(se) or se < 0:
        return float("nan")
    if se == 0:
        return 1.0 if estimate == 0 else 0.0
    return math.erfc(abs(estimate / se) / math.sqrt(2.0))


def _interval(estimate: float, se: float) -> dict:
    if not math.isfinite(estimate) or math.isinf(se):
        raise PairedInputError("estimate or standard error is not representable")
    p = normal_p_two_sided(estimate, se)
    if math.isfinite(se):
        low, high = estimate - Z95 * se, estimate + Z95 * se
    else:
        low = high = float("nan")
    return {"estimate": estimate, "se": se, "ci95_low": low, "ci95_high": high, "p_two_sided": p}


def mean_with_ci(values: Sequence[float], clusters: Sequence) -> dict:
    """One model's mean metric with a user-clustered normal CI (the leaderboard cell)."""
    x = _finite(values, "values")
    if len(x) != len(clusters) or not x:
        raise PairedInputError("values and clusters must be non-empty and the same length")
    index, groups = _cluster_index(clusters)
    m = _mean(x)
    se = _cluster_se([v - m for v in x], index, groups, len(x))
    out = _interval(m, se)
    out.update({"n": len(x), "clusters": groups})
    return out


def ratio_with_ci(num: Sequence[float], den: Sequence[float], clusters: Sequence) -> dict:
    """One model's micro ratio sum(num)/sum(den) with a user-clustered delta-method CI."""
    a, d = _finite(num, "numerator"), _finite(den, "denominator")
    if not (len(a) == len(d) == len(clusters)) or not a:
        raise PairedInputError("numerator, denominator and clusters must be the same length")
    total = _sum(d)
    if total <= 0:
        raise PairedInputError("denominator total must be positive")
    index, groups = _cluster_index(clusters)
    r = _sum(a) / total
    se = _cluster_se([ai - r * di for ai, di in zip(a, d)], index, groups, total)
    out = _interval(r, se)
    out.update({"n": len(a), "clusters": groups, "denominator_total": total})
    return out


def paired_mean_delta(treatment: Sequence[float], control: Sequence[float],
                      clusters: Sequence, *, relative: bool = False) -> dict:
    """mean(treatment - control) over aligned queries, SE clustered by `clusters`."""
    t, c = _finite(treatment, "treatment"), _finite(control, "control")
    if not (len(t) == len(c) == len(clusters)) or not t:
        raise PairedInputError("treatment, control and clusters must be non-empty and aligned")
    index, groups = _cluster_index(clusters)
    diff = _finite((a - b for a, b in zip(t, c)), "paired difference")
    delta = _mean(diff)
    rt, rc = _mean(t), _mean(c)
    if relative:
        if rc <= 0:
            raise PairedInputError("relative contrast requires a positive control")
        delta /= rc
        influence = [(v - delta * baseline) / rc for v, baseline in zip(diff, c)]
    else:
        influence = [v - delta for v in diff]
    se = _cluster_se(influence, index, groups, len(diff))
    out = _interval(delta, se)
    out.update({"n": len(t), "clusters": groups, "treatment_value": rt, "control_value": rc})
    return out


def paired_ratio_delta(num_t: Sequence[float], den_t: Sequence[float],
                       num_c: Sequence[float], den_c: Sequence[float],
                       clusters: Sequence, *, relative: bool = False) -> dict:
    """sum(num_t)/sum(den_t) - sum(num_c)/sum(den_c), delta-method SE clustered by `clusters`.

    With a shared denominator (the usual case: the same targets per query) this reduces exactly to
    the per-query hit difference over the shared target total."""
    nt, dt = _finite(num_t, "treatment numerator"), _finite(den_t, "treatment denominator")
    nc, dc = _finite(num_c, "control numerator"), _finite(den_c, "control denominator")
    n = len(nt)
    if not (n and len(dt) == len(nc) == len(dc) == len(clusters) == n):
        raise PairedInputError("numerators, denominators and clusters must be non-empty and aligned")
    total_t, total_c = _sum(dt), _sum(dc)
    if total_t <= 0 or total_c <= 0:
        raise PairedInputError("denominator totals must be positive")
    rt, rc = _sum(nt) / total_t, _sum(nc) / total_c
    index, groups = _cluster_index(clusters)
    if relative and rc <= 0:
        raise PairedInputError("relative contrast requires a positive control")
    scale = rc if relative else 1.0
    control_factor = rt / rc if relative else 1.0
    influence = [((a - rt * b) / total_t - control_factor * (x - rc * y) / total_c) / scale
                 for a, b, x, y in zip(nt, dt, nc, dc)]
    se = _cluster_se(influence, index, groups, 1.0)
    out = _interval((rt - rc) / scale, se)
    out.update({"n": n, "clusters": groups, "treatment_value": rt, "control_value": rc,
                "denominator_total": total_t if total_t == total_c else None})
    return out


def holm(pvalues: Sequence[Optional[float]]) -> list[Optional[float]]:
    """Holm step-down adjusted p-values, in the input order; a None/NaN entry stays None and is
    not counted in the family size."""
    ranked = sorted(((p, i) for i, p in enumerate(pvalues)
                     if p is not None and math.isfinite(p)), key=lambda pair: pair[0])
    m = len(ranked)
    out: list[Optional[float]] = [None] * len(pvalues)
    running = 0.0
    for rank, (p, i) in enumerate(ranked):
        running = max(running, min(1.0, (m - rank) * p))
        out[i] = running
    return out


def _cluster_sums(columns: Sequence[Sequence[float]], index: Sequence[int], groups: int):
    sums = [[0.0] * groups for _ in columns]
    for col, acc in zip(columns, sums):
        for value, g in zip(col, index):
            acc[g] += value
    return sums


def cluster_bootstrap(kind: str, vectors: dict, clusters: Sequence, *, replicates: int = 2000,
                      seed: int = 0, relative: bool = False) -> dict:
    """Percentile 95% interval of the paired contrast by resampling CLUSTERS with replacement.

    `vectors` is ``{"t": [...], "c": [...]}`` for ``kind="mean"`` and ``{"nt", "dt", "nc", "dc"}``
    for ``kind="ratio"``. Returns ``{"ci95_low", "ci95_high", "replicates", "seed", "engine"}`` or
    ``{"unavailable": reason}`` when the request exceeds the draw bound for the available engine."""
    if type(replicates) is not int or not 100 <= replicates <= 100_000:
        raise PairedInputError("replicates must be between 100 and 100000")
    if type(seed) is not int or seed < 0:
        raise PairedInputError("seed must be a nonnegative integer")
    if kind == "mean":
        cols = [vectors["t"], vectors["c"], [1.0] * len(clusters)]
    elif kind == "ratio":
        cols = [vectors["nt"], vectors["dt"], vectors["nc"], vectors["dc"]]
    else:
        raise PairedInputError(f"unknown metric kind {kind!r}")
    if any(len(col) != len(clusters) for col in cols):
        raise PairedInputError("bootstrap vectors must match cluster labels")
    columns = [_finite(col, "bootstrap vector") for col in cols]
    index, groups = _cluster_index(clusters)
    if groups < 2:
        return {"unavailable": "fewer than two clusters"}
    sums = _cluster_sums(columns, index, groups)
    draws = replicates * groups
    try:
        import numpy as np  # optional: only the speed of this one instrument depends on it
    except ImportError:
        np = None
    if np is not None and draws <= NUMPY_BOOTSTRAP_MAX_DRAWS:
        rng = np.random.default_rng(seed)
        arr = np.asarray(sums, dtype=float)
        stats = np.empty(replicates)
        chunk = max(1, min(replicates, 20_000_000 // groups))
        for start in range(0, replicates, chunk):
            stop = min(replicates, start + chunk)
            pick = rng.integers(0, groups, size=(stop - start, groups))
            # A replicate's total is the sum of its drawn clusters' sums: count each cluster's draws.
            counts = np.zeros((stop - start, groups))
            rows = np.repeat(np.arange(stop - start), groups)
            np.add.at(counts, (rows, pick.ravel()), 1.0)
            totals = counts @ arr.T
            with np.errstate(divide="ignore", invalid="ignore"):
                treatment = totals[:, 0] / (totals[:, 2] if kind == "mean" else totals[:, 1])
                control = totals[:, 1 if kind == "mean" else 2] / totals[:, -1]
                delta = ((totals[:, 0] - totals[:, 1]) / totals[:, 2]
                         if kind == "mean" else treatment - control)
                if kind == "ratio":
                    delta = np.where((totals[:, 1] > 0) & (totals[:, 3] > 0), delta, np.nan)
                stats[start:stop] = np.where(control > 0, delta / control, np.nan) if relative else delta
        stats = stats[np.isfinite(stats)]
        if not stats.size or (relative and stats.size != replicates):
            return {"unavailable": "bootstrap control or denominator is undefined"}
        low, high = (float(v) for v in np.quantile(stats, [0.025, 0.975]))
        return {"ci95_low": low, "ci95_high": high, "replicates": int(stats.size), "seed": seed,
                "engine": "numpy"}
    if draws > PURE_BOOTSTRAP_MAX_DRAWS:
        return {"unavailable": (f"{replicates} replicates x {groups} clusters exceeds the "
                                f"pure-Python bound ({PURE_BOOTSTRAP_MAX_DRAWS} draws); install "
                                "numpy on the server or ask for fewer replicates")}
    rng = random.Random(seed)
    values = []
    width = len(sums)
    for _ in range(replicates):
        totals = [0.0] * width
        for _ in range(groups):
            g = rng.randrange(groups)
            for k in range(width):
                totals[k] += sums[k][g]
        if kind == "mean":
            stat = (totals[0] - totals[1]) / totals[2]
            control = totals[1] / totals[2]
        else:
            if totals[1] <= 0 or totals[3] <= 0:
                if relative:
                    return {"unavailable": "bootstrap control or denominator is undefined"}
                continue
            control = totals[2] / totals[3]
            stat = totals[0] / totals[1] - control
        if relative and control <= 0:
            return {"unavailable": "bootstrap control is zero"}
        value = stat / control if relative else stat
        if math.isfinite(value):
            values.append(value)
    values.sort()
    if not values or (relative and len(values) != replicates):
        return {"unavailable": "no finite bootstrap replicate"}

    def q(p):
        pos = p * (len(values) - 1)
        lo = math.floor(pos)
        hi = min(lo + 1, len(values) - 1)
        return values[lo] + (values[hi] - values[lo]) * (pos - lo)
    return {"ci95_low": q(0.025), "ci95_high": q(0.975), "replicates": len(values), "seed": seed,
            "engine": "python"}


__all__ = ["METHOD_VERSION", "PairedInputError", "Z95", "cluster_bootstrap", "holm",
           "mean_with_ci", "normal_p_two_sided", "paired_mean_delta", "paired_ratio_delta",
           "ratio_with_ci"]
