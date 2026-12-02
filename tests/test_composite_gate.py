"""Declarative multi-cohort Composite Gate Contract over the real paired reducer."""
from __future__ import annotations

import hashlib
import hmac
import json

import anyio
import httpx
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from looplab.cli import app
from looplab.core.gate_contract import canonical_digest, cohort_digest
from looplab.harness.mcp_server import HarnessAPI, build_server
from looplab.harness.per_query import evaluate_composite_gate
from looplab.serve.server import make_app


def _cohort(name="dev"):
    cohort = {"query_ids": [f"q{i}" for i in range(8)],
              "clusters": [f"u{i // 2}" for i in range(8)], "weights": {"protocol": "v1"}}
    cohort["digest"] = cohort_digest(cohort)
    return name, cohort


def _condition(condition_id, *, cohort="dev", mode="BLOCKING", family="primary", **kwargs):
    return {"id": condition_id, "cohort": cohort, "kind": "mean", "mode": mode,
            "direction": "max", "min_delta": 0.0, "family": family,
            "require_significant": True, **kwargs}


def _vectors(delta):
    return {"treatment": [1.0 + delta] * 8, "control": [1.0] * 8}


def _contract_and_evidence(conditions, *, factorials=()):
    name, cohort = _cohort()
    contract = {"version": 1, "contract_id": "gate-v1", "cohorts": {name: cohort},
                "weights_digest": "weights-v1", "conditions": list(conditions),
                "factorials": list(factorials),
                "holm": {"alpha": 0.05, "families": {"primary": [c["id"] for c in conditions]}}}
    gt = canonical_digest({"cohorts": {name: cohort["digest"]}, "weights_digest": "weights-v1"})
    contract["gt_digest"] = gt
    evidence = {"gt_digest": gt, "weights_digest": "weights-v1",
                "cohorts": {name: {"digest": cohort["digest"], "conditions": {}}}}
    for condition in conditions:
        delta = -1.0 if condition["id"] in ("duplicates-guardrail", "latency-note") else 1.0
        evidence["cohorts"][name]["conditions"][condition["id"]] = _vectors(delta)
    return contract, evidence


def test_twelve_condition_profile_blocks_promotion_on_single_blocking_guardrail_despite_positive_primary():
    conditions = [_condition(f"primary-{i}") for i in range(10)]
    conditions += [_condition("duplicates-guardrail"), _condition("latency-note", mode="INFO")]
    contract, evidence = _contract_and_evidence(conditions)
    result = evaluate_composite_gate(contract, evidence)
    assert result["gate_verdict"] == "FAIL" and result["promotion_allowed"] is False
    by_id = {row["id"]: row for row in result["conditions"]}
    assert by_id["primary-0"]["status"] == "pass"
    assert by_id["duplicates-guardrail"]["status"] == "fail"
    assert by_id["latency-note"]["status"] == "fail", "INFO is reported, not hidden"
    evidence["cohorts"]["dev"]["conditions"]["duplicates-guardrail"] = _vectors(1.0)
    promoted = evaluate_composite_gate(contract, evidence)
    assert promoted["gate_verdict"] == "PASS" and promoted["promotion_allowed"] is True
    assert promoted["champion_selection"] == "separate_scalar_incumbent"


def test_mismatched_gt_cohort_or_incomplete_holm_family_returns_unknown_and_refuses_pass():
    conditions = [_condition("primary", require_significant=True),
                  _condition("secondary", require_significant=True)]
    contract, evidence = _contract_and_evidence(conditions)
    wrong_gt = json.loads(json.dumps(evidence))
    wrong_gt["gt_digest"] = "0" * 64
    assert evaluate_composite_gate(contract, wrong_gt)["gate_verdict"] == "UNKNOWN"
    wrong_cohort = json.loads(json.dumps(evidence))
    wrong_cohort["cohorts"]["dev"]["digest"] = "1" * 64
    assert evaluate_composite_gate(contract, wrong_cohort)["gate_verdict"] == "UNKNOWN"
    incomplete = json.loads(json.dumps(evidence))
    del incomplete["cohorts"]["dev"]["conditions"]["secondary"]
    verdict = evaluate_composite_gate(contract, incomplete)
    assert verdict["gate_verdict"] == "UNKNOWN" and verdict["promotion_allowed"] is False
    assert any(row.get("holm_status") == "unknown_family" for row in verdict["conditions"])


