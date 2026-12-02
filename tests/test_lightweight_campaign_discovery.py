import hashlib
import hmac
import json
import sys

import pytest
from typer.testing import CliRunner

from looplab.cli import app
from looplab.harness.attempt_import import ingest_attempt
from looplab.harness.external_attempts import ExternalAttemptRefusal, wrap_command
from looplab.harness.external_attempts import _digest


def test_wrap_ingest_status_compare_without_native_task(tmp_path):
    root = tmp_path / "campaign"
    wrap_command(name="fit", run_root=root, idempotency_key="fit-key",
                 argv=[sys.executable, "-c", "print('fit completed')"])
    artifact = tmp_path / "artifact"
    artifact.write_bytes(b"score")
    manifest = tmp_path / "manifest.json"
    payload = {"version": 1, "attempt_id": "score", "name": "score",
               "idempotency_key": "score-key", "exit_code": 0,
               "artifacts": [{"path": artifact.name,
                              "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}]}
    manifest.write_text(json.dumps(payload))
    assert ingest_attempt(manifest, root, apply=True)["trust"] == "artifact_verified"
    payload["metrics"] = {"recall": 0.9}
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ExternalAttemptRefusal, match="another manifest"):
        ingest_attempt(manifest, root, apply=True)
    runner = CliRunner()
    for selector, value in (("--name", "fit"), ("--idempotency-key", "score-key")):
        result = runner.invoke(app, ["status", "--run-root", str(root), selector, value])
        assert result.exit_code == 0, result.output
        assert len(result.stdout.encode()) <= 4096
        row, = json.loads(result.stdout)["attempts"]
        assert row["execution"] == "succeeded"
        assert all(row[key] for key in ("lease", "artifacts", "science", "publication", "next_safe_action"))
        assert row["artifacts_durable"] is False
    paths = [*root.glob("*/attempts/*.json"), *root.glob("imported-attempts/*.json")]
    compare = runner.invoke(app, ["compare", *map(str, paths)])
    assert compare.exit_code == 0 and len(json.loads(compare.stdout)["attempts"]) == 2
    assert not (root / "task.snapshot.json").exists()


def test_positive_status_evidence_requires_a_signature(tmp_path, monkeypatch):
    root = tmp_path / "campaign"
    root.mkdir()
    (tmp_path / "score").write_bytes(b"score")
    digest = hashlib.sha256(b"score").hexdigest()
    evidence = {"gate_verdict": "PASS", "artifacts_durable": True, "publication_verified": True}
    payload = {"version": 1, "attempt_id": "score", "exit_code": 0, "evidence": evidence,
               "artifacts": [{"path": "score", "sha256": digest}]}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ExternalAttemptRefusal, match="signed status evidence"):
        ingest_attempt(manifest, root, apply=True)
    monkeypatch.setenv("LOOPLAB_INGEST_EVALUATOR_KEY", "fixture-key")
    signed = {**payload, "artifacts": {"score": digest}, "metrics": {}, "gpu_hours": None,
              "status": "succeeded", "mode": "imported", "trust": "artifact_verified"}
    payload["evaluator_signature"] = hmac.digest(b"fixture-key", _digest(signed).encode(), "sha256").hex()
    manifest.write_text(json.dumps(payload))
    row = ingest_attempt(manifest, root, apply=True)
    assert row["trust"] == "evaluator_verified"
    assert all(row[field] == value for field, value in evidence.items())
