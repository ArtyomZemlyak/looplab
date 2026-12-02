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
import json
import re
import time
from pathlib import Path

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


def hypothesis_factor_fingerprint(factors: dict) -> str:
    """Compute a title-invariant SHA256 over normalized scientific factors."""
    if not isinstance(factors, dict):
        raise AdmissionRefusal("invalid_hypothesis_factors", "hypothesis factors must be an object")
    cleaned = _canonicalize_factor_value(factors)
    if not cleaned:
        raise AdmissionRefusal(
            "invalid_hypothesis_factors",
            "hypothesis factors must contain at least one non-cosmetic coordinate",
        )
    return canonical_digest(cleaned)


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
    computed_fp = hypothesis_factor_fingerprint(factors) if factors is not None else None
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
        "evidence_refs": list(refs),
    }


def validate_admission_registry(raw: dict) -> dict:
    """Validate a structured v1 Bug Registry + Kill-List document (fail closed)."""
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        raise AdmissionRefusal("registry_invalid", "admission registry must be a version 1 object")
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
    return {"version": 1, "bugs": bugs, "kill_list": kills}


def load_admission_registry(source: dict | Path | str) -> dict:
    """Load and validate an admission registry from a dict or JSON file."""
    if isinstance(source, dict):
        return validate_admission_registry(source)
    path = Path(source)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AdmissionRefusal("registry_unavailable",
                               f"cannot load admission registry: {exc}") from exc
    return validate_admission_registry(raw)


def bind_bug_fix(registry: dict, bug_id: str, *, fix_commit: str, verification_test: str,
                 fixed_at: float | None = None) -> dict:
    """Return a new validated registry with the bug marked fixed while preserving full history."""
    validated = validate_admission_registry(registry)
    if (not isinstance(fix_commit, str) or not fix_commit.strip()
            or not isinstance(verification_test, str) or not verification_test.strip()):
        raise AdmissionRefusal("bug_fix_unverified",
                               "binding a bug fix requires non-empty fix_commit and verification_test")
    ts = time.time() if fixed_at is None else float(fixed_at)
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
        updated_bugs.append(bug)
    if not matched:
        raise AdmissionRefusal("bug_not_found", f"unknown bug_id {bug_id!r}")
    return validate_admission_registry({
        "version": 1,
        "bugs": updated_bugs,
        "kill_list": validated["kill_list"],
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
        "version": 1,
        "bugs": validated["bugs"],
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
    "AdmissionRefusal",
    "BUG_SEVERITIES",
    "BUG_STATUSES",
    "bind_bug_fix",
    "check_pre_lease_admission",
    "hypothesis_factor_fingerprint",
    "load_admission_registry",
    "register_killed_hypothesis",
    "validate_admission_registry",
]
