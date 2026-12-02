import hashlib

import pytest

from looplab.harness.stage_dag import run_stage_dag


def _manifest():
    def stage(name, *needs):
        return {"id": name, "argv": ["example"], "needs": list(needs), "outputs": [name]}

    return {"version": 1, "inputs": {"dataset_schema": "v1", "dataset_cutoff": "2026-01",
                                     "checkpoint": None},
            "stages": [stage("cache"), stage("canary", "cache"),
                       stage("arm-a", "canary"), stage("arm-b", "canary"),
                       stage("fit", "arm-a", "arm-b"), stage("test-a", "fit"),
                       stage("test-b", "fit")]}


def test_fork_join_dag_resumes_only_missing_branch_without_repeating_completed_sibling(tmp_path):
    manifest = _manifest()
    calls = []

    def runner(name, cwd, **options):
        calls.append(name)
        if name == "arm-b" and calls.count(name) == 1:
            return {"status": "failed", "exit_code": 1}
        (cwd / name).write_text(name)
        return {"status": "succeeded", "exit_code": 0}

    first = run_stage_dag(manifest, tmp_path, tmp_path / "journal", runner=runner)
    assert first["fit"]["status"] == "blocked"
    second = run_stage_dag(manifest, tmp_path, tmp_path / "journal", runner=runner)
    assert second["arm-a"]["reused"] and not second["arm-b"]["reused"]
    assert calls.count("arm-a") == 1 and calls.count("arm-b") == 2
    assert second["test-a"]["status"] == second["test-b"]["status"] == "succeeded"


def test_changed_dataset_schema_cutoff_or_checkpoint_invalidates_consumers_before_gpu_lease(
        tmp_path):
    manifest = _manifest()
    calls = []
    journal = tmp_path / "journal"

    def runner(name, cwd, **options):
        calls.append(name)
        (cwd / name).write_text(name)
        return {"status": "succeeded", "exit_code": 0}

    run_stage_dag(manifest, tmp_path, journal, runner=runner)
    for key in ("dataset_schema", "dataset_cutoff"):
        manifest["inputs"][key] += "-new"
        calls.clear()
        second = run_stage_dag(manifest, tmp_path, journal, runner=runner)
        assert calls[0:2] == ["cache", "canary"]
        assert not second["fit"]["reused"]

    (tmp_path / "checkpoint").write_text("new")
    manifest["inputs"]["checkpoint"] = {"path": "checkpoint", "sha256": "0" * 64}
    calls.clear()
    with pytest.raises(ValueError, match="SHA256"):
        run_stage_dag(manifest, tmp_path, journal, runner=runner)
    assert calls == []
    manifest["inputs"]["checkpoint"]["sha256"] = hashlib.sha256(b"new").hexdigest()
    assert not run_stage_dag(manifest, tmp_path, journal, runner=runner)["fit"]["reused"]


def test_success_without_republishing_outputs_cannot_claim_old_bytes(tmp_path):
    manifest = _manifest()
    journal = tmp_path / "journal"

    def runner(name, cwd, **options):
        (cwd / name).write_text(name)
        return {"status": "succeeded", "exit_code": 0}

    assert run_stage_dag(manifest, tmp_path, journal, runner=runner)["fit"]["status"] == "succeeded"
    manifest["inputs"]["dataset_cutoff"] = "new"
    result = run_stage_dag(manifest, tmp_path, journal, runner=lambda **kwargs: {
        "status": "succeeded", "exit_code": 0})
    assert result["cache"]["status"] == "failed"
    assert result["fit"]["status"] == "blocked"


def test_unknown_outcome_preserves_the_original_invocation_key(tmp_path):
    manifest = _manifest()
    journal = tmp_path / "journal"
    keys = []

    def lost_reply(name, idempotency_key, **kwargs):
        keys.append(idempotency_key)
        return {"status": "outcome_unknown", "exit_code": None}

    for _ in range(2):
        result = run_stage_dag(manifest, tmp_path, journal, runner=lost_reply)
        assert result["cache"]["status"] == "outcome_unknown"
        assert result["canary"]["status"] == "blocked"
    assert len(keys) == 2 and keys[0] == keys[1]


def test_stage_dag_forwards_admission_binding_and_rechecks_registry_after_gpu_lease_wait(tmp_path):
    import json
    import sys

    reg_path = tmp_path / "admission_registry.json"
    reg_path.write_text(
        json.dumps({"version": 1, "bugs": [], "kill_list": []}),
        encoding="utf-8",
    )
    marker = tmp_path / "should_never_run.txt"
    manifest = {
        "version": 1,
        "inputs": {"dataset_schema": "v1", "dataset_cutoff": "2026-01", "checkpoint": None},
        "stages": [{
            "id": "fit",
            "role": "fit",
            "gpus": "auto:1",
            "profile": "gpu-smoke",
            "hypothesis": {"factors": {"backbone": "seq-v1", "loss": "ce"}},
            "argv": [
                sys.executable,
                "-c",
                f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran'); pathlib.Path('fit.out').write_text('ok')",
            ],
            "needs": [],
            "outputs": ["fit.out"],
        }],
    }

    class _LateLease:
        physical_ids = ["GPU-dag-0"]
        cuda_visible_devices = ""
        released = False

        def release(self):
            self.released = True

    lease_obj = _LateLease()
    acquire_attempts = []

    class _MutatingRegistryAllocator:
        inventory = ["GPU-dag-0"]

        def __init__(self, _root):
            pass

        def acquire(self, **_req):
            acquire_attempts.append(1)
            if len(acquire_attempts) == 1:
                # While waiting in the GPU queue, an open critical bug on `fit` is recorded!
                reg_path.write_text(
                    json.dumps({
                        "version": 1,
                        "bugs": [{
                            "bug_id": "BUG-RACE-01",
                            "severity": "critical",
                            "status": "open",
                            "affected_stages": ["fit"],
                            "summary": "critical metric bug discovered during GPU queue wait",
                        }],
                        "kill_list": [],
                    }),
                    encoding="utf-8",
                )
                return None
            return lease_obj

        def cancel_pending(self):
            pass

    from looplab.harness.external_attempts import wrap_command

    def _wrapped_runner(**kwargs):
        return wrap_command(
            allocator_factory=_MutatingRegistryAllocator,
            gpu_sampler=False,
            **kwargs,
        )

    out = run_stage_dag(
        manifest,
        tmp_path,
        tmp_path / "journal",
        runner=_wrapped_runner,
        admission_registry=reg_path,
    )
    assert out["fit"]["status"] == "blocked_by_admission"
    assert out["fit"]["code"] == "stage_blocked_by_bug"
    assert marker.exists() is False
    assert lease_obj.released is True
