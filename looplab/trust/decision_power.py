"""Cluster-paired decision power and equivalence in the input metric's units."""
from __future__ import annotations

import math
from statistics import NormalDist, stdev
from sys import float_info

from looplab.trust.paired import _mean, paired_mean_delta

_NORMAL = NormalDist()


def _noise(values) -> dict:
    samples = [float(value) for value in values]
    if any(not math.isfinite(value) for value in samples):
        raise ValueError("noise samples must be finite")
    return {"n": len(samples),
            "mean": _mean(samples) if samples else None,
            "sd": stdev(samples) if len(samples) > 1 else None}


def decision_power(treatment, control, clusters, *, delta: float, alpha: float = 0.05,
                   target_power: float = 0.8, aa_deltas=None, seed_deltas=None) -> dict:
    """Normal-approximation power and TOST for one paired mean contrast.

    A/A and across-seed inputs are repeated whole-contrast deltas. Their SDs
    bound the noise floor for a single future contrast. Use the larger floor
    because the samples may include the same noise sources. MDE is for a
    two-sided difference test. TOST uses a 1-2*alpha interval within ±delta.
    """
    if not math.isfinite(delta) or delta <= 0 or not 0 < alpha < 0.5 or not alpha < target_power < 1:
        raise ValueError("invalid decision margin, alpha or target power")
    stats = paired_mean_delta(treatment, control, clusters)
    aa = _noise(aa_deltas if aa_deltas is not None else ())
    seeds = _noise(seed_deltas if seed_deltas is not None else ())
    result = {"estimate": stats["estimate"], "clusters": stats["clusters"],
              "aa": aa, "seeds": seeds, "delta": delta}
    if (not math.isfinite(stats["se"]) or (aa_deltas is not None and aa["sd"] is None)
            or (seed_deltas is not None and seeds["sd"] is None)):
        return {**result, "status": "underpowered_unknown", "mde": None, "power": None,
                "equivalent": None}
    se = max(stats["se"], aa["sd"] or 0, seeds["sd"] or 0)
    if alpha / 2 < float_info.min:
        lo, hi = 35.0, 40.0
        for _ in range(48):
            midpoint = (lo + hi) / 2
            if math.erfc(midpoint / math.sqrt(2)) > alpha:
                lo = midpoint
            else:
                hi = midpoint
        z = hi
    else:
        z = -_NORMAL.inv_cdf(alpha / 2)

    def power_at(standardized):
        return 0.5 * (math.erfc((z - standardized) / math.sqrt(2))
                      + math.erfc((z + standardized) / math.sqrt(2)))

    lo, hi = 0.0, z + _NORMAL.inv_cdf(target_power)
    for _ in range(48):
        midpoint = (lo + hi) / 2
        if power_at(midpoint) < target_power:
            lo = midpoint
        else:
            hi = midpoint
    mde = hi * se
    power = power_at(delta / se) if se else 1.0
    # Carry observed A/A offset as a symmetric systematic uncertainty allowance.
    radius = -_NORMAL.inv_cdf(alpha) * se + abs(aa["mean"] or 0)
    low, high = stats["estimate"] - radius, stats["estimate"] + radius
    return {**result, "se": se, "mde": mde, "power": power,
            "status": "underpowered_unknown" if mde > delta else "assessed",
            "tost_ci": [low, high], "equivalent": -delta < low and high < delta}