def _factorial_contract():
    name, cohort = _cohort()
    factorial = {"id": "axb", "cohort": name, "kind": "mean", "mode": "BLOCKING",
                 "direction": "max", "min_delta": 1.0, "family": "factorial",
                 "require_significant": True}
    contract = {"version": 1, "contract_id": "factorial-v1", "cohorts": {name: cohort},
                "weights_digest": "weights-v1", "conditions": [], "factorials": [factorial],
                "holm": {"alpha": 0.05, "families": {"factorial": ["axb"]}}}
    gt = canonical_digest({"cohorts": {name: cohort["digest"]}, "weights_digest": "weights-v1"})
    contract["gt_digest"] = gt
    differences = {"00": 0.0, "01": 1.0, "10": 2.0, "11": 6.0}
    cells = {key: {"treatment": [1.0 + delta] * 8, "control": [1.0] * 8}
             for key, delta in differences.items()}
    evidence = {"gt_digest": gt, "weights_digest": "weights-v1",
                "cohorts": {name: {"digest": cohort["digest"], "conditions": {"axb": {"cells": cells}}}}}
    return contract, evidence


def test_factorial_2x2_evaluates_interaction_contrast_and_cli_mcp_ui_agree_on_verdict(tmp_path):
    contract, evidence = _factorial_contract()
    direct = evaluate_composite_gate(contract, evidence)
    row = direct["conditions"][0]
    assert row["estimate"] == 3.0 and direct["gate_verdict"] == "PASS"
    assert row["contrast"] == "interaction=(Y11-Y10)-(Y01-Y00)"

    contract_path, evidence_path = tmp_path / "contract.json", tmp_path / "evidence.json"
    contract_path.write_text(json.dumps(contract))
    evidence_path.write_text(json.dumps(evidence))
    cli = CliRunner().invoke(app, ["composite-gate", str(contract_path), str(evidence_path)])
    assert cli.exit_code == 0, cli.output
    cli_body = json.loads(cli.output)
    client = TestClient(make_app(tmp_path / "runs"))
    http = client.post("/api/composite-gate", json={"contract": contract, "evidence": evidence})
    assert http.status_code == 200, http.text
    def bridge(request):
        response = client.request(request.method, str(request.url),
                                  content=request.content, headers=request.headers)
        return httpx.Response(response.status_code, content=response.content,
                              headers={"Content-Type": "application/json"})

    api = HarnessAPI("http://testserver", transport=httpx.MockTransport(bridge))
    server = build_server(api)
    mcp = anyio.run(server.call_tool, "composite_gate", {"contract": contract, "evidence": evidence})
    envelope = mcp.model_dump(by_alias=True)
    mcp_body = envelope.get("structuredContent") or json.loads(envelope["content"][0]["text"])
    mcp_body = mcp_body.get("body", mcp_body)
    assert cli_body["gate_verdict"] == http.json()["gate_verdict"] == mcp_body["gate_verdict"] == "PASS"
    assert cli_body["verdict_digest"] == http.json()["verdict_digest"] == mcp_body["verdict_digest"]


