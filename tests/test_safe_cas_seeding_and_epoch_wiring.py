import stat
import subprocess

import pytest

from looplab.adapters.repo_task import RepoTask
from looplab.core.binary_cas import BinaryCAS, BinaryCasIntegrityError
from looplab.engine.workspace_seed import candidate_ignore, seed_candidate_workspace, seed_repo_tree
from looplab.harness import per_query
from looplab.harness.protocol_epochs import ProtocolEpochLedger

from test_campaign_protocol import AGENT, OWNER, _amend, _arrays, _client, _experiment, _make_run, _repo, _upload


def test_legacy_hardlink_request_copies_editable_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    original = source / "tracked"
    original.write_bytes(b"original")
    subprocess.run(["git", "init", "-q", source], check=True)
    subprocess.run(["git", "-C", source, "add", "tracked"], check=True)
    workspace = tmp_path / "workspace"
    seed_repo_tree(source, workspace, candidate_ignore(), "tracked", hardlink_readonly=True)
    candidate = workspace / "tracked"
    assert not candidate.samefile(original)
    candidate.write_bytes(b"candidate")
    assert original.read_bytes() == b"original"


def test_repotask_cas_projection_is_verified_and_isolated_even_under_chmod(tmp_path):
    source = tmp_path / "original.bin"
    source.write_bytes(b"binary")
    cas = BinaryCAS(tmp_path)
    sha, blob, _ = cas.put_file(source)
    editable = tmp_path / "source"
    editable.mkdir()
    task = RepoTask(editable_path=str(editable), binary_cas_artifacts=[{"path": "assets/engine.bin", "cas_root": str(tmp_path),
                                         "sha256": sha}])
    for name in ("first", "second"):
        workspace = tmp_path / name
        rows = seed_candidate_workspace(task.repo_spec(), workspace)
        assert next(row for row in rows if row["kind"] == "binary_cas")["sha256"] == sha
        dest = workspace / "assets/engine.bin"
        assert not dest.samefile(blob)
        assert dest.read_bytes() == b"binary"
        dest.chmod(0o644)
        dest.write_bytes(b"candidate")
        assert blob.read_bytes() == source.read_bytes() == b"binary"
    assert len(list(cas.path.glob("*/*"))) == 1
    assert stat.S_IMODE(blob.stat().st_mode) == 0o444
    assert cas.materialize(sha, tmp_path / "trusted.bin").samefile(blob)
    executable = cas.materialize(sha, tmp_path / "executable.bin", executable=True)
    assert not executable.samefile(blob)
    assert stat.S_IMODE(executable.stat().st_mode) == 0o555
    blob.chmod(0o644)
    blob.write_bytes(b"tampered")
    blob.chmod(0o444)
    with pytest.raises(BinaryCasIntegrityError, match="SHA256 mismatch"):
        seed_candidate_workspace(task.repo_spec(), tmp_path / "third")


def test_epoch_bridge_changes_comparison_and_scientific_rank(tmp_path, monkeypatch):
    root, client = _client(tmp_path, monkeypatch)
    run = "epochs"
    rd, store = _make_run(root, run, _repo(tmp_path), nodes=(0, 1), metrics={0: 0.3, 1: 0.5})
    exp = _experiment(arms={"base": {"node_id": 0}, "new": {"node_id": 1}},
                      contrasts=[{"treatment": "new", "control": "base"}])
    assert _amend(client, run, store, "experiment", experiment=exp).status_code == 200
    uploads = []
    ledger = ProtocolEpochLedger(rd, f"uid-{run}")
    for node in range(2):
        epoch = ledger.register_binary(str(node) * 64)
        response = _upload(client, run, store, node, _arrays(node, lift=0.15 * node)[0])
        assert response.status_code == 200, response.text
        upload = response.json()["upload"]
        ledger.bind_attempt(epoch, node_id=node, attempt=upload["node_generation"],
                            terminal_seq=upload["node_terminal_seq"])
        uploads.append(upload)
    test_id = uploads[0]["test_id"]
    metric = "FUR@200"
    score = [u["metrics"][metric]["value"] for u in uploads]
    monkeypatch.setattr(per_query.faithfulness, "vector_verdict", lambda *_: {
        "status": "attested", "reason": None, "facets": {"direction": "max"}})

    def comparison():
        return client.get(f"/api/runs/{run}/experiments/D4/comparison", headers=OWNER).json()["contrasts"][0]

    def board():
        response = client.get(f"/api/shared-tests/{test_id}",
                              params={"metric": metric, "reference": f"{run}:0"}, headers=AGENT)
        return {r["node_id"]: r for r in response.json()["entries"]}

    assert comparison()["protocol_epoch_comparison"]["status"] == "unknown"
    assert board()[1]["scientific_rank"] is None
    assert "vs_reference" not in board()[1]
    ledger.record_calibration(1, "anchor", 0.1, test_id=test_id, metric=metric)
    ledger.record_calibration(2, "stock", 0.6, test_id=test_id, metric=metric)
    assert comparison()["status"] == "unavailable"
    ledger.record_calibration(2, "anchor", 0.6, test_id=test_id, metric=metric)
    row = comparison()
    assert row["delta"] == pytest.approx(score[1] - score[0] - 0.5)
    assert row["p_two_sided"] is row["p_adjusted"] is row["significant"] is None
    ranks = board()
    assert ranks[0]["scientific_rank"] == 1 and ranks[1]["scientific_rank"] == 2
    assert ranks[1]["vs_reference"]["estimate"] == pytest.approx(row["delta"])
