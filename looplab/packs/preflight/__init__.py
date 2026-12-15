"""Predictive preflight, measured checks, and experimental follow-ups."""

from __future__ import annotations

from looplab.packs.preflight.fidelity import (
    FidelityPair,
    FidelityReport,
    YardstickStatus,
    build_fidelity_pairs,
    evaluate_yardstick_fidelity,
)
from looplab.packs.preflight.surrogate import (
    NumericSurrogate,
    SurrogatePrediction,
    SurrogateSample,
)

PACK_ID = "pack:preflight"

__all__ = [
    "PACK_ID",
    "FidelityPair",
    "FidelityReport",
    "NumericSurrogate",
    "SurrogatePrediction",
    "SurrogateSample",
    "YardstickStatus",
    "build_fidelity_pairs",
    "evaluate_yardstick_fidelity",
]
