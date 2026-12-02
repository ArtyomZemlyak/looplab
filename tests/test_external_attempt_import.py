import hashlib
import json

import pytest

from looplab.events.eventstore import interprocess_lock
from looplab.harness.attempt_import import ingest_attempt
from looplab.harness.external_attempts import ExternalAttemptRefusal
from tests._host_fixture import directory_link


def test_repeated_ingest_is_idempotent_and_never_spawns_or_acquires_lease(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("ingest attempted to start a process or allocate GPU")

    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("looplab.engine.resources.PerDeviceGpuAllocator.acquire", forbidden)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"version": 1, "attempt_id": "arm-a", "exit_code": 0}))
    assert ingest_attempt(manifest, tmp_path)["applied"] is False
    assert not (tmp_path / "imported-attempts").exists()
    with interprocess_lock(tmp_path / "engine.lock", required=True):
        with pytest.raises(ExternalAttemptRefusal, match="live engine"):
            ingest_attempt(manifest, tmp_path, apply=True)
    assert ingest_attempt(manifest, tmp_path, apply=True)["replayed"] is False
    assert ingest_attempt(manifest, tmp_path, apply=True)["replayed"] is True


def test_missing_or_mismatched_sha_and_unknown_gpu_hours_preserve_honest_trust_tier(tmp_path):
    payload = {"version": 1, "attempt_id": "arm-a", "exit_code": 0, "trust": "evaluator_verified"}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(payload))
    row = ingest_attempt(manifest, tmp_path)
    assert (row["trust"], row["gpu_hours"]) == ("external_claimed", None)
    (tmp_path / "result").write_bytes(b"score")
    artifact = {"path": "result", "sha256": "0" * 64}
    payload["artifacts"] = [artifact]
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ExternalAttemptRefusal, match="does not match"):
        ingest_attempt(manifest, tmp_path)
    artifact["sha256"] = hashlib.sha256(b"score").hexdigest()
    manifest.write_text(json.dumps(payload))
    assert ingest_attempt(manifest, tmp_path)["trust"] == "artifact_verified"


def test_ingest_rejects_non_mapping_metrics_and_symlinked_import_dir(tmp_path, monkeypatch):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"version": 1, "attempt_id": "arm-b", "exit_code": 0,
                               "metrics": ["not-a-dict"]}))
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(ExternalAttemptRefusal, match="invalid"):
        ingest_attempt(bad, run)

    outside = tmp_path / "outside"
    outside.mkdir()
    imported_dir = run / "imported-attempts"
    directory_link(imported_dir, outside)
    good = tmp_path / "good.json"
    monkeypatch.setenv("INGEST_SECRET_TOKEN", "my-secret-val-999")
    good.write_text(json.dumps({"version": 1, "attempt_id": "arm-c", "exit_code": 0,
                                "metrics": {"note": "my-secret-val-999"}}))
    with pytest.raises(ExternalAttemptRefusal, match="symlink"):
        ingest_attempt(good, run, apply=True)
    if imported_dir.is_symlink():
        imported_dir.unlink()
    else:
        imported_dir.rmdir()
    stored = ingest_attempt(good, run, apply=True)
    assert "my-secret-val-999" not in json.dumps(stored)