def test_signed_project_validator_receipt_is_bound_and_tampering_is_unknown(monkeypatch):
    contract, evidence = _contract_and_evidence([_condition("primary")])
    payload = {"gt_digest": contract["gt_digest"], "evidence_digest": canonical_digest(evidence),
               "status": "PASS", "mode": "BLOCKING", "contract_digest": canonical_digest(contract)}
    key = b"project-validator-secret"
    signature = hmac.new(key, json.dumps(payload, sort_keys=True, separators=(",", ":"))
                         .encode("utf-8"), hashlib.sha256).hexdigest()
    contract["validator_receipt"] = {
        "validator_id": "project-v1", "status": "PASS", "signed_payload": payload,
        "signed_payload_sha256": canonical_digest(payload), "signature": signature,
        "mode": "BLOCKING"}
    monkeypatch.setenv("LOOPLAB_GATE_VALIDATOR_KEY_PROJECT_V1", key.decode())
    assert evaluate_composite_gate(contract, evidence)["gate_verdict"] == "PASS"
    contract["validator_receipt"]["signature"] = "0" * 64
    verdict = evaluate_composite_gate(contract, evidence)
    assert verdict["gate_verdict"] == "UNKNOWN" and verdict["promotion_allowed"] is False


def test_validator_cannot_replace_the_signed_verdict(monkeypatch):
    contract, evidence = _contract_and_evidence([_condition("primary")])
    payload = {"gt_digest": contract["gt_digest"], "evidence_digest": canonical_digest(evidence),
               "status": "FAIL", "mode": "BLOCKING", "contract_digest": canonical_digest(contract)}
    key = b"test-signing-key"
    monkeypatch.setenv("LOOPLAB_GATE_VALIDATOR_KEY_PROJECT_V1", key.decode())
    signature = hmac.new(key, json.dumps(payload, sort_keys=True, separators=(",", ":"))
                         .encode(), hashlib.sha256).hexdigest()
    contract["validator_receipt"] = {
        "validator_id": "project-v1", "status": "FAIL", "signed_payload": payload,
        "signed_payload_sha256": canonical_digest(payload), "signature": signature}
    assert evaluate_composite_gate(contract, evidence)["gate_verdict"] == "FAIL"
    contract["validator_receipt"]["mode"] = "INFO"
    assert evaluate_composite_gate(contract, evidence)["gate_verdict"] == "UNKNOWN"
    contract["validator_receipt"]["mode"] = "BLOCKING"
    contract["validator_receipt"]["status"] = "PASS"
    assert evaluate_composite_gate(contract, evidence)["gate_verdict"] == "UNKNOWN"


def test_missing_info_evidence_cannot_turn_a_partial_holm_family_into_pass():
    contract, evidence = _contract_and_evidence([_condition("primary"),
                                                  _condition("note", mode="INFO")])
    del evidence["cohorts"]["dev"]["conditions"]["note"]
    assert evaluate_composite_gate(contract, evidence)["gate_verdict"] == "UNKNOWN"


def test_missing_threshold_and_duplicate_query_ids_refuse_promotion():
    for direction, threshold_key in (("max", "min_delta"), ("min", "max_delta")):
        condition = _condition("primary", direction=direction, min_delta=0.0)
        if direction == "min":
            condition["max_delta"] = condition.pop("min_delta")
        contract, evidence = _contract_and_evidence([condition])
        condition = contract["conditions"][0]
        condition.pop(threshold_key)
        verdict = evaluate_composite_gate(contract, evidence)
        assert verdict["gate_verdict"] == "UNKNOWN" and verdict["promotion_allowed"] is False

    contract, evidence = _contract_and_evidence([_condition("primary")])
    cohort = contract["cohorts"]["dev"]
    cohort["query_ids"][1] = cohort["query_ids"][0]
    cohort["digest"] = cohort_digest(cohort)
    contract["gt_digest"] = canonical_digest({
        "cohorts": {"dev": cohort["digest"]}, "weights_digest": "weights-v1"})
    evidence["gt_digest"] = contract["gt_digest"]
    evidence["cohorts"]["dev"]["digest"] = cohort["digest"]
    verdict = evaluate_composite_gate(contract, evidence)
    assert verdict["gate_verdict"] == "UNKNOWN" and verdict["promotion_allowed"] is False


def test_mismatched_factorial_cell_length_is_unknown():
    contract, evidence = _factorial_contract()
    evidence["cohorts"]["dev"]["conditions"]["axb"]["cells"]["00"]["control"].append(1.0)
    assert evaluate_composite_gate(contract, evidence)["gate_verdict"] == "UNKNOWN"
