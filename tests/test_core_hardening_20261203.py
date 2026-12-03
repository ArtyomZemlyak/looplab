"""Regression cases for MFIX-04 storage publication and core validation."""
import errno
import hashlib
import os

import pytest

from looplab.core import atomicio, binary_cas, lockbox
from looplab.core.admission_registry import (
    AdmissionRefusal,
    bind_bug_fix,
    check_pre_lease_admission,
    hypothesis_factor_fingerprint,
)
from looplab.core.artifact_manifest import DirectoryManifest, verify_file
from looplab.core.attempt_identity import resolved_launch
from looplab.core.effective_config import capture
from looplab.core.gate_contract import canonical_digest, evaluate_gate_contract


@pytest.mark.parametrize("writer", [atomicio.atomic_write_bytes, atomicio.strict_atomic_write_bytes])
def test_atomic_fdopen_failure_closes_descriptor(tmp_path, monkeypatch, writer):
    target = tmp_path / "output"
    target.write_bytes(b"old")
    descriptors = []

    def fail(fd, mode):
        descriptors.append(fd)
        raise OSError("fdopen failed")

    monkeypatch.setattr(os, "fdopen", fail)
    with pytest.raises(OSError, match="fdopen failed"):
        writer(target, b"new")
    with pytest.raises(OSError) as exc:
        os.fstat(descriptors[0])
    assert exc.value.errno == errno.EBADF
    assert target.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.skipif(os.name == "nt", reason="replacing an open file requires delete sharing")
@pytest.mark.parametrize("writer,sync", [(atomicio.atomic_write_bytes, "best_effort_fsync"),
                                         (atomicio.strict_atomic_write_bytes, "strict_fsync")])
def test_atomic_write_refuses_replaced_staging_file(tmp_path, monkeypatch, writer, sync):
    output = tmp_path / "output"
    output.write_bytes(b"old")

    def replace_staging(fd):
        temp, = tmp_path.glob(".output.*.tmp")
        temp.unlink()
        temp.write_bytes(b"unverified")

    monkeypatch.setattr(atomicio, sync, replace_staging)
    with pytest.raises(OSError, match="staging file was replaced"):
        writer(output, b"new")
    assert output.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [output]


def _directory_symlink(path, target):
    try:
        path.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("symlink creation requires Windows Developer Mode or privilege")
        raise


@pytest.mark.parametrize("component", ["cas", "sha256", "shard"])
def test_cas_refuses_linked_storage_component(tmp_path, component):
    root, outside = tmp_path / "store", tmp_path / "outside"
    outside.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"artifact")
    digest = hashlib.sha256(b"artifact").hexdigest()
    cas = binary_cas.BinaryCAS(root)
    directory = {"cas": cas.path.parent, "sha256": cas.path, "shard": cas.path / digest[:2]}[component]
    directory.parent.mkdir(parents=True)
    _directory_symlink(directory, outside)
    with pytest.raises(binary_cas.BinaryCasIntegrityError, match="real directory"):
        cas.put_file(source)
    with pytest.raises(binary_cas.BinaryCasIntegrityError, match="real directory"):
        cas.materialize(digest, tmp_path / "projection")
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="Windows projects via private copy")
def test_cas_checks_linked_inode_before_publish(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"original")
    cas = binary_cas.BinaryCAS(tmp_path)
    digest, blob, _ = cas.put_file(source)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"tampered")
    replacement.chmod(0o444)
    link = os.link

    def swap_then_link(src, dst):
        os.replace(replacement, blob)
        link(src, dst)

    monkeypatch.setattr(os, "link", swap_then_link)
    projection = tmp_path / "projection"
    with pytest.raises(binary_cas.BinaryCasIntegrityError, match="SHA256 mismatch"):
        cas.materialize(digest, projection)
    assert not projection.exists()
    assert not list(tmp_path.rglob(".cas-*.tmp"))
    assert blob.stat().st_mode & 0o222 == 0


