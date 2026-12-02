"""Versioned composite promotion contracts, independent of scalar champion selection.

The core owns verdict semantics only. `harness/per_query.py` injects the existing paired reducer
and Holm implementation; no engine ranking, model call or UI state is changed here. Missing or
contradictory evidence is UNKNOWN, never a promotion.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math


def canonical_digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def cohort_digest(cohort: dict) -> str:
    return canonical_digest({"query_ids": cohort.get("query_ids"),
                             "clusters": cohort.get("clusters"),
                             "weights": cohort.get("weights")})


def _unknown(reason: str, *, contract=None, evidence=None) -> dict:
    return {"version": 1, "gate_verdict": "UNKNOWN", "promotion_allowed": False,
            "reason": reason[:500], "conditions": [],
            "contract_digest": canonical_digest(contract or {}),
            "evidence_digest": canonical_digest(evidence or {}),
            "verdict_digest": canonical_digest({"reason": reason[:500],
                                                "contract": contract or {},
                                                "evidence": evidence or {}}),
            "champion_selection": "separate_scalar_incumbent"}


def _finite_number(value) -> bool:
    return type(value) in (int, float) and not isinstance(value, bool) and math.isfinite(value)


def _threshold(condition: dict, stats: dict) -> str:
    direction = condition.get("direction", "max")
    if direction not in ("max", "min"):
        return "unknown"
    threshold_key = "min_delta" if direction == "max" else "max_delta"
    threshold = condition.get(threshold_key)
    if not _finite_number(threshold):
        return "unknown"
    if condition.get("require_ci"):
        low, high = stats.get("ci95_low"), stats.get("ci95_high")
        if not _finite_number(low) or not _finite_number(high):
            return "unknown"
        estimate = low if direction == "max" else high
    else:
        estimate = stats.get("estimate")
    if not _finite_number(estimate):
        return "unknown"
    if direction == "max" and estimate < threshold:
        return "fail"
    if direction == "min" and estimate > threshold:
        return "fail"
    return "pass"


def _condition_status(condition: dict, stats: dict, alpha: float) -> str:
    status = _threshold(condition, stats)
    if status != "pass" or not condition.get("require_significant"):
        return status
    adjusted = stats.get("p_adjusted")
    if not _finite_number(adjusted):
        return "unknown"
    return "fail" if adjusted >= alpha else "pass"


def _receipt_status(contract: dict, evidence: dict, validator_keys) -> tuple[str, dict]:
    receipt = contract.get("validator_receipt")
    if receipt is None:
        return "not_required", {}
    if not isinstance(receipt, dict):
        return "unknown", {"reason": "validator receipt is not an object"}
    mode = receipt.get("mode", "BLOCKING")
    if mode not in ("BLOCKING", "INFO"):
        return "unknown", {"reason": "invalid validator mode"}
    payload = receipt.get("signed_payload")
    signature = str(receipt.get("signature") or "")
    validator_id = str(receipt.get("validator_id") or "")
    expected_sha = str(receipt.get("signed_payload_sha256") or "")
    actual_sha = canonical_digest(payload)
    key = (validator_keys or {}).get(validator_id)
    if (not payload or not isinstance(payload, dict) or actual_sha != expected_sha
            or not key or not signature):
        return "unknown", {"reason": "validator receipt payload, digest or key is unavailable"}
    if payload.get("gt_digest") != contract.get("gt_digest"):
        return "unknown", {"reason": "validator receipt names another GT"}
    if payload.get("evidence_digest") != canonical_digest(evidence):
        return "unknown", {"reason": "validator receipt names another evidence generation"}
    if payload.get("mode") != mode or payload.get("contract_digest") != canonical_digest(
            {key: value for key, value in contract.items() if key != "validator_receipt"}):
        return "unknown", {"reason": "validator receipt names another contract or mode"}
    if isinstance(key, str):
        key = key.encode("utf-8")
    expected = hmac.new(key, json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                        ensure_ascii=False).encode("utf-8"),
                        hashlib.sha256).hexdigest()
    supplied = signature.removeprefix("sha256=")
    if not hmac.compare_digest(expected, supplied):
        return "unknown", {"reason": "validator receipt signature is invalid"}
    status = payload.get("status")
    if status not in ("PASS", "FAIL", "UNKNOWN") or receipt.get("status") != status:
        return "unknown", {"reason": "validator receipt has no valid verdict"}
    return status, {"validator_id": validator_id, "signed_payload_sha256": actual_sha,
                    "mode": mode, "status": status}


def evaluate_gate_contract(contract: dict, evidence: dict, *, contrast, holm,
                           validator_keys=None) -> dict:
    """Evaluate one declarative contract and return its deterministic verdict receipt.

    ``contrast(kind, vectors, clusters)`` is the existing paired reducer. ``holm(pvalues)`` is the
    existing family-adjustment function. Both are injected to keep core layering acyclic.
    """
    try:
        if (not isinstance(contract, dict) or contract.get("version") != 1
                or not isinstance(contract.get("contract_id"), str) or not contract["contract_id"]):
            return _unknown("contract version or contract_id is invalid", contract=contract,
                            evidence=evidence)
        cohorts = contract.get("cohorts")
        evidence_cohorts = evidence.get("cohorts") if isinstance(evidence, dict) else None
        if not isinstance(cohorts, dict) or not cohorts or not isinstance(evidence_cohorts, dict):
            return _unknown("cohorts or evidence cohorts are missing", contract=contract,
                            evidence=evidence)
        gt = canonical_digest({"cohorts": {name: cohort_digest(cohort)
                                           for name, cohort in cohorts.items()},
                               "weights_digest": contract.get("weights_digest")})
        if contract.get("gt_digest") != gt or evidence.get("gt_digest") != gt:
            return _unknown("GT digest does not match the declared cohort family",
                            contract=contract, evidence=evidence)
        for name, cohort in cohorts.items():
            actual = evidence_cohorts.get(name)
            query_ids, clusters = cohort.get("query_ids"), cohort.get("clusters")
            if (not isinstance(query_ids, list) or not isinstance(clusters, list)
                    or len(query_ids) != len(clusters) or not query_ids
                    or any(not isinstance(query, str) or not query for query in query_ids)
                    or len(set(query_ids)) != len(query_ids)
                    or cohort.get("digest") != cohort_digest(cohort)
                    or not isinstance(actual, dict) or actual.get("digest") != cohort["digest"]):
                return _unknown(f"cohort {name!r} is mismatched or incomplete",
                                contract=contract, evidence=evidence)
            if not isinstance(actual.get("conditions"), dict):
                return _unknown(f"cohort {name!r} has no condition evidence",
                                contract=contract, evidence=evidence)
        if contract.get("weights_digest") and evidence.get("weights_digest") != contract["weights_digest"]:
            return _unknown("weights digest is mismatched", contract=contract, evidence=evidence)

        rows = []
        for condition in contract.get("conditions") or []:
            row = dict(condition)
            cohort = condition.get("cohort")
            vectors = evidence_cohorts[cohort]["conditions"].get(condition.get("id"))
            if vectors is None:
                row.update({"status": "unknown", "reason": "condition evidence is missing"})
            else:
                try:
                    stats = contrast(condition.get("kind", "mean"), vectors,
                                     cohorts[cohort]["clusters"])
                    row.update(stats)
                    row["status"] = "computed"
                except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                    row.update({"status": "unknown", "reason": f"{type(exc).__name__}: {exc}"[:300]})
            rows.append(row)
        for factorial in contract.get("factorials") or []:
            row = dict(factorial)
            cohort = factorial.get("cohort")
            cells = evidence_cohorts[cohort]["conditions"].get(factorial.get("id"), {}).get("cells")
            try:
                if factorial.get("kind", "mean") != "mean" or not isinstance(cells, dict):
                    raise ValueError("factorial evidence requires mean cells")
                differences = {}
                cohort_size = len(cohorts[cohort]["clusters"])
                for name in ("00", "01", "10", "11"):
                    cell = cells[name]
                    if len(cell["treatment"]) != cohort_size or len(cell["control"]) != cohort_size:
                        raise ValueError("factorial cell lengths must match cohort")
                    differences[name] = [float(a) - float(b) for a, b in
                                         zip(cell["treatment"], cell["control"])]
                interaction = [d11 - d10 - d01 + d00 for d11, d10, d01, d00 in
                               zip(differences["11"], differences["10"],
                                   differences["01"], differences["00"])]
                stats = contrast("mean", {"treatment": interaction,
                                          "control": [0.0] * len(interaction)},
                                 cohorts[cohort]["clusters"])
                row.update(stats)
                row["status"] = "computed"
                row["contrast"] = "interaction=(Y11-Y10)-(Y01-Y00)"
            except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                row.update({"status": "unknown", "reason": f"{type(exc).__name__}: {exc}"[:300]})
            rows.append(row)

        holm_spec = contract.get("holm") or {}
        alpha = holm_spec.get("alpha", 0.05)
        if not _finite_number(alpha) or not 0 < alpha < 1:
            return _unknown("Holm alpha is invalid", contract=contract, evidence=evidence)
        by_id = {row.get("id"): row for row in rows}
        if not rows or any(not isinstance(key, str) or not key for key in by_id):
            return _unknown("condition ids are missing", contract=contract, evidence=evidence)
        if any(row.get("mode", "BLOCKING") not in ("BLOCKING", "INFO") for row in rows):
            return _unknown("condition mode is invalid", contract=contract, evidence=evidence)
        if len(by_id) != len(rows):
            return _unknown("condition ids are not unique", contract=contract, evidence=evidence)
        assigned = set()
        for family, ids in (holm_spec.get("families") or {}).items():
            if not isinstance(ids, list) or not ids:
                return _unknown(f"Holm family {family!r} is empty or invalid",
                                contract=contract, evidence=evidence)
            for condition_id in ids:
                if condition_id not in by_id or condition_id in assigned:
                    return _unknown(f"Holm family {family!r} references an invalid condition",
                                    contract=contract, evidence=evidence)
                if by_id[condition_id].get("family") != family:
                    return _unknown("Holm family assignment disagrees with condition",
                                    contract=contract, evidence=evidence)
                assigned.add(condition_id)
            computed = [by_id[cid] for cid in ids if by_id[cid].get("status") == "computed"]
            if len(computed) != len(ids):
                for cid in ids:
                    by_id[cid]["holm_status"] = "unknown_family"
                continue
            adjusted = holm([row.get("p_two_sided") for row in computed])
            for row, p in zip(computed, adjusted):
                row["p_adjusted"] = p
                row["family_size"] = len(ids)
                row["holm_status"] = "complete"
        for row in rows:
            family = row.get("family")
            if family and row.get("id") not in assigned:
                row["holm_status"] = "unknown_family"
            row.setdefault("p_adjusted", row.get("p_two_sided"))
            if row.get("status") == "computed":
                row["status"] = _condition_status(row, row, alpha)
                if row.get("holm_status") == "unknown_family" and row.get("require_significant"):
                    row["status"] = "unknown"

        receipt_status, receipt = _receipt_status(contract, evidence, validator_keys)
        blocking_unknown = any(row.get("status") == "unknown" and row.get("mode", "BLOCKING") == "BLOCKING"
                               for row in rows)
        blocking_fail = any(row.get("status") == "fail" and row.get("mode", "BLOCKING") == "BLOCKING"
                            for row in rows)
        if receipt_status in ("unknown", "UNKNOWN") and receipt.get("mode", "BLOCKING") == "BLOCKING":
            blocking_unknown = True
        elif receipt_status == "FAIL" and receipt.get("mode", "BLOCKING") == "BLOCKING":
            blocking_fail = True
        verdict = "FAIL" if blocking_fail else "UNKNOWN" if blocking_unknown else "PASS"
        result = {"version": 1, "contract_id": contract["contract_id"],
                  "gate_verdict": verdict, "promotion_allowed": verdict == "PASS",
                  "conditions": rows, "validator_receipt": receipt or {"status": receipt_status},
                  "gt_digest": gt,
                  "contract_digest": canonical_digest(contract),
                  "evidence_digest": canonical_digest(evidence),
                  "champion_selection": "separate_scalar_incumbent"}
        result["verdict_digest"] = canonical_digest(
            {"contract": contract, "evidence": evidence, "conditions": rows,
             "validator": result["validator_receipt"], "verdict": verdict})
        return result
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        return _unknown(f"invalid composite gate contract: {type(exc).__name__}: {exc}",
                        contract=contract, evidence=evidence)


__all__ = ["canonical_digest", "cohort_digest", "evaluate_gate_contract"]
