"""Acceptance tests for domain-neutral Rulepack plugins and CPU Red-Team panel receipts (OPEN-86-17)."""
from __future__ import annotations

import pytest

from looplab.events.eventstore import EventStore
from looplab.events.invalidation import node_evidence, revoke_evidence
from looplab.events.run_generation import run_generation_token
from looplab.harness.rulepacks import (
    RulepackValidationError,
    project_cpu_panel_receipts,
    record_cpu_panel_receipt,
    run_rulepack_negative_selftests,
    validate_report_against_rulepack,
)


def _sample_rulepack() -> dict:
    return {
        "version": 1,
        "rulepack_id": "generic-ml-rigor",
        "rulepack_version": "1.0.0",
        "report_rules": {
            "max_body_bytes": 32768,
            "require_resolvable_links": True,
            "require_uniform_cohort_per_table": True,
            "require_synced_evidence": True,
            "forbidden_patterns": [r"TODO_UNVERIFIED_NUMBER"],
        },
    }


def test_domain_neutral_rulepack_runs_negative_report_selftests_and_blocks_corrupt_export(tmp_path):
    rulepack = _sample_rulepack()
    selftest = run_rulepack_negative_selftests(rulepack)
    assert selftest["passed"] is True
    assert {
        "broken_link",
        "corrupt_media_attachment",
        "cohort_mixing",
        "invalidated_or_unsynced_lineage",
    } <= set(selftest["negative_checks_verified"])

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    valid_chart = run_dir / "chart.png"
    valid_chart.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR-synthetic-valid-header")

    store = EventStore(run_dir / "events.jsonl")
    store.append("run_started", {"direction": "max", "run_id": "exp-1", "run_uid": "uid-rp-1"})
    for nid, score in ((0, 0.312), (1, 0.348)):
        store.append("node_created", {"node_id": nid, "idea": {"operator": "draft"},
                                      "code": "", "files": {}, "operator": "draft", "parent_ids": []})
        store.append("node_evaluated", {"node_id": nid, "metric": score})

    clean_report = {
        "report_id": "export:clean-v1",
        "body": "Verified chart: [Main curve](chart.png)\nAll numbers match the live ledger.",
        "comparison_tables": [{
            "table_id": "dev-strict",
            "rows": [
                {"arm": "control", "cohort_id": "holdout-v2", "score": 0.312},
                {"arm": "candidate", "cohort_id": "holdout-v2", "score": 0.348},
            ],
        }],
        "claim_refs": ["claim:gain-v2"],
        "key_metrics": {
            "nodes": [
                {"node_id": 0, "node_generation": 0, "reported_metric": 0.312},
                {"node_id": 1, "node_generation": 0, "reported_metric": 0.348},
            ],
        },
    }
    explicit_deps = {"claim:gain-v2": [node_evidence(1, 0), node_evidence(0, 0)]}

    passed = validate_report_against_rulepack(
        clean_report,
        rulepack=rulepack,
        run_dir=run_dir,
        extra_dependencies=explicit_deps,
    )
    assert passed["ok"] is True

    # 1. Broken link + cohort mixing + stale number are all caught and block export!
    corrupt_report = {
        "report_id": "export:corrupt-v1",
        "body": "Broken reference: [Missing](missing_plot.png)",
        "comparison_tables": [{
            "table_id": "mixed",
            "rows": [
                {"arm": "control", "cohort_id": "holdout-v2", "score": 0.312},
                {"arm": "candidate", "cohort_id": "leaky-dev-v1", "score": 0.499},
            ],
        }],
        "key_metrics": {
            "nodes": [{"node_id": 1, "node_generation": 0, "reported_metric": 0.999}],
        },
    }
    with pytest.raises(RulepackValidationError) as blocked:
        validate_report_against_rulepack(corrupt_report, rulepack=rulepack, run_dir=run_dir)
    defect_codes = {d["code"] for d in blocked.value.defects}
    assert {"broken_link", "cohort_mixing", "stale_reported_number"} <= defect_codes

    # 2. Revoking node 1 propagates through explicit claim dependency `claim:gain-v2` and blocks export!
    revoke_evidence(store, node_evidence(1, 0), "post-audit cohort mismatch")
    with pytest.raises(RulepackValidationError) as revoked_block:
        validate_report_against_rulepack(
            clean_report,
            rulepack=rulepack,
            run_dir=run_dir,
            extra_dependencies=explicit_deps,
        )
    assert any(d["code"] == "invalidated_or_unsynced_lineage" for d in revoked_block.value.defects)