def test_directory_manifest_binds_nested_empty_leaves(tmp_path):
    (tmp_path / "é" / "empty").mkdir(parents=True)
    (tmp_path / "weights").write_bytes(b"weights")
    sealed = DirectoryManifest.capture(tmp_path)
    assert sealed.empty_directories == ("é/empty",)
    assert sealed.shard_count == 1
    sealed.verify(tmp_path)
    (tmp_path / "é" / "empty").rmdir()
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        sealed.verify(tmp_path)


def test_directory_manifest_refuses_directory_links(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _directory_symlink(root / "loop", root)
    with pytest.raises(ValueError, match="symlinks"):
        DirectoryManifest.capture(root)


def test_empty_root_refusal_and_legacy_file_only_digest(tmp_path):
    with pytest.raises(ValueError, match="at least one file"):
        DirectoryManifest.capture(tmp_path)
    (tmp_path / "é").write_bytes(b"x")
    manifest = DirectoryManifest.capture(tmp_path)
    assert manifest.root_sha256 == canonical_digest(manifest.files)


@pytest.mark.parametrize("name", ["../outside", r"..\outside", r"C:relative", r"C:\outside", "weights.pt:stream"])
def test_artifact_paths_refuse_cross_platform_escape(tmp_path, name):
    with pytest.raises(ValueError, match="invalid artifact path"):
        verify_file(tmp_path, {"path": name, "sha256": "a" * 64})


def test_launch_config_aliases_bind_one_canonical_name(tmp_path):
    (tmp_path / "nested").mkdir()
    config = tmp_path / "параметры.json"
    config.write_text("{}", encoding="utf-8")
    sha = hashlib.sha256(b"{}").hexdigest()
    launch = resolved_launch(argv=["python", "--config", "nested/../параметры.json"],
                             cwd=tmp_path, env={}, data_slice={},
                             config_files=[{"path": "./параметры.json", "sha256": sha}])
    assert launch["config_files"] == [{"path": config.name, "sha256": sha}]


def test_stage_config_checks_stage_observation_and_ignores_invalid_env_key(tmp_path):
    (tmp_path / "stage2.log").write_text("LR: 0.02\n", encoding="utf-8")
    record = capture(tmp_path, env={42: "ignored", "LR": "0.01"}, stage_names=["stage2"],
                     declared={"stage2_lr": 0.01})
    assert record["checked"] == 0
    assert record["mismatches"][0]["effective"] == 0.02


def test_stage_logs_stay_inside_workdir(tmp_path):
    (tmp_path / "outside.log").write_text("LR: 0.02\n", encoding="utf-8")
    run = tmp_path / "node"
    run.mkdir()
    assert capture(run, stage_names=["../outside"]) is None


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_digests_fail_closed_and_gate_returns_unknown(value):
    with pytest.raises(ValueError):
        canonical_digest({"x": value})
    receipt = evaluate_gate_contract({"x": value}, {}, contrast=None, holm=None)
    assert receipt["gate_verdict"] == "UNKNOWN"
    assert receipt["contract_digest"] is None
    assert receipt["promotion_allowed"] is False
    with pytest.raises(AdmissionRefusal, match="compliant"):
        hypothesis_factor_fingerprint({"x": value})


def test_canonical_unicode_and_key_order():
    assert canonical_digest({"é": "東京", "a": 1}) == canonical_digest({"a": 1, "é": "東京"})


@pytest.mark.parametrize("factors", [{"LR": 1, " lr ": 2}, {"nested": {"LR": 1, "lr": 2}}])
def test_duplicate_normalized_factors_are_refused(factors):
    with pytest.raises(AdmissionRefusal, match="duplicate normalized"):
        hypothesis_factor_fingerprint(factors)


def test_registry_refuses_nonboolean_retry_and_invalid_fix_timestamp():
    registry = {"version": 1}
    with pytest.raises(AdmissionRefusal, match="must be a boolean"):
        check_pre_lease_admission(registry, stage="fit", technical_retry="false")
    with pytest.raises(AdmissionRefusal, match="invalid fixed_at"):
        bind_bug_fix(registry, "b", fix_commit="c", verification_test="t", fixed_at=float("nan"))


@pytest.mark.parametrize("content", [
    "null", "[]", "{}", '{"seal_version": true}', '{"disclosed": false, "claims": []}',
    '{"disclosed": false, "epoch": 1}',
])
def test_lockbox_returns_typed_refusal_for_corrupt_state(tmp_path, content):
    path = tmp_path / "state.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(lockbox.LockboxAccessDenied) as exc:
        lockbox._read_vault_record(path, state=True)
    assert exc.value.code == "vault_unavailable"


@pytest.mark.parametrize("triple,epoch", [("invalid", 1), ({"split_mode": "final_one_shot"}, True)])
def test_invalid_receipt_cannot_claim_untouched_holdout(triple, epoch):
    result = lockbox.external_split_evidence(
        "final_one_shot", receipt={"triple": triple, "status": "disclosed", "epoch": epoch})
    assert result["untouched_holdout"] is False


def test_receipt_cannot_reduce_blocking_project_validator_to_info():
    from looplab.core.gate_contract import cohort_digest

    cohort = {"query_ids": ["q"], "clusters": ["c"]}
    cohort["digest"] = cohort_digest(cohort)
    gt = canonical_digest({"cohorts": {"sample": cohort["digest"]}, "weights_digest": None})
    contract = {
        "version": 1, "contract_id": "test", "cohorts": {"sample": cohort}, "gt_digest": gt,
        "conditions": [{"id": "metric", "cohort": "sample", "min_delta": 0.1}],
        "project_validator": {"mode": "BLOCKING"},
        "validator_receipt": {"mode": "INFO", "signed_payload": {"mode": "INFO"}},
    }
    evidence = {"gt_digest": gt, "cohorts": {"sample": {
        "digest": cohort["digest"], "conditions": {"metric": {"treatment": [1], "control": [0]}}
    }}}
    receipt = evaluate_gate_contract(contract, evidence, contrast=lambda *_: {"estimate": 1}, holm=None)
    assert receipt["conditions"][0]["status"] == "pass"
    assert receipt["gate_verdict"] == "UNKNOWN"
    assert receipt["promotion_allowed"] is False


@pytest.mark.parametrize("field", ["data_slice", "resolved_config"])
def test_launch_refuses_nonfinite_identity_inputs(tmp_path, field):
    inputs = {"argv": ["python"], "cwd": tmp_path, "env": {}, "data_slice": {}, "config_files": []}
    inputs[field] = {"value": float("inf")}
    with pytest.raises(ValueError):
        resolved_launch(**inputs)


def test_cas_cleanup_unlinks_dangling_staging_symlink(tmp_path):
    with binary_cas._staged_blob(tmp_path) as stage:
        _directory_symlink(stage, tmp_path / "missing")
        assert stage.is_symlink()
    assert not os.path.lexists(stage)


def test_fullstate_reuse_requires_matching_persisted_manifest(tmp_path):
    from looplab.core.artifact_manifest import publish_fullstate

    source = tmp_path / "source"
    source.mkdir()
    payload = source / "checkpoint.pt"
    payload.write_bytes(b"fixture")
    manifest = {"version": 1, "world_size": 1, "layout": "consolidated_fullstate",
                "fullstate": {"path": payload.name, "sha256": hashlib.sha256(b"fixture").hexdigest()}}

    def inspect(_):
        return {"device": "cpu", "model": True, "ema": True, "optimizer": True,
                "scheduler": True, "sampler": True, "rng": [{"rank": 0}]}

    store = tmp_path / "store"
    receipt = publish_fullstate(source, store, manifest, inspector=inspect)
    pointer = store / "current.json"
    old = pointer.read_bytes()
    (store / receipt["generation"] / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="published checkpoint manifest SHA256 mismatch"):
        publish_fullstate(source, store, manifest, inspector=inspect)
    assert pointer.read_bytes() == old
