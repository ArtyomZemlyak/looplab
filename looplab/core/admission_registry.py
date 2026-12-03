"""Structured Bug Registry and Kill-List pre-lease admission guards.

Domain-neutral governance before any physical accelerator lease is acquired:
1. Open critical bugs lock their affected stage(s) until a verified fix commit and test are bound,
   while unrelated CPU/preparation stages remain runnable.
2. Killed hypotheses are keyed on canonical scientific factor fingerprints rather than mutable
   prose titles; repeating a killed factor fingerprint requires either an explicit differentiating
   factor that changes the fingerprint or an audited operator override. Technical infrastructure
   retries bypass hypothesis novelty checks while still respecting open critical stage bugs.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import math
import os
from dataclasses import asdict, dataclass
import json
import re
import sys
import time
from pathlib import Path
from typing import ClassVar

from looplab.core.atomicio import append_jsonl_bytes_locked
from looplab.core.errors import ConfigRefusal
from looplab.core.gate_contract import canonical_digest
from looplab.core.redact import redact_persisted_text

BUG_SEVERITIES = ("critical", "high", "medium", "low")
BUG_STATUSES = ("open", "fixed")
_COSMETIC_FACTOR_KEYS = frozenset({
    "title", "name", "label", "summary", "description", "notes", "comment", "slug", "author",
})
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class AdmissionRefusal(ConfigRefusal):
    """Deliberate pre-lease refusal raised when a stage bug or Kill-List entry blocks execution."""

    def __init__(self, code: str, message: str, *, details: dict | None = None):
        self.code = code
        self.details = dict(details or {})
        super().__init__(message)


def _canonicalize_factor_value(value):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return float(value) if -(1 << 53) <= value <= (1 << 53) else value
    if isinstance(value, float):
        return round(value, 12)
    if isinstance(value, str):
        return " ".join(value.strip().split())
    if isinstance(value, dict):
        out = {}
        for k, v in sorted(value.items(), key=lambda item: str(item[0]).strip().lower()):
            key = str(k).strip().lower()
            if key in _COSMETIC_FACTOR_KEYS:
                continue
            if key in out:
                raise ValueError(f"duplicate normalized hypothesis factor {key!r}")
            out[key] = _canonicalize_factor_value(v)
        return out
    if isinstance(value, (list, tuple)):
        items = [_canonicalize_factor_value(item) for item in value]
        if all(isinstance(item, str) for item in items):
            return sorted(items)
        return items
    if isinstance(value, (set, frozenset)):
        items = [_canonicalize_factor_value(item) for item in value]
        return sorted(items, key=canonical_digest)
    return str(value)


def hypothesis_factor_fingerprint(factors: dict, *, factor_schema_version: int = 1) -> str:
    """Compute a title-invariant SHA256 over normalized scientific factors."""
    if type(factor_schema_version) is not int or factor_schema_version != 1:
        raise AdmissionRefusal("factor_schema_unsupported", "unsupported factor schema")
    if not isinstance(factors, dict):
        raise AdmissionRefusal("invalid_hypothesis_factors", "hypothesis factors must be an object")
    try:
        cleaned = _canonicalize_factor_value(factors)
        digest = canonical_digest(cleaned)
    except (ValueError, TypeError, RecursionError) as exc:
        raise AdmissionRefusal("invalid_hypothesis_factors", str(exc)) from exc
    if not cleaned:
        raise AdmissionRefusal(
            "invalid_hypothesis_factors",
            "hypothesis factors must contain at least one non-cosmetic coordinate",
        )
    return digest


def _validate_bug(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise AdmissionRefusal("registry_invalid", "bug entry must be an object")
    bug_id = raw.get("bug_id")
    severity = raw.get("severity", "critical")
    status = raw.get("status", "open")
    stages = raw.get("affected_stages")
    summary = raw.get("summary", "")
    if (not isinstance(bug_id, str) or not _ID_RE.fullmatch(bug_id)
            or severity not in BUG_SEVERITIES
            or status not in BUG_STATUSES
            or not isinstance(stages, list) or not stages
            or any(not isinstance(st, str) or not st.strip() for st in stages)
            or not isinstance(summary, str)):
        raise AdmissionRefusal("registry_invalid", f"invalid bug record {bug_id!r}")
    fix_commit = raw.get("fix_commit")
    verification_test = raw.get("verification_test")
    if status == "fixed":
        if (not isinstance(fix_commit, str) or not fix_commit.strip()
                or not isinstance(verification_test, str) or not verification_test.strip()):
            raise AdmissionRefusal(
                "bug_fix_unverified",
                f"bug {bug_id!r} cannot be marked fixed without fix_commit and verification_test",
            )
    history = raw.get("history")
    if history is not None and (not isinstance(history, list)
                                or any(not isinstance(item, dict) for item in history)):
        raise AdmissionRefusal("registry_invalid", f"bug {bug_id!r} history must be a list of objects")
    return {
        "bug_id": bug_id,
        "severity": severity,
        "status": status,
        "affected_stages": [st.strip() for st in stages],
        "summary": summary.strip(),
        "fix_commit": fix_commit.strip() if isinstance(fix_commit, str) and fix_commit.strip() else None,
        "verification_test": (verification_test.strip()
                              if isinstance(verification_test, str) and verification_test.strip()
                              else None),
        "history": copy.deepcopy(history) if history is not None else [
            {"event": status, "bug_id": bug_id}
        ],
    }


def _validate_kill_entry(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise AdmissionRefusal("registry_invalid", "kill-list entry must be an object")
    kill_id = raw.get("kill_id")
    title = raw.get("title", "")
    reason = raw.get("reason", "")
    factors = raw.get("factors")
    declared_fp = raw.get("factor_fingerprint")
    if (not isinstance(kill_id, str) or not _ID_RE.fullmatch(kill_id)
            or not isinstance(title, str) or not isinstance(reason, str) or not reason.strip()):
        raise AdmissionRefusal("registry_invalid", f"invalid kill-list entry {kill_id!r}")
    schema_version = raw.get("factor_schema_version", 1)
    if type(schema_version) is not int or schema_version != 1:
        raise AdmissionRefusal("factor_schema_unsupported", "unsupported factor schema")
    computed_fp = (hypothesis_factor_fingerprint(factors, factor_schema_version=schema_version)
                   if factors is not None else None)
    if declared_fp is not None:
        if not isinstance(declared_fp, str) or not re.fullmatch(r"[0-9a-f]{64}", declared_fp):
            raise AdmissionRefusal("registry_invalid", f"invalid factor_fingerprint on {kill_id!r}")
        if computed_fp is not None and computed_fp != declared_fp:
            raise AdmissionRefusal(
                "registry_invalid",
                f"kill-list entry {kill_id!r} factor_fingerprint disagrees with its factors",
            )
    fp = computed_fp or declared_fp
    if fp is None:
        raise AdmissionRefusal("registry_invalid",
                               f"kill-list entry {kill_id!r} requires factors or factor_fingerprint")
    refs = raw.get("evidence_refs", [])
    if not isinstance(refs, list) or any(not isinstance(r, str) for r in refs):
        raise AdmissionRefusal("registry_invalid", f"invalid evidence_refs on {kill_id!r}")
    return {
        "kill_id": kill_id,
        "title": title.strip(),
        "reason": reason.strip(),
        "factors": copy.deepcopy(factors) if isinstance(factors, dict) else None,
        "factor_fingerprint": fp,
        "factor_schema_version": schema_version,
        "evidence_refs": list(refs),
    }


@dataclass(frozen=True)
class ProvenProblem:
    problem_id: str
    measured_defect: str
    evidence_refs: list[str]
    loss_ceiling: float
    hypothesis_ids: list[str]
    status: str = "open"
    resolution_refs: list[str] | None = None

    def __post_init__(self):
        if (not isinstance(self.problem_id, str) or not _ID_RE.fullmatch(self.problem_id)
                or not isinstance(self.measured_defect, str) or not self.measured_defect.strip()
                or type(self.loss_ceiling) not in (int, float)
                or not 0 <= self.loss_ceiling < math.inf
                or self.status not in ("open", "closed")):
            raise ValueError("invalid proven problem")
        for refs in (self.evidence_refs, self.hypothesis_ids,
                     *([self.resolution_refs] if self.status == "closed"
                        or self.resolution_refs is not None else [])):
            if (not isinstance(refs, list) or not refs
                    or any(not isinstance(ref, str) or not ref.strip() for ref in refs)):
                raise ValueError("proven problem requires evidence and hypothesis references")


_GATE_DIGEST_FIELDS = ("validator_sha256", "source_sha256", "config_sha256", "batch_sha256")


def _receipt_signature(payload: dict, key: bytes, *, allow_nan: bool) -> str:
    unsigned = {name: value for name, value in payload.items() if name != "signature"}
    digest = canonical_digest(unsigned, allow_nan=allow_nan)
    return hmac.new(key, digest.encode("ascii"), hashlib.sha256).hexdigest()


def sign_receipt(payload: dict, key: bytes) -> str:
    # Old producers can sign a failed measurement. Validation still refuses it as evidence.
    return _receipt_signature(payload, key, allow_nan=True)


def verify_cpu_receipt(payload: dict, key: bytes) -> None:
    if (not key or not isinstance(payload, dict) or type(payload.get("version")) is not int
            or payload["version"] != 1 or payload.get("cuda_visible_devices") != ""
            or payload.get("passed") is not True):
        raise ValueError("a successful CPU receipt is required")
    signature = payload.get("signature")
    if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, _receipt_signature(payload, key, allow_nan=False))):
        raise ValueError("invalid CPU receipt signature")


def _channel_names(values) -> set[str]:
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
        fields = (*_GATE_DIGEST_FIELDS, *(("checkpoint_sha256",) if "checkpoint_sha256" in expected
                                          else ()))
        for field in fields:
            digest = expected.get(field)
            if (not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                    or row.get(field) != digest):
                raise ValueError(f"scientific gate binding mismatch for {field}")
        channels = _channel_names(expected.get("expected_channels"))
        if _channel_names(row.get("expected_channels")) != channels:
            raise ValueError("scientific gate channel declaration mismatch")
        if "challenge" in expected and row.get("challenge") != expected["challenge"]:
            raise ValueError("scientific gate challenge mismatch")
        negative = row.get("negative_self_tests")
        required_negative = expected.get("negative_self_tests")
        if (not isinstance(negative, dict) or not negative
                or any(not isinstance(name, str) or not name.strip() or passed is not True
                       for name, passed in negative.items())
                or (required_negative is not None and set(negative) != _channel_names(required_negative))):
            raise ValueError("negative self-tests must pass")
        checks = row.get("checks")
        if not isinstance(checks, list) or any(not isinstance(check, dict) for check in checks):
            raise ValueError("invalid scientific gate checks")
        if _channel_names([check.get("channel") for check in checks]) != channels:
            raise ValueError("scientific gate checks must cover all expected channels")
        for check in checks:
            if check.get("passed") is not True:
                raise ValueError("scientific gate channel failed")
            self._verify_channel(check)

    def _verify_channel(self, check: dict) -> None:
        for field in ("gradient", "ablation_delta"):
            value = check.get(field)
            if (type(value) not in (int, float) or not value or abs(value) > sys.float_info.max
                    or not math.isfinite(value)):
                raise ValueError(f"{self.kind} channel needs finite non-zero {field}")


class ActivityGateReceipt(DataGateReceipt):
    kind = "activity"


def _receipt_key(spec):
    name = spec.get("key_env")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
        raise ValueError("missing trusted receipt key reference")
    return os.environ.get(name, "").encode()


def _verify_fix(bug):
    receipt = bug.get("verification_receipt")
    try:
        verify_cpu_receipt(receipt, _receipt_key(bug))
        if (receipt.get("kind") != "bug_fix" or receipt.get("bug_id") != bug["bug_id"]
                or receipt.get("fix_commit") != bug["fix_commit"]
                or receipt.get("test") != bug["verification_test"]
                or type(receipt.get("tests_run")) is not int or receipt["tests_run"] <= 0
                or type(receipt.get("exit_code")) is not int or receipt["exit_code"] != 0):
            raise ValueError("CPU test receipt does not match the bug fix")
    except (TypeError, ValueError) as exc:
        raise AdmissionRefusal("bug_fix_unverified", str(exc)) from exc


def _verify_stage_gates(registry, stage):
    types = {"activity": ActivityGateReceipt, "data": DataGateReceipt}
    gates = registry.get("scientific_gates", {})
    if not isinstance(gates, dict):
        raise AdmissionRefusal("scientific_gate_refused", "invalid scientific gates")
    for scope in dict.fromkeys(("*", stage)):
        if scope not in gates:
            continue
        specs = gates[scope]
        if not isinstance(specs, list) or not specs:
            raise AdmissionRefusal("scientific_gate_refused", "empty scientific gate policy")
        for spec in specs:
            try:
                types[spec["kind"]](spec["receipt"]).verify(
                    expected=spec["expected"], key=_receipt_key(spec))
            except (KeyError, AttributeError, TypeError, ValueError) as exc:
                raise AdmissionRefusal("scientific_gate_refused", str(exc)) from exc


def validate_admission_registry(raw: dict) -> dict:
    """Validate legacy v1 or receipt-bound v2 stage admission policy."""
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] not in (1, 2):
        raise AdmissionRefusal("registry_invalid", "admission registry must be a version 1 or 2 object")
    raw_bugs = raw.get("bugs", [])
    raw_kills = raw.get("kill_list", [])
    if not isinstance(raw_bugs, list) or not isinstance(raw_kills, list):
        raise AdmissionRefusal("registry_invalid", "bugs and kill_list must be lists")
    bugs = []
    seen_bugs = set()
    for item in raw_bugs:
        bug = _validate_bug(item)
        if bug["bug_id"] in seen_bugs:
            raise AdmissionRefusal("registry_invalid", f"duplicate bug_id {bug['bug_id']!r}")
        if raw["version"] >= 2 or "verification_receipt" in item:
            for field in ("verification_receipt", "key_env"):
                if field in item:
                    bug[field] = copy.deepcopy(item[field])
        seen_bugs.add(bug["bug_id"])
        bugs.append(bug)
    kills = []
    seen_kills = set()
    for item in raw_kills:
        entry = _validate_kill_entry(item)
        if entry["kill_id"] in seen_kills:
            raise AdmissionRefusal("registry_invalid", f"duplicate kill_id {entry['kill_id']!r}")
        seen_kills.add(entry["kill_id"])
        kills.append(entry)
    validated = {"version": raw["version"], "bugs": bugs, "kill_list": kills}
    if "scientific_gates" in raw:
        validated["scientific_gates"] = copy.deepcopy(raw["scientific_gates"])
    if "proven_problems" in raw:
        try:
            if not isinstance(raw["proven_problems"], list):
                raise ValueError("proven_problems must be a list")
            problems = [ProvenProblem(**item) for item in raw["proven_problems"]]
            if len({problem.problem_id for problem in problems}) != len(problems):
                raise ValueError("duplicate proven problem ID")
        except (TypeError, ValueError) as exc:
            raise AdmissionRefusal("registry_invalid", str(exc)) from exc
        validated["proven_problems"] = [asdict(problem) for problem in problems]
    return validated


def load_admission_registry(source: dict | Path | str) -> dict:
    """Load and validate an admission registry from a dict or JSON file."""
    if isinstance(source, dict):
        return validate_admission_registry(source)
    try:
        path = Path(source)
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError) as exc:
        raise AdmissionRefusal("registry_unavailable",
                               f"cannot load admission registry: {exc}") from exc
    return validate_admission_registry(raw)


def bind_bug_fix(registry: dict, bug_id: str, *, fix_commit: str, verification_test: str,
                 fixed_at: float | None = None, verification_receipt: dict | None = None,
                 key_env: str | None = None) -> dict:
    """Return a new validated registry with the bug marked fixed while preserving full history."""
    validated = validate_admission_registry(registry)
    if (not isinstance(fix_commit, str) or not fix_commit.strip()
            or not isinstance(verification_test, str) or not verification_test.strip()):
        raise AdmissionRefusal("bug_fix_unverified",
                               "binding a bug fix requires non-empty fix_commit and verification_test")
    try:
        ts = time.time() if fixed_at is None else float(fixed_at)
        if isinstance(fixed_at, bool) or not math.isfinite(ts):
            raise ValueError("fixed_at must be a finite timestamp")
    except (ValueError, TypeError, OverflowError) as exc:
        raise AdmissionRefusal("bug_fix_unverified", "invalid fixed_at timestamp") from exc
    matched = False
    updated_bugs = []
    for bug in validated["bugs"]:
        if bug["bug_id"] == bug_id:
            matched = True
            history = [*bug["history"], {
                "event": "fixed",
                "fix_commit": fix_commit.strip(),
                "verification_test": verification_test.strip(),
                "timestamp": ts,
            }]
            bug = {
                **bug,
                "status": "fixed",
                "fix_commit": fix_commit.strip(),
                "verification_test": verification_test.strip(),
                "history": history,
            }
            if verification_receipt is not None or validated["version"] >= 2:
                bug.update(verification_receipt=verification_receipt, key_env=key_env)
                _verify_fix(bug)
        updated_bugs.append(bug)
    if not matched:
        raise AdmissionRefusal("bug_not_found", f"unknown bug_id {bug_id!r}")
    return validate_admission_registry({
        **validated,
        "bugs": updated_bugs,
    })


def register_killed_hypothesis(registry: dict, *, kill_id: str, title: str, factors: dict,
                               reason: str, evidence_refs: list[str] | None = None) -> dict:
    """Return a new validated registry with an appended Kill-List entry."""
    validated = validate_admission_registry(registry)
    entry = _validate_kill_entry({
        "kill_id": kill_id,
        "title": title,
        "factors": factors,
        "reason": reason,
        "evidence_refs": evidence_refs or [],
    })
    return validate_admission_registry({
        **validated,
        "kill_list": [*validated["kill_list"], entry],
    })


def _append_audit(audit_log: Path | None, record: dict) -> None:
    if audit_log is None:
        return
    audit_log = Path(audit_log)
    audit_log.parent.mkdir(parents=True, exist_ok=True)
    safe = {
        key: (redact_persisted_text(val, max_chars=300) if isinstance(val, str) else val)
        for key, val in record.items()
    }
    append_jsonl_bytes_locked(
        audit_log,
        json.dumps(safe, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n",
    )


def check_pre_lease_admission(
    registry: dict | Path | str,
    *,
    stage: str,
    factors: dict | None = None,
    new_factors: dict | None = None,
    operator_override: dict | None = None,
    technical_retry: bool = False,
    audit_log: Path | None = None,
) -> dict:
    """Enforce Bug Registry stage locks and Kill-List factor guards prior to GPU lease acquisition."""
    if not isinstance(stage, str) or not stage.strip():
        raise AdmissionRefusal("stage_invalid", "admission check requires a non-empty target stage")
    target_stage = stage.strip()
    validated = load_admission_registry(registry)

    blocking_bugs = [
        bug["bug_id"]
        for bug in validated["bugs"]
        if bug["status"] == "open"
        and bug["severity"] == "critical"
        and ("*" in bug["affected_stages"] or target_stage in bug["affected_stages"])
    ]
    if blocking_bugs:
        receipt = {
            "admitted": False,
            "stage": target_stage,
            "code": "stage_blocked_by_bug",
            "blocking_bugs": blocking_bugs,
            "checked_at": time.time(),
        }
        _append_audit(audit_log, receipt)
        raise AdmissionRefusal(
            "stage_blocked_by_bug",
            f"stage {target_stage!r} is locked by open critical bug(s): {', '.join(blocking_bugs)}",
            details=receipt,
        )

    # Existing v1 policies retain their legacy fix records. Opt into v2 for receipt enforcement.
    for bug in validated["bugs"]:
        if (bug["status"] == "fixed" and bug["severity"] == "critical"
                and ("*" in bug["affected_stages"] or target_stage in bug["affected_stages"])
                and (validated["version"] >= 2 or "verification_receipt" in bug)):
            _verify_fix(bug)
    _verify_stage_gates(validated, target_stage)

    if type(technical_retry) is not bool:
        raise AdmissionRefusal("invalid_technical_retry", "technical_retry must be a boolean")
    if technical_retry or target_stage == "recovery":
        receipt = {
            "admitted": True,
            "stage": target_stage,
            "technical_retry": True,
            "reopened_by": "technical_retry",
            "checked_at": time.time(),
        }
        _append_audit(audit_log, receipt)
        return receipt

    if factors is None:
        receipt = {
            "admitted": True,
            "stage": target_stage,
            "technical_retry": False,
            "checked_at": time.time(),
        }
        _append_audit(audit_log, receipt)
        return receipt

    base_fp = hypothesis_factor_fingerprint(factors)
    kills_by_fp = {entry["factor_fingerprint"]: entry for entry in validated["kill_list"]}
    matched = kills_by_fp.get(base_fp)
    if matched is None:
        receipt = {
            "admitted": True,
            "stage": target_stage,
            "factor_fingerprint": base_fp,
            "checked_at": time.time(),
        }
        _append_audit(audit_log, receipt)
        return receipt

    if new_factors is not None:
        if not isinstance(new_factors, dict) or not new_factors:
            raise AdmissionRefusal("invalid_new_factors", "new_factors must be a non-empty object")
        merged = {**factors, **new_factors}
        merged_fp = hypothesis_factor_fingerprint(merged)
        if merged_fp != base_fp and merged_fp not in kills_by_fp:
            receipt = {
                "admitted": True,
                "stage": target_stage,
                "matched_kill_id": matched["kill_id"],
                "base_factor_fingerprint": base_fp,
                "factor_fingerprint": merged_fp,
                "reopened_by": "new_factor",
                "new_factor_keys": sorted(str(k) for k in new_factors),
                "checked_at": time.time(),
            }
            _append_audit(audit_log, receipt)
            return receipt

    if operator_override is not None:
        if not isinstance(operator_override, dict):
            raise AdmissionRefusal("invalid_override", "operator_override must be an object")
        override_id = operator_override.get("override_id")
        approved_by = operator_override.get("approved_by")
        reason = operator_override.get("reason")
        if (isinstance(override_id, str) and _ID_RE.fullmatch(override_id)
                and isinstance(approved_by, str) and approved_by.strip()
                and isinstance(reason, str) and reason.strip()):
            receipt = {
                "admitted": True,
                "stage": target_stage,
                "matched_kill_id": matched["kill_id"],
                "factor_fingerprint": base_fp,
                "reopened_by": "operator_override",
                "override_id": override_id,
                "approved_by": approved_by.strip(),
                "override_reason": reason.strip(),
                "checked_at": time.time(),
            }
            _append_audit(audit_log, receipt)
            return receipt
        raise AdmissionRefusal(
            "invalid_override",
            "operator_override requires valid override_id, approved_by and reason",
        )

    receipt = {
        "admitted": False,
        "stage": target_stage,
        "code": "hypothesis_killed",
        "matched_kill_id": matched["kill_id"],
        "factor_fingerprint": base_fp,
        "checked_at": time.time(),
    }
    _append_audit(audit_log, receipt)
    raise AdmissionRefusal(
        "hypothesis_killed",
        f"hypothesis matches killed entry {matched['kill_id']!r} ({matched['reason']}); "
        "record an explicit differentiating new_factors coordinate or an audited operator_override",
        details=receipt,
    )


__all__ = [
    "ActivityGateReceipt",
    "AdmissionRefusal",
    "BUG_SEVERITIES",
    "BUG_STATUSES",
    "DataGateReceipt",
    "ProvenProblem",
    "bind_bug_fix",
    "check_pre_lease_admission",
    "hypothesis_factor_fingerprint",
    "load_admission_registry",
    "register_killed_hypothesis",
    "sign_receipt",
    "validate_admission_registry",
    "verify_cpu_receipt",
]
