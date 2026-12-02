"""Verification of operator-bound CPU validator receipts.

Re-exported from `looplab.core.admission_registry` so `core/` stays pure while
external harness callers share the exact same receipt types and helpers.
"""
from __future__ import annotations

from looplab.core.admission_registry import (
    ActivityGateReceipt,
    DataGateReceipt,
    sign_receipt,
    verify_cpu_receipt,
)

__all__ = [
    "ActivityGateReceipt",
    "DataGateReceipt",
    "sign_receipt",
    "verify_cpu_receipt",
]
