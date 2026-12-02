"""CPU acceptance tests for immutable binaries, evaluator epochs and repo-task ASHA."""
from __future__ import annotations

import errno
import hashlib
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from looplab.adapters.repo_task import RepoTask
from looplab.adapters.tasks import validate_task
from looplab.core.binary_cas import BinaryCAS, BinaryCasIntegrityError
from looplab.engine.asha_monitor import extract_resource_curve, latest_intermediate_sample
from looplab.harness.protocol_epochs import (
    ProtocolEpochError,
    ProtocolEpochLedger,
    UnbridgedProtocolEpochError,
)

_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH


def test_binary_cas_deduplicates_concurrent_ingests_and_projects_read_only(tmp_path):
    source = tmp_path / "engine.exe"
    other_source = tmp_path / "engine.bin"
    content = b"binary artifact\x00" * 150_000
    source.write_bytes(content)
    other_source.write_bytes(content)
    cas = BinaryCAS(tmp_path)
    expected = hashlib.sha256(content).hexdigest()

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(cas.put_file, [source, other_source] * 4))

    blob = tmp_path / "cas" / "sha256" / expected[:2] / expected
    assert {(digest, path) for digest, path, _ in results} == {(expected, blob)}
    assert sum(deduplicated for _, _, deduplicated in results) == len(results) - 1
    assert list(cas.path.rglob("*")) == [blob.parent, blob]

    # A mutable build output never aliases the store.
    source.write_bytes(b"next build")
    projection = cas.materialize(expected, tmp_path / "node-1" / "engine.exe")
    assert projection.samefile(blob)
    assert projection.read_bytes() == content
    assert not projection.stat().st_mode & _WRITE_BITS
    assert not blob.stat().st_mode & _WRITE_BITS


def test_binary_cas_copy_fallback_is_read_only(tmp_path, monkeypatch):
    source = tmp_path / "weights.onnx"
    source.write_bytes(b"weights")
    cas = BinaryCAS(tmp_path)
    sha, blob, _ = cas.put_file(source)

    def cross_volume_link(*_):
        raise OSError(errno.EXDEV, "different volume")

    monkeypatch.setattr(os, "link", cross_volume_link)
    dest = cas.materialize(sha, tmp_path / "other-volume" / "weights.onnx")
    assert dest.read_bytes() == b"weights"
    assert not dest.samefile(blob)
    assert not dest.stat().st_mode & _WRITE_BITS
    with pytest.raises(OSError):
        cas.materialize(sha, dest)
    assert list(dest.parent.iterdir()) == [dest]


def test_binary_cas_rejects_mutated_blob_before_projection_or_deduplication(tmp_path):
    source = tmp_path / "engine.dll"
    source.write_bytes(b"original")
    cas = BinaryCAS(tmp_path)
    sha, blob, _ = cas.put_file(source)
    projection = cas.materialize(sha, tmp_path / "first" / "engine.dll")
    projection.chmod(0o644)
    projection.write_bytes(b"corrupt!")
    projection.chmod(0o444)

    dest = tmp_path / "next" / "engine.dll"
    with pytest.raises(BinaryCasIntegrityError, match="SHA256 mismatch"):
        cas.materialize(sha, dest)
    with pytest.raises(BinaryCasIntegrityError, match="SHA256 mismatch"):
        cas.put_file(source)
    assert not dest.exists()
    assert blob.read_bytes() == b"corrupt!"


@pytest.mark.parametrize(("digest", "error"), [
    ("a" * 64, "missing or unreadable"),
    ("../escape", "64-hex"),
])
def test_binary_cas_refuses_missing_or_invalid_digest(tmp_path, digest, error):
    cas = BinaryCAS(tmp_path)
    with pytest.raises(BinaryCasIntegrityError, match=error):
        cas.materialize(digest, tmp_path / "node" / "engine.so")
    assert not (tmp_path / "node").exists()


def test_new_binary_epoch_requires_a_same_arm_re_evaluation(tmp_path):
    cas = BinaryCAS(tmp_path)
    ledger = ProtocolEpochLedger(tmp_path, "continuous-run")

    def build_and_register(offset: int) -> tuple[str, int]:
        source = tmp_path / "simulator.bin"
        source.write_text(f"import sys\nprint(int(sys.argv[1]) + {offset})\n", encoding="utf-8")
        digest, _, _ = cas.put_file(source)
        return digest, ledger.register_binary(digest)

    def score(digest: str, attempt: str, strength: int) -> float:
        executable = cas.materialize(digest, tmp_path / attempt / "simulator.bin")
        return float(subprocess.check_output([sys.executable, executable, str(strength)]))

    original, old_epoch = build_and_register(0)
    ledger.record_calibration(old_epoch, "anchor", score(original, "old-anchor", 10))
    incumbent = score(original, "incumbent", 12)
    changed, new_epoch = build_and_register(100)
    assert (old_epoch, new_epoch) == (1, 2)
    assert ledger.register_binary(changed) == new_epoch
    candidate = score(changed, "candidate", 11)
    assert candidate > incumbent

    reopened = ProtocolEpochLedger(tmp_path, "continuous-run")
    with pytest.raises(UnbridgedProtocolEpochError, match="Re-evaluate the same anchor or stock"):
        reopened.compare_across_epochs(new_epoch, candidate, old_epoch, incumbent)
    reopened.record_calibration(new_epoch, "stock", score(changed, "new-stock", 9))
    with pytest.raises(UnbridgedProtocolEpochError):
        reopened.assert_epoch_comparable(new_epoch, old_epoch)
    assert reopened.compare_across_epochs(new_epoch, candidate, new_epoch, candidate + 2) == -2

    reopened.record_calibration(new_epoch, "anchor", score(changed, "new-anchor", 10))
    ledger.assert_epoch_comparable(new_epoch, old_epoch)
    assert ledger.compare_across_epochs(new_epoch, candidate, old_epoch, incumbent) == -1
    assert ledger.compare_across_epochs(new_epoch, candidate + 3, old_epoch, incumbent) == 2

    # Reverting binary bytes creates an epoch with its own measurement requirement.
    assert ledger.register_binary(original) == 3
    with pytest.raises(UnbridgedProtocolEpochError):
        ledger.assert_epoch_comparable(3, old_epoch)


