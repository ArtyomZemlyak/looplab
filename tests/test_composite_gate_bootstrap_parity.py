import hashlib
import hmac
import json

import pytest

from looplab.core.gate_contract import canonical_digest, cohort_digest
from looplab.core.npyio import write_npy, write_npz
from looplab.harness.per_query import evaluate_composite_gate
from looplab.trust.paired import cluster_bootstrap


def _fixture(root):
    queries = ["q0", "q1", "q2", "q3", "q4", "q5"]
    clusters = ["u0", "u0", "u1", "u1", "u2", "u3"]
    control = [0.2, 0.3, 0.4, 0.5, 0.6, 0.7]
    treatment = [0.25, 0.35, 0.49, 0.62, 0.65, 0.79]
    labels = {"query_ids": write_npy(queries, dtype="<U2"),
              "clusters": write_npy(clusters, dtype="<U2")}

    def store(arrays):
        data = write_npz(arrays)
        sha = hashlib.sha256(data).hexdigest()
        (root / f"{sha}.npz").write_bytes(data)
        return {"npz_sha256": sha}

    cohort = store(labels)
    cohort["digest"] = cohort_digest(cohort)
    primary = store({**labels, "treatment": write_npy(treatment), "control": write_npy(control)})
    info = store({**labels, "treatment": write_npy(control), "control": write_npy(treatment)})
    gt = canonical_digest({"cohorts": {"test": cohort["digest"]}, "weights_digest": None})
    contract = {"version": 1, "contract_id": "cpu-parity", "cohorts": {"test": cohort},
                "gt_digest": gt, "ci_method": "cluster_bootstrap", "units": "pp",
                "seed": 170, "replicates": 2500,
                "conditions": [{"id": name, "cohort": "test", "require_ci": True,
                                "mode": mode, "min_delta": 0.0}
                               for name, mode in (("primary", "BLOCKING"), ("note", "INFO"))]}
    evidence = {"gt_digest": gt, "cohorts": {"test": {
        "digest": cohort["digest"], "conditions": {"primary": primary, "note": info}}}}
    return contract, evidence, treatment, control, clusters


@pytest.mark.parametrize("units", ["pp", "relative_pct"])
def test_digest_referenced_bootstrap_matches_paired_reducer(tmp_path, units):
    contract, evidence, t, c, clusters = _fixture(tmp_path)
    contract["units"] = units
    result = evaluate_composite_gate(contract, evidence, npz_root=tmp_path)
    row, note = result["conditions"]
    expected = cluster_bootstrap("mean", {"t": t, "c": c}, clusters, seed=170,
                                 replicates=2500, relative=units == "relative_pct")
    assert result["gate_verdict"] == "PASS"
    assert row["ci95_low"] == expected["ci95_low"] * 100
    assert row["ci95_high"] == expected["ci95_high"] * 100
    assert row["units"] == units and row["replicates"] == 2500
    assert note["status"] == "fail"
    contract["conditions"][0]["min_delta"] = 200
    assert evaluate_composite_gate(contract, evidence, npz_root=tmp_path)["gate_verdict"] == "FAIL"
    del evidence["cohorts"]["test"]["conditions"]["primary"]
    assert evaluate_composite_gate(contract, evidence, npz_root=tmp_path)["gate_verdict"] == "UNKNOWN"


def test_npz_digest_and_cohort_identity_are_checked(tmp_path):
    contract, evidence, *_ = _fixture(tmp_path)
    conditions = evidence["cohorts"]["test"]["conditions"]
    sha = conditions["primary"]["npz_sha256"]
    path = tmp_path / f"{sha}.npz"
    path.write_bytes(path.read_bytes() + b"changed")
    assert evaluate_composite_gate(contract, evidence, npz_root=tmp_path)["gate_verdict"] == "UNKNOWN"

    labels = {"query_ids": write_npy(["q0"] * 6, dtype="<U2"),
              "clusters": write_npy(["u0"] * 6, dtype="<U2")}
    duplicate = write_npz(labels)
    duplicate_sha = hashlib.sha256(duplicate).hexdigest()
    (tmp_path / f"{duplicate_sha}.npz").write_bytes(duplicate)
    cohort = {"npz_sha256": duplicate_sha}
    cohort["digest"] = cohort_digest(cohort)
    contract["cohorts"]["test"] = cohort
    gt = canonical_digest({"cohorts": {"test": cohort["digest"]}, "weights_digest": None})
    contract["gt_digest"] = evidence["gt_digest"] = gt
    evidence["cohorts"]["test"]["digest"] = cohort["digest"]
    assert "cohort" in evaluate_composite_gate(contract, evidence, npz_root=tmp_path)["reason"]


