"""Acceptance tests for Bug Registry stage locks and Kill-List pre-lease admission (OPEN-86-13)."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from looplab.core.admission_registry import (
    AdmissionRefusal,
    bind_bug_fix,
    check_pre_lease_admission,
    hypothesis_factor_fingerprint,
    register_killed_hypothesis,
    validate_admission_registry,
)
from looplab.harness.external_attempts import wrap_command


def test_open_critical_bug_blocks_target_stage_before_lease_and_bound_fix_reopens_it(
        tmp_path, monkeypatch):
    registry = validate_admission_registry({
        "version": 1,
        "bugs": [{
            "bug_id": "BUG-STAGE-01",
            "severity": "critical",
            "status": "open",
            "affected_stages": ["fit"],
            "summary": "Distributed gradient accumulation scaling defect on fit stage",
        }],
        "kill_list": [],
    })
    lease_calls = []
    spawn_calls = []

    def forbid_lease(_path):
        lease_calls.append(1)
        raise AssertionError("GPU allocator should not be touched while fit stage is locked")

    monkeypatch.setattr(
        "looplab.harness.external_attempts.run_argv",
        lambda *args, **kwargs: spawn_calls.append(args) or (0, "ok", "", False),
    )

    # Safe CPU preparation stage is unaffected by a fit-only critical bug.
    cpu_receipt = wrap_command(
        name="cpu-prep",
        argv=[sys.executable, "-c", "print('prep')"],
        run_root=tmp_path / "runs",
        gpus="auto:0",
        cwd=tmp_path,
        admission_registry=registry,
        stage="prepare",
    )
    assert cpu_receipt["status"] == "succeeded"
    assert len(spawn_calls) == 1

    # Target GPU fit stage is refused BEFORE any GPU lease acquisition or spawn.
    with pytest.raises(AdmissionRefusal, match="BUG-STAGE-01") as exc_info:
        wrap_command(
            name="blocked-fit",
            argv=[sys.executable, "-c", "print('fit')"],
            run_root=tmp_path / "runs",
            gpus="auto:1",
            cwd=tmp_path,
            admission_registry=registry,
            stage="fit",
            allocator_factory=forbid_lease,
        )
    assert exc_info.value.code == "stage_blocked_by_bug"
    assert lease_calls == []
    assert len(spawn_calls) == 1

    # Attempting to close a critical bug without a verified test is rejected fail-closed.
    with pytest.raises(AdmissionRefusal, match="fix_commit and verification_test"):
        bind_bug_fix(registry, "BUG-STAGE-01", fix_commit="abc1234", verification_test="")

    # Binding both fix commit and verification test reopens the stage and preserves history.
    fixed_registry = bind_bug_fix(
        registry,
        "BUG-STAGE-01",
        fix_commit="9f8e7d6c5b4a",
        verification_test="tests/test_grad_accum.py::test_scaling",
        fixed_at=1700000000.0,
    )
    assert len(fixed_registry["bugs"][0]["history"]) == 2
    assert fixed_registry["bugs"][0]["status"] == "fixed"

    class FakeLease:
        cuda_visible_devices = "GPU-fake-0"
        physical_ids = ["GPU-fake-0"]

        def release(self):
            lease_calls.append("released")

    class FakeAllocator:
        def acquire(self, **kwargs):
            lease_calls.append("acquired")
            return FakeLease()

        def cancel_pending(self):
            pass

    monkeypatch.setattr("looplab.runtime.sandbox.process_ownership_alive", lambda _: False)
    reopened = wrap_command(
        name="reopened-fit",
        argv=[sys.executable, "-c", "print('fit')"],
        run_root=tmp_path / "runs",
        gpus="auto:1",
        cwd=tmp_path,
        admission_registry=fixed_registry,
        stage="fit",
        allocator_factory=lambda _: FakeAllocator(),
    )
    assert reopened["status"] == "succeeded"
    assert lease_calls == ["acquired", "released"]


def test_renamed_killed_hypothesis_is_blocked_unless_explicit_new_factor_or_override_is_recorded(
        tmp_path):
    base_registry = validate_admission_registry({"version": 1, "bugs": [], "kill_list": []})
    registry = register_killed_hypothesis(
        base_registry,
        kill_id="KILL-017",
        title="Cosine warmup temperature annealing v1",
        factors={
            "title": "Cosine warmup temperature annealing v1",
            "architecture": "transformer-base",
            "loss": "sampled_softmax",
            "temperature": 0.07,
            "features": ["item_id", "timestamp"],
        },
        reason="Regressed tail cohort in paired evaluation",
        evidence_refs=["run-01:node:4:0"],
    )
    audit_log = tmp_path / "admission_audit.jsonl"

    # Renaming title/description/notes while keeping identical scientific factors keeps the same fingerprint.
    renamed_factors = {
        "title": "Brand-New Adaptive Contrastive Schedule",
        "description": "Reworded prose that changes zero scientific coordinates",
        "architecture": "transformer-base",
        "loss": "sampled_softmax",
        "temperature": 0.07,
        "features": ["timestamp", "item_id"],
    }
    assert (hypothesis_factor_fingerprint(renamed_factors)
            == registry["kill_list"][0]["factor_fingerprint"])

    with pytest.raises(AdmissionRefusal, match="KILL-017") as refused:
        check_pre_lease_admission(
            registry,
            stage="fit",
            factors=renamed_factors,
            audit_log=audit_log,
        )
    assert refused.value.code == "hypothesis_killed"

    # Supplying cosmetic or identical "new_factors" does not bypass the Kill-List.
    with pytest.raises(AdmissionRefusal, match="KILL-017"):
        check_pre_lease_admission(
            registry,
            stage="fit",
            factors=renamed_factors,
            new_factors={"title": "Still the same factors", "temperature": 0.07},
            audit_log=audit_log,
        )

    # Technical retry of an infrastructure fault does not demand a fake scientific factor.
    retry_receipt = check_pre_lease_admission(
        registry,
        stage="fit",
        factors=renamed_factors,
        technical_retry=True,
        audit_log=audit_log,
    )
    assert retry_receipt["admitted"] is True
    assert retry_receipt["reopened_by"] == "technical_retry"

    # Explicit differentiating scientific factor reopens exploration cleanly.
    diff_receipt = check_pre_lease_admission(
        registry,
        stage="fit",
        factors=renamed_factors,
        new_factors={"hard_negative_ debiasing": True},
        audit_log=audit_log,
    )
    assert diff_receipt["admitted"] is True
    assert diff_receipt["reopened_by"] == "new_factor"

    # Audited operator override also permits controlled re-evaluation and writes a durable audit trail.
    override_receipt = check_pre_lease_admission(
        registry,
        stage="fit",
        factors=renamed_factors,
        operator_override={
            "override_id": "OVR-2026-01",
            "approved_by": "research-director",
            "reason": "Re-test after upstream tokenizer repair",
        },
        audit_log=audit_log,
    )
    assert override_receipt["admitted"] is True
    assert override_receipt["reopened_by"] == "operator_override"

    rows = [json.loads(line) for line in audit_log.read_text(encoding="utf-8").splitlines()]
    assert [row["admitted"] for row in rows] == [False, False, True, True, True]
    assert rows[-1]["override_id"] == "OVR-2026-01"


def test_factor_fingerprints_preserve_large_int_precision():
    assert hypothesis_factor_fingerprint({"seed": 2 ** 60}) != hypothesis_factor_fingerprint(
        {"seed": 2 ** 60 + 1})
    assert hypothesis_factor_fingerprint({"small": 1}) == hypothesis_factor_fingerprint({"small": 1.0})


def test_factor_fingerprint_is_stable_across_python_hash_seeds():
    code = ("from looplab.core.admission_registry import hypothesis_factor_fingerprint; "
            "print(hypothesis_factor_fingerprint({'x': {('alpha', 1), ('beta', 2), ('gamma', 3)}}))")
    outputs = []
    for seed in ("1", "2", "3", "4"):
        result = subprocess.run(
            [sys.executable, "-c", code], env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True, text=True, check=True,
        )
        outputs.append(result.stdout.strip())
    assert len(set(outputs)) == 1
