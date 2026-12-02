"""Acceptance tests for the paired looplab wrap vs direct bash CPU benchmark (OPEN-86-18)."""
from __future__ import annotations

from looplab.harness.sidecar_benchmark import (
    evaluate_acceleration_claim,
    run_paired_sidecar_benchmark,
)


def test_matched_cpu_workflow_attributes_dispatch_compute_storage_and_prevents_duplicate_on_fault(
        tmp_path):
    bench_dir = tmp_path / "bench"
    report = run_paired_sidecar_benchmark(bench_dir, task_count=4, step_sleep_s=0.60)

    cur = report["current"]
    cand = report["candidate"]
    verdict = report["verdict"]

    # Direct bash/subprocess repeats work under symmetric concurrent race + lost-reply retry + cold restart;
    # wrap executes 0 duplicates across all three faults.
    assert report["baseline_execution"] == cur["execution_mode"]
    assert cur["execution_mode"] in {"bash", "subprocess"}
    assert cur["duplicate_executions"] == 3
    assert cur["total_executions"] == 7
    assert cand["duplicate_executions"] == 0
    assert cand["total_executions"] == 4
    assert cand["receipt_completeness"] == 1.0

    # Scorer is genuinely distinct from worker and verifies 100% task-level output coverage.
    assert cur["scorer_digest"] != cur["worker_digest"]
    assert cur["verified_quality"] == 1.0 and cur["scored_tasks"] == 4
    assert cand["verified_quality"] == 1.0 and cand["scored_tasks"] == 4

    # Separate dispatch, compute, storage, status and observability_overhead_s intervals are measured.
    assert 0.0 <= cand["p95_dispatch_s"] <= 10.0
    assert cand["p95_compute_s"] >= 0.15
    assert cand["p95_storage_s"] >= 0.0
    assert 0.0 <= cand["p95_status_s"] <= 1.0
    assert cand["observability_overhead_s"] >= 0.0
    assert cand["total_wall_with_observability_s"] >= cand["total_wall_s"]

    # Positive verified speedup + non-inferior quality yields owner-approval recommendation (never auto-adopt).
    assert verdict["protocol_comparable"] is True
    assert verdict["costs_complete"] is True
    assert verdict["latency_targets_met"] is True
    assert verdict["speedup_verified"] is True
    assert verdict["acceleration_claim_allowed"] is True
    assert verdict["verified_speedup_ratio"] > 1.0
    assert verdict["owner_approval_required"] is True
    assert verdict["auto_adopted"] is False
    assert verdict["adoption_decision"] == "recommend_adopt_candidate"

    # C5-07: Repeated benchmark run in the same work_dir gets a clean isolated namespace without collision.
    second = run_paired_sidecar_benchmark(bench_dir, task_count=4, step_sleep_s=0.35)
    assert second["invocation_id"] != report["invocation_id"]
    assert second["candidate"]["total_executions"] == 4
    assert second["candidate"]["duplicate_executions"] == 0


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

    # 4. P1-14: Candidate slower than current (`total_wall_s=200` vs `100`) MUST NOT claim speedup or adopt!
    slowdown = evaluate_acceleration_claim(
        {**base_current, "total_wall_s": 100.0},
        {**faster_candidate, "external_spend_usd": 8.0, "total_wall_s": 200.0},
    )
    assert slowdown["observed_wall_ratio_unclaimed"] == 0.5
    assert slowdown["speedup_verified"] is False
    assert slowdown["acceleration_claim_allowed"] is False
    assert slowdown["verified_speedup_ratio"] is None
    assert slowdown["adoption_decision"] == "keep_current"
    assert "insufficient_wall_time_speedup" in slowdown["withheld_reasons"]

    # 5. P1-14: Using worker script digest as scorer_digest is rejected as incomparable!
    fake_scorer = evaluate_acceleration_claim(
        {**base_current, "worker_digest": "b" * 64},
        {**faster_candidate, "external_spend_usd": 8.0, "worker_digest": "b" * 64},
    )
    assert fake_scorer["protocol_comparable"] is False
    assert fake_scorer["acceleration_claim_allowed"] is False


def test_missing_or_failing_frozen_scorer_withholds_quality_and_acceleration_claim(tmp_path):
    broken_scorer = tmp_path / "broken_scorer.py"
    broken_scorer.write_text("import sys; sys.exit(3)\n", encoding="utf-8")

    failing_report = run_paired_sidecar_benchmark(
        tmp_path / "broken_bench",
        task_count=2,
        step_sleep_s=0.05,
        scorer_script=broken_scorer,
    )
    assert failing_report["current"]["verified_quality"] is None
    assert failing_report["candidate"]["verified_quality"] is None
    assert failing_report["verdict"]["quality_non_inferior"] is False
    assert failing_report["verdict"]["acceleration_claim_allowed"] is False
    assert failing_report["verdict"]["adoption_decision"] == "keep_current"

    missing_report = run_paired_sidecar_benchmark(
        tmp_path / "missing_bench",
        task_count=2,
        step_sleep_s=0.05,
        scorer_script=tmp_path / "does_not_exist.py",
    )
    assert missing_report["verdict"]["acceleration_claim_allowed"] is False
    assert missing_report["verdict"]["adoption_decision"] == "keep_current"