def test_project_receipt_binds_inputs_condition_modes_and_winner(tmp_path):
    contract, evidence, *_ = _fixture(tmp_path)
    contract["project_validator"] = {"validator_id": "project", "validator_sha256": "a" * 64,
                                     "arms": ["candidate", "baseline"]}
    evidence["arm_weights_sha256"] = {"candidate": "b" * 64, "baseline": "c" * 64}
    payload = {"status": "PASS", "mode": "BLOCKING", "gt_digest": contract["gt_digest"],
               "evidence_digest": canonical_digest(evidence), "contract_digest": canonical_digest(contract),
               "winner_arm": "candidate", "validator_sha256": "a" * 64,
               "npz_sha256": sorted(p.stem for p in tmp_path.glob("*.npz")),
               "arm_weights_sha256": dict(evidence["arm_weights_sha256"]),
               "condition_statuses": {"primary": {"mode": "BLOCKING", "status": "pass"},
                                      "note": {"mode": "INFO", "status": "fail"}}}
    secret = b"fixture"
    keys = {"project": secret}

    def evaluate():
        contract["validator_receipt"] = {
            "validator_id": "project", "status": "PASS", "signed_payload": payload,
            "signed_payload_sha256": canonical_digest(payload),
            "signature": hmac.new(secret, json.dumps(payload, sort_keys=True, separators=(",", ":"))
                                  .encode(), hashlib.sha256).hexdigest()}
        return evaluate_composite_gate(contract, evidence, npz_root=tmp_path, validator_keys=keys)

    assert evaluate()["validator_receipt"]["winner_arm"] == "candidate"
    for field, invalid in {"winner_arm": "other", "npz_sha256": [], "validator_sha256": "d" * 64,
                           "arm_weights_sha256": {}, "condition_statuses": {}}.items():
        original, payload[field] = payload[field], invalid
        assert evaluate()["gate_verdict"] == "UNKNOWN"
        payload[field] = original


def test_ratio_bootstrap_and_absent_second_cohort(tmp_path):
    contract, evidence, t, c, clusters = _fixture(tmp_path)
    vectors = {"num_t": t, "num_c": c, "den_t": [1.0] * 6, "den_c": [2.0] * 6}
    contract["conditions"][0]["kind"] = "ratio"
    evidence["cohorts"]["test"]["conditions"]["primary"] = vectors
    row = evaluate_composite_gate(contract, evidence, npz_root=tmp_path)["conditions"][0]
    interval = cluster_bootstrap("ratio", {"nt": t, "nc": c, "dt": vectors["den_t"],
                                           "dc": vectors["den_c"]}, clusters,
                                 replicates=2500, seed=170)
    assert row["ci95_high"] == 100 * interval["ci95_high"]
    contract["cohorts"]["unobserved"] = dict(contract["cohorts"]["test"])
    gt = canonical_digest({"cohorts": {name: cohort["digest"] for name, cohort
                                       in contract["cohorts"].items()}, "weights_digest": None})
    contract["gt_digest"] = evidence["gt_digest"] = gt
    assert evaluate_composite_gate(contract, evidence, npz_root=tmp_path)["gate_verdict"] == "UNKNOWN"


@pytest.mark.parametrize("receipt", [None, {
    "validator_id": "project", "mode": "INFO", "status": "UNKNOWN",
    "signed_payload": {}, "signed_payload_sha256": "bad", "signature": "bad",
}])
def test_invalid_info_validator_receipt_does_not_block_computed_conditions(tmp_path, receipt):
    contract, evidence, *_ = _fixture(tmp_path)
    contract["project_validator"] = {
        "validator_id": "project", "validator_sha256": "a" * 64,
        "arms": ["candidate", "baseline"], "mode": "INFO",
    }
    evidence["arm_weights_sha256"] = {"candidate": "b" * 64, "baseline": "c" * 64}
    if receipt is not None:
        contract["validator_receipt"] = receipt
    result = evaluate_composite_gate(contract, evidence, npz_root=tmp_path)
    assert result["gate_verdict"] == "PASS"
    assert result["promotion_allowed"] is True
    assert result["validator_receipt"]["reason"]