def test_cpu_panel_receipt_records_evidence_and_nomination_without_granting_gpu_or_mutating_skills(
        tmp_path, monkeypatch):
    def forbid_gpu_or_spawn(*args, **kwargs):
        pytest.fail("CPU panel receipt must never allocate GPUs or spawn subprocesses")

    monkeypatch.setattr("looplab.engine.resources.PerDeviceGpuAllocator.acquire", forbid_gpu_or_spawn)
    monkeypatch.setattr("subprocess.Popen", forbid_gpu_or_spawn)

    run_dir = tmp_path / "panel_run"
    run_dir.mkdir()
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    skill_file = skills_dir / "SKILL.md"
    original_skill_bytes = b"---\nname: generic-review\n---\nImmutable skill text.\n"
    skill_file.write_bytes(original_skill_bytes)

    store = EventStore(run_dir / "events.jsonl")
    store.append("run_started", {"direction": "max", "run_id": "panel-exp", "run_uid": "uid-panel-1"})
    store.append("node_created", {"node_id": 0, "idea": {"operator": "draft"},
                                  "code": "", "files": {}, "operator": "draft", "parent_ids": []})
    store.append("node_evaluated", {"node_id": 0, "metric": 0.275})

    gen_v1 = run_generation_token(store.read_all())
    rulepack = _sample_rulepack()

    receipt = record_cpu_panel_receipt(
        run_dir,
        panel_id="cycle-01-redteam",
        rulepack=rulepack,
        expected_generation=gen_v1,
        auditor_findings=[
            {"auditor_id": "auditor-sol", "role": "cpu_auditor", "finding": "Check tail cohort calibration"},
            {"auditor_id": "auditor-kimi", "role": "cpu_auditor", "finding": "Feature bit inactive on eval"},
        ],
        arbiter_verdict={
            "arbiter_id": "arbiter-carbon",
            "summary": "Ablate clock feature alone before scaling",
        },
        nominated_next_step={
            "hypothesis": "Isolate sequence clock feature without inactive auxiliary bit",
            "factors": {"architecture": "seq-transformer", "features": ["seq_clock"]},
            "target_stage": "fit",
        },
        evidence_refs=[node_evidence(0, 0)],
        skill_patch_proposals=[{"target": "generic-review", "diff": "+ verify non-zero feature activation"}],
    )
    assert receipt["gpu_launch_granted"] is False
    assert receipt["budget_mutated"] is False
    assert receipt["skills_mutated"] is False
    assert receipt["nominated_next_step"]["authority"] == "advisory_nomination_only"
    assert skill_file.read_bytes() == original_skill_bytes

    current_view = project_cpu_panel_receipts(run_dir)
    assert len(current_view) == 1
    assert current_view[0]["status"] == "CURRENT"
    assert current_view[0]["nomination_usable"] is True

    # Advancing the run generation or revoking cited evidence automatically marks the panel receipt STALE!
    revoke_evidence(store, node_evidence(0, 0), "feature activation bug confirmed")
    stale_view = project_cpu_panel_receipts(run_dir)
    assert stale_view[0]["status"] == "STALE"
    assert stale_view[0]["stale"] is True
    assert stale_view[0]["nomination_usable"] is False
    assert skill_file.read_bytes() == original_skill_bytes
