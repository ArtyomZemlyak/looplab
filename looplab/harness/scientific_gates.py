"""Verification of operator-bound CPU validator receipts."""
from __future__ import annotations

import hashlib
import hmac
import math
import re
import sys
from dataclasses import dataclass
from typing import ClassVar

from looplab.core.gate_contract import canonical_digest

_DIGEST_FIELDS = ("validator_sha256", "source_sha256", "config_sha256", "batch_sha256")


def sign_receipt(payload: dict, key: bytes) -> str:
    unsigned = {name: value for name, value in payload.items() if name != "signature"}
    return hmac.new(key, canonical_digest(unsigned).encode("ascii"), hashlib.sha256).hexdigest()


def verify_cpu_receipt(payload: dict, key: bytes) -> None:
    if (not key or not isinstance(payload, dict) or type(payload.get("version")) is not int
            or payload["version"] != 1 or payload.get("cuda_visible_devices") != ""
            or payload.get("passed") is not True):
        raise ValueError("a successful CPU receipt is required")
    signature = payload.get("signature")
    if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, sign_receipt(payload, key))):
        raise ValueError("invalid CPU receipt signature")


def _names(values) -> set[str]:
    if (not isinstance(values, list) or not values
            or any(not isinstance(value, str) or not value.strip() for value in values)
            or len(set(values)) != len(values)):
        raise ValueError("expected channels must be a non-empty list of unique names")
    return set(values)


@dataclass(frozen=True)
class DataGateReceipt:
    payload: dict
    kind: ClassVar[str] = "data"

    def verify(self, *, expected: dict, key: bytes) -> None:
        if not isinstance(expected, dict):
            raise ValueError("scientific gate bindings must be an object")
        row = self.payload
        verify_cpu_receipt(row, key)
        if row.get("kind") != self.kind:
            raise ValueError("unexpected scientific gate kind")
        fields = (*_DIGEST_FIELDS, *(("checkpoint_sha256",) if "checkpoint_sha256" in expected
                                      else ()))
        for field in fields:
            digest = expected.get(field)
            if (not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                    or row.get(field) != digest):
                raise ValueError(f"scientific gate binding mismatch for {field}")
        channels = _names(expected.get("expected_channels"))
        if _names(row.get("expected_channels")) != channels:
            raise ValueError("scientific gate channel declaration mismatch")
        if "challenge" in expected and row.get("challenge") != expected["challenge"]:
            raise ValueError("scientific gate challenge mismatch")
        negative = row.get("negative_self_tests")
        required_negative = expected.get("negative_self_tests")
        if (not isinstance(negative, dict) or not negative
                or any(not isinstance(name, str) or not name.strip() or passed is not True for name, passed in negative.items())
                or (required_negative is not None and set(negative) != _names(required_negative))):
            raise ValueError("negative self-tests must pass")
        checks = row.get("checks")
        if not isinstance(checks, list) or any(not isinstance(check, dict) for check in checks):
            raise ValueError("invalid scientific gate checks")
        if _names([check.get("channel") for check in checks]) != channels:
            raise ValueError("scientific gate checks must cover all expected channels")
        for check in checks:
            if check.get("passed") is not True:
                raise ValueError("scientific gate channel failed")
            self._verify_channel(check)

    def _verify_channel(self, check: dict) -> None:
        pass


class ActivityGateReceipt(DataGateReceipt):
    kind = "activity"

    def _verify_channel(self, check: dict) -> None:
        for field in ("gradient", "ablation_delta"):
            value = check.get(field)
            if (type(value) not in (int, float) or not value or abs(value) > sys.float_info.max
                    or not math.isfinite(value)):
                raise ValueError(f"activity channel needs finite non-zero {field}")