def test_independent_project_style_cluster_bootstrap_and_info_guardrails_parity(tmp_path):
    """Independent reference calculation without calling looplab.trust.paired.cluster_bootstrap."""
    import random

    queries = [f"q{i}" for i in range(12)]
    clusters = [f"u{i // 2}" for i in range(12)]
    control = [0.10, 0.12, 0.20, 0.24, 0.35, 0.31, 0.40, 0.42, 0.50, 0.54, 0.60, 0.62]
    treatment = [0.14, 0.15, 0.25, 0.27, 0.38, 0.35, 0.44, 0.46, 0.55, 0.58, 0.64, 0.66]
    # INFO guardrails: DupCos90 (higher = worse duplicates) and IC Repeat@200 micro-threshold
    dup_cos_t = [0.18] * 12
    dup_cos_c = [0.12] * 12
    ic_rep_t = [0.09] * 12
    ic_rep_c = [0.10] * 12

    by_cluster: dict[str, list[float]] = {}
    for u, t_val, c_val in zip(clusters, treatment, control):
        by_cluster.setdefault(u, []).append(t_val - c_val)
    unique_clusters = list(dict.fromkeys(clusters))
    rng = random.Random(170)
    replicates = 2500
    draws = []
    for _ in range(replicates):
        picked = [unique_clusters[rng.randrange(len(unique_clusters))] for _ in unique_clusters]
        vals = [d for u in picked for d in by_cluster[u]]
        draws.append(sum(vals) / len(vals))
    draws.sort()
    # Independent percentile bounds in percentage points (pp)
    ref_mean_pp = (sum(t - c for t, c in zip(treatment, control)) / len(queries)) * 100.0
    assert 3.0 < ref_mean_pp < 5.0
    assert draws[int(0.025 * replicates)] * 100.0 > 2.0

    labels = {
        "query_ids": write_npy(queries, dtype="<U4"),
        "clusters": write_npy(clusters, dtype="<U4"),
    }

    def store(arrays):
        raw = write_npz(arrays)
        sha = hashlib.sha256(raw).hexdigest()
        (tmp_path / f"{sha}.npz").write_bytes(raw)
        return {"npz_sha256": sha}

    cohort = store(labels)
    cohort["digest"] = cohort_digest(cohort)
    gt = canonical_digest({"cohorts": {"mb3x": cohort["digest"]}, "weights_digest": None})
    contract = {
        "version": 1,
        "contract_id": "ut1-style-parity",
        "cohorts": {"mb3x": cohort},
        "gt_digest": gt,
        "ci_method": "cluster_bootstrap",
        "units": "pp",
        "seed": 170,
        "replicates": replicates,
        "conditions": [
            {"id": "ic_product_recall_200", "cohort": "mb3x", "mode": "BLOCKING",
             "require_ci": True, "min_delta": 2.0},
            {"id": "dup_cos90", "cohort": "mb3x", "mode": "INFO",
             "direction": "min", "max_delta": 0.0},
            {"id": "ic_repeat_200", "cohort": "mb3x", "mode": "INFO",
             "min_delta": 0.0},
        ],
    }
    evidence = {
        "gt_digest": gt,
        "cohorts": {
            "mb3x": {
                "digest": cohort["digest"],
                "conditions": {
                    "ic_product_recall_200": store({
                        **labels, "treatment": write_npy(treatment), "control": write_npy(control),
                    }),
                    "dup_cos90": store({
                        **labels, "treatment": write_npy(dup_cos_t), "control": write_npy(dup_cos_c),
                    }),
                    "ic_repeat_200": store({
                        **labels, "treatment": write_npy(ic_rep_t), "control": write_npy(ic_rep_c),
                    }),
                },
            }
        },
    }
    verdict = evaluate_composite_gate(contract, evidence, npz_root=tmp_path)
    assert verdict["gate_verdict"] == "PASS"
    assert verdict["promotion_allowed"] is True
    by_id = {r["id"]: r for r in verdict["conditions"]}
    assert abs(by_id["ic_product_recall_200"]["estimate"] - ref_mean_pp) < 1e-9
    assert by_id["ic_product_recall_200"]["ci95_low"] > 2.0
    assert by_id["dup_cos90"]["status"] == "fail" and by_id["dup_cos90"]["mode"] == "INFO"
    assert by_id["ic_repeat_200"]["status"] == "fail" and by_id["ic_repeat_200"]["mode"] == "INFO"
