"""Acceptance tests for the paired looplab wrap vs direct bash CPU benchmark (OPEN-86-18)."""
from __future__ import annotations

from looplab.harness.sidecar_benchmark import (
    evaluate_acceleration_claim,
    run_paired_sidecar_benchmark,
)


def test_matched_cpu_workflow_attributes_dispatch_compute_storage_and_prevents_duplicate_on_fault(
        tmp_path):
    report = run_paired_sidecar_benchmark(tmp_path / "bench", task_count=4, step_sleep_s=0.02)

    cur = report["current"]
    cand = report["candidate"]
    verdict = report["verdict"]

    # Direct bash repeats work under lost-reply and restart fault injection; wrap executes 0 duplicates.
    assert cur["duplicate_executions"] == 2
    assert cur["total_executions"] == 6
    assert cand["duplicate_executions"] == 0
    assert cand["total_executions"] == 4
    assert cand["receipt_completeness"] == 1.0

    # Separate dispatch, compute, storage and status intervals are measured within targets.
    assert 0.0 <= cand["p95_dispatch_s"] <= 10.0
    assert cand["p95_compute_s"] >= 0.015
    assert cand["p95_storage_s"] >= 0.0
    assert 0.0 <= cand["p95_status_s"] <= 1.0

    # With matched protocol, complete zero-GPU/zero-LLM CPU costs and identical quality, claim is valid.
    assert verdict["protocol_comparable"] is True
    assert verdict["costs_complete"] is True
    assert verdict["latency_targets_met"] is True
    assert verdict["acceleration_claim_allowed"] is True


def test_unknown_external_spend_and_incomparable_quality_never_produce_false_speedup_claim():
    base_current = {
        "revision_id": "rev-current",
        "protocol_digest": "a" * 64,
        "scorer_digest": "b" * 64,
        "verified_quality": 0.350,
        "external_spend_usd": 12.50,
        "gpu_hours": 4.0,
        "total_wall_s": 7200.0,
    }
    faster_candidate = {
        "revision_id": "rev-candidate",
        "protocol_digest": "a" * 64,
        "scorer_digest": "b" * 64,
        "verified_quality": 0.352,
        "external_spend_usd": None,  # UNKNOWN external agent spend!
        "gpu_hours": 2.0,
        "total_wall_s": 3600.0,
        "p95_dispatch_s": 0.25,
        "p95_status_s": 0.02,
        "duplicate_executions": 0,
    }

    # 1. UNKNOWN external spend must withhold any speedup claim and keep current revision.
    unknown_spend = evaluate_acceleration_claim(base_current, faster_candidate)
    assert unknown_spend["costs_complete"] is False
    assert unknown_spend["acceleration_claim_allowed"] is False
    assert unknown_spend["verified_speedup_ratio"] is None
    assert unknown_spend["adoption_decision"] == "keep_current"
    assert "unknown_external_or_gpu_spend" in unknown_spend["withheld_reasons"]

    # 2. Mismatched protocol/scorer digest rejects speedup claim even when costs are complete.
    mismatched_proto = evaluate_acceleration_claim(
        base_current,
        {**faster_candidate, "external_spend_usd": 8.0, "protocol_digest": "c" * 64},
    )
    assert mismatched_proto["protocol_comparable"] is False
    assert mismatched_proto["acceleration_claim_allowed"] is False
    assert mismatched_proto["verified_speedup_ratio"] is None
    assert mismatched_proto["adoption_decision"] == "keep_current"

    # 3. Inferior candidate quality beyond non-inferiority margin rejects speedup claim.
    inferior_quality = evaluate_acceleration_claim(
        base_current,
        {**faster_candidate, "external_spend_usd": 8.0, "verified_quality": 0.310},
        non_inferiority_margin=0.005,
    )
    assert inferior_quality["quality_non_inferior"] is False
    assert inferior_quality["acceleration_claim_allowed"] is False
    assert inferior_quality["verified_speedup_ratio"] is None
    assert inferior_quality["adoption_decision"] == "keep_current"
