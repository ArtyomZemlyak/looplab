"""Predictive preflight, measured checks, and experimental follow-ups."""

from __future__ import annotations

from looplab.packs.preflight.contracts import (
    ModelParamContract,
    causal_cpu_gate,
    load_param_contract,
    matches_contract,
    open_loop_capacity_gate,
    packing_invariance,
    param_groups_digest,
    train_eval_contract_parity,
)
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
    "ModelParamContract",
    "NumericSurrogate",
    "SurrogatePrediction",
    "SurrogateSample",
    "YardstickStatus",
    "build_fidelity_pairs",
    "causal_cpu_gate",
    "evaluate_yardstick_fidelity",
    "load_param_contract",
    "matches_contract",
    "open_loop_capacity_gate",
    "packing_invariance",
    "param_groups_digest",
    "train_eval_contract_parity",
]
