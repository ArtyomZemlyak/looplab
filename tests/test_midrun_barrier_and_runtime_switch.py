import hashlib
import sys

import pytest

from looplab.core.gate_contract import canonical_digest
from looplab.harness.checkpoints import respond_external_checkpoint
from looplab.harness.external_attempts import wrap_command
from looplab.harness.midrun_switch import decide_midrun, launch_continuation
from looplab.harness.status_projection import discover_attempts


def _checkpoint():
    return {"version": 1, "attempt_id": "original", "incarnation": "current",
            "arm_id": "arm", "step": 5750, "rank_metrics": {"0": {"loss": 1.0}}}


def test_barrier_replay_stale_incarnation_and_missing_rank(tmp_path):
    checkpoint = _checkpoint()
    request = {**checkpoint, "verdict": "continue"}
    store = tmp_path / "decisions"
    first = decide_midrun(store, checkpoint, request, workspace=tmp_path)
    assert first == decide_midrun(store, checkpoint, request, workspace=tmp_path)
    with pytest.raises(ValueError, match="subject mismatch"):
        decide_midrun(store, checkpoint, {**request, "incarnation": "old"}, workspace=tmp_path)
    with pytest.raises(ValueError, match="rank metrics"):
        decide_midrun(store, checkpoint, request, workspace=tmp_path, expected_ranks=2)
    with pytest.raises(ValueError, match="nonfinite"):
        decide_midrun(store, {**checkpoint, "rank_metrics": {"0": {"loss": float("nan")}}},
                      request, workspace=tmp_path)


def test_switch_requires_restore_allowlist_and_settled_tree_and_resumes_once(tmp_path):
    root = tmp_path / "campaign"
    old = wrap_command(name="fit", run_root=root, arm_id="arm",
                       argv=[sys.executable, "-c", "pass"])
    receipt, = discover_attempts(root, name="fit")
    file = tmp_path / "fullstate.pt"
    file.write_bytes(b"checkpoint")
    digest = hashlib.sha256(file.read_bytes()).hexdigest()
    subject = {key: old[key] for key in ("attempt_id", "incarnation", "arm_id")}
    subject["step"] = 5750
    checkpoint = {**_checkpoint(), **subject, "fullstate": {"path": file.name, "sha256": digest}}
    changes = {"kernel": "fast"}
    argv = [sys.executable, "-c", "raise SystemExit(1)"]
    restore = {**subject, "status": "passed", "cuda_visible_devices": "",
               "fullstate_sha256": digest, "changes_sha256": canonical_digest(changes),
               "argv_sha256": canonical_digest(argv)}
    request = {**subject, "verdict": "switch_runtime", "changes": changes, "restore": restore}
    store = tmp_path / "decisions"
    verification = {"engineering_fields": frozenset({"kernel"}), "workspace": tmp_path,
                    "verify_restore": lambda row: row == restore}
    with pytest.raises(ValueError, match="CPU restore"):
        respond_external_checkpoint(receipt, store, checkpoint, {**request, "restore": None},
                                    **verification)
    with pytest.raises(ValueError, match="non-engineering"):
        respond_external_checkpoint(receipt, store, checkpoint, {**request, "changes": {"seed": 1}},
                                    **verification)
    with pytest.raises(ValueError, match="tree exit"):
        decide_midrun(store, checkpoint, request, old_tree_exited=lambda: False, **verification)
    verdict = respond_external_checkpoint(receipt, store, checkpoint, request, **verification)
    assert verdict["resume_step"] == 5751
    def prepare_argv(row):
        assert row["resume_step"] == 5751
        return argv

    with pytest.raises(ValueError, match="continuation argv differs"):
        launch_continuation(store, verdict, workspace=tmp_path, name="fit", run_root=root,
                            prepare_argv=lambda _: ["different"])

    for replayed in (False, True):
        resumed = launch_continuation(
            store, verdict, workspace=tmp_path, name="fit", run_root=root,
            prepare_argv=prepare_argv,
        )
        assert resumed["status"] == "failed"
        assert resumed["arm_id"] == old["arm_id"]
        assert resumed["resumes_attempt_id"] == old["attempt_id"]
        assert resumed["replayed"] is replayed
        assert file.read_bytes() == b"checkpoint"