def test_stock_can_bridge_and_calibration_is_idempotent(tmp_path):
    ledger = ProtocolEpochLedger(tmp_path, "run")
    old_epoch = ledger.register_binary("a" * 64)
    new_epoch = ledger.register_binary("b" * 64)
    for epoch, score in ((old_epoch, 5), (new_epoch, 0)):
        ledger.record_calibration(epoch, "stock", score)
        ledger.record_calibration(epoch, "stock", score)
    assert ledger.compare_across_epochs(new_epoch, 2, old_epoch, 6) == 1
    with pytest.raises(ProtocolEpochError, match="already recorded"):
        ledger.record_calibration(new_epoch, "stock", 1)
    with pytest.raises(ProtocolEpochError, match="finite number"):
        ledger.record_calibration(new_epoch, "anchor", float("nan"))
    with pytest.raises(ProtocolEpochError, match="Unknown protocol_epoch"):
        ledger.assert_epoch_comparable(new_epoch, 42)


def test_epoch_ledger_refuses_other_runs_and_corrupt_persistence(tmp_path):
    ledger = ProtocolEpochLedger(tmp_path, "run")
    ledger.register_binary("a" * 64)
    with pytest.raises(ProtocolEpochError, match="belongs to run"):
        ProtocolEpochLedger(tmp_path, "other").register_binary("b" * 64)
    ledger.path.write_bytes(b'{"version":1,"run_id":"run","epochs":[')
    with pytest.raises(ProtocolEpochError, match="Restore it"):
        ledger.register_binary("b" * 64)
    assert ledger.path.read_bytes().endswith(b"[")


def test_repo_task_resource_key_reaches_asha_on_load_and_reload(tmp_path):
    task = validate_task({
        "repo": str(tmp_path),
        "cmd": {"command": ["python", "-c", "pass"],
                "metric": {"reader": "stdout_json", "key": "score"}},
        "resource_key": "max_steps",
    })
    log = '{"score":0.2,"max_steps":4}\n{"score":0.4,"max_steps":8}'
    for loaded in (task, validate_task(task.model_dump(), existing_run=True)):
        assert isinstance(loaded, RepoTask)
        assert loaded.resource_key == "max_steps"
        metric = loaded.eval_spec()["metric"]
        sample = latest_intermediate_sample(log, tmp_path, metric)
        assert (sample.resource_key, sample.resource, sample.value) == ("max_steps", 8, 0.4)
        assert extract_resource_curve(log, metric) == [[4.0, 0.2], [8.0, 0.4]]


def test_repo_task_preserves_legacy_nested_and_unset_resource_keys(tmp_path):
    task = RepoTask(editable_path=str(tmp_path), eval={"command": ["python", "-c", "pass"]})
    assert "resource_key" not in task.model_dump()
    assert "resource_key" not in task.eval_spec()["metric"]
    assert extract_resource_curve('{"metric":0.2,"step":4}', task.eval_spec()["metric"]) is None

    snapshot = task.model_dump()
    snapshot["eval"]["metric"]["resource_key"] = "step"
    legacy = validate_task(snapshot, existing_run=True)
    assert legacy.model_dump() == snapshot
    assert extract_resource_curve('{"metric":0.2,"step":4}', legacy.eval_spec()["metric"]) == [[4.0, 0.2]]


@pytest.mark.parametrize(("key", "metric", "error"), [
    (" ", {"key": "score"}, "non-blank"),
    ("score", {"key": "score"}, "differ"),
    ("step", {"resource_key": "epoch"}, "conflicts"),
    ("step", {"kind": "stdout_regex", "pattern": "(.*)"}, "requires a stdout_json"),
])
def test_repo_task_rejects_unusable_new_resource_declarations(tmp_path, key, metric, error):
    with pytest.raises(ValidationError, match=error):
        RepoTask(editable_path=str(tmp_path), resource_key=key,
                 eval={"command": ["python", "-c", "pass"], "metric": metric})
