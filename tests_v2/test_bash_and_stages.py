"""Filesystem, Bash, and Git contract coverage for the local runtime."""

from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
from typing import BinaryIO

import pyarrow as pa
import pytest

from looplab_v2.adapters.artifacts import (
    ArtifactIntegrityError, LocalCASArtifactStore, NFSArtifactStore, S3ParquetArtifactStore,
)
from looplab_v2.adapters.artifacts.local_cas import atomic_file
from looplab_v2.adapters.artifacts.parquet_store import ParquetStore
from looplab_v2.protocol.dto import (
    AccessContext, BlobPut, ByteRange, ExecutionProvenance, MaterializationTarget,
    MeasurementValidity, StageSpec, StageState, canonical_json,
)
from looplab_v2.protocol.errors import ProtocolError
from looplab_v2.runtime.bash_reconcile import adopt_run, run_command, wrap_command
from looplab_v2.runtime.stage_dag import StageDAG
from looplab_v2.runtime.workspace import export_bundle, export_patch, materialize_workspace, snapshot_tree

OWNER = AccessContext("tester", "tests", role="owner")
OUTSIDER = AccessContext("tester", "unrelated", role="owner")
REPO = Path(__file__).resolve().parents[1]


class S3Error(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.response = {"ResponseMetadata": {"HTTPStatusCode": status}, "Error": {"Code": code}}


class MemoryS3:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(
        self, *, Bucket: str, Key: str, Body: BinaryIO, ContentLength: int, IfNoneMatch: str,
    ) -> None:
        assert IfNoneMatch == "*"
        if (Bucket, Key) in self.objects:
            raise S3Error(412, "PreconditionFailed")
        data = Body.read()
        assert len(data) == ContentLength
        self.objects[Bucket, Key] = data

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, BinaryIO]:
        if (Bucket, Key) not in self.objects:
            raise S3Error(404, "NoSuchKey")
        return {"Body": BytesIO(self.objects[Bucket, Key])}


@pytest.fixture(params=["local", "nfs", "s3-mirror", "s3-client"])
def artifact_store(tmp_path: Path, request: pytest.FixtureRequest) -> LocalCASArtifactStore:
    if request.param == "s3-client":
        return S3ParquetArtifactStore(client=MemoryS3(), bucket="artifacts", prefix="tests")
    stores = {"local": LocalCASArtifactStore, "nfs": NFSArtifactStore, "s3-mirror": S3ParquetArtifactStore}
    return stores[request.param](tmp_path / "store")


def test_artifact_port_roundtrip(artifact_store: LocalCASArtifactStore, tmp_path: Path) -> None:
    data = b"#!/usr/bin/env bash\ntrue\n"
    blob = BlobPut("text/x-shellscript", len(data), sha256(data).hexdigest(), {"executable": True})
    receipt = artifact_store.put(blob, iter((data[:2], data[2:])), OWNER)
    assert receipt.verified and artifact_store.verify(receipt.ref, OWNER) == receipt
    metadata = artifact_store.stat(receipt.ref, OWNER)
    assert metadata and metadata.media_type == blob.media_type and metadata.metadata == blob.metadata
    assert artifact_store.stat(receipt.ref, OUTSIDER) is None
    assert not artifact_store.verify(receipt.ref, OUTSIDER).verified
    with pytest.raises(FileNotFoundError), artifact_store.open(receipt.ref, None, OUTSIDER):
        pytest.fail("another namespace received artifact bytes")
    with artifact_store.open(receipt.ref, ByteRange(1, 4), OWNER) as stream:
        assert stream.read() == data[1:4]
    with artifact_store.open(receipt.ref, ByteRange(len(data)), OWNER) as stream:
        assert stream.read() == b""
    with pytest.raises(ProtocolError), artifact_store.open(receipt.ref, ByteRange(-1), OWNER):
        pytest.fail("invalid byte range was accepted")
    with pytest.raises(ProtocolError):
        artifact_store.put(blob, (b"!" + data[1:],), OWNER)
    assert artifact_store.put(BlobPut(), (data,), OWNER) == receipt

    projection = tmp_path / "projection"
    target = MaterializationTarget(str(projection))
    assert artifact_store.materialize(receipt.ref, target, OWNER).verified
    assert stat.S_IMODE(projection.stat().st_mode) == 0o555
    projection.chmod(0o600)
    projection.write_bytes(b"edited")
    with artifact_store.open(receipt.ref, None, OWNER) as stream:
        assert stream.read() == data
    with pytest.raises(FileExistsError):
        artifact_store.materialize(receipt.ref, target, OWNER)


def test_local_cas_atomic_concurrent_put_and_tamper_detection(tmp_path: Path) -> None:
    store = LocalCASArtifactStore(tmp_path)
    data = b"immutable" * 300_000
    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(lambda _: store.put(BlobPut(), (data,), OWNER), range(16)))
    assert all(receipt == receipts[0] for receipt in receipts)
    ref = receipts[0].ref
    blob = store.cas.blob_path(ref.sha256)
    copy = tmp_path / "copy"
    store.materialize(ref, MaterializationTarget(str(copy)), OWNER)
    assert stat.S_IMODE(copy.stat().st_mode) == 0o444
    assert not copy.samefile(blob)
    blob.chmod(0o600)
    blob.write_bytes(b"x" * len(data))
    blob.chmod(0o444)
    assert not store.verify(ref, OWNER).verified
    with pytest.raises(ArtifactIntegrityError), store.open(ref, ByteRange(0, 0), OWNER):
        pytest.fail("range read was allowed on a corrupted blob")
    with pytest.raises(ArtifactIntegrityError):
        store.materialize(ref, MaterializationTarget(str(tmp_path / "damaged")), OWNER)
    assert not (tmp_path / "damaged").exists()


def test_atomic_file_cleans_temporary_files_on_failure_and_collision(tmp_path: Path) -> None:
    destination = tmp_path / "artifact"

    def broken_chunks() -> Iterator[bytes]:
        yield b"partial"
        raise OSError("source interrupted")

    with pytest.raises(OSError, match="source interrupted"):
        atomic_file(destination, broken_chunks())
    assert not list(tmp_path.iterdir())

    atomic_file(destination, (b"original",))
    with pytest.raises(FileExistsError):
        atomic_file(destination, (b"replacement",))
    assert list(tmp_path.iterdir()) == [destination]
    assert destination.read_bytes() == b"original"


def test_nested_snapshot_can_retry_after_a_partial_copy(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "data").write_bytes(b"snapshot")
    link = source / "unsupported"
    link.symlink_to(source / "data")
    destination = source / "snapshot"

    with pytest.raises(ProtocolError, match="Unsupported snapshot entry"):
        snapshot_tree(source, destination)
    assert not destination.exists()

    link.unlink()
    nested_digest = snapshot_tree(source, destination)
    assert nested_digest == snapshot_tree(source, tmp_path / "independent", excluded=frozenset({destination}))
    assert list(destination.iterdir()) == [destination / "data"]


def test_remote_tamper_is_detected_before_projection(tmp_path: Path) -> None:
    client = MemoryS3()
    store = S3ParquetArtifactStore(client=client, bucket="artifacts")
    ref = store.put(BlobPut(), [b"real"], OWNER).ref
    client.objects["artifacts", f"cas/sha256/{ref.sha256[:2]}/{ref.sha256}"] = b"fake"
    assert not store.verify(ref, OWNER).verified
    with pytest.raises(ArtifactIntegrityError):
        store.materialize(ref, MaterializationTarget(str(tmp_path / "bad")), OWNER)


def _identity() -> dict:
    return {"release_id": "release-1", "scorer_closure_sha256": sha256(b"scorer").hexdigest(),
            "attempt_id": "attempt-1", "access": OWNER}


def test_per_query_count_order_duplicates_and_required_cohort(tmp_path: Path) -> None:
    parquet = ParquetStore(LocalCASArtifactStore(tmp_path))
    rows = [{"query_id": name, "cluster_id": "group", "cohort": cohort, "weight": 1.0,
             "eligible": True, "metric_name": "accuracy", "value": 0.75}
            for name, cohort in (("q1", "main"), ("q2", "tail"))]
    opts = {"expected_row_ids": ["q1", "q2"], "expected_cohorts": ["main", "tail"], **_identity()}
    ref = parquet.write_per_query(rows, **opts)
    result = parquet.read_per_query(ref, **opts)
    assert result["query_id"].to_pylist() == ["q1", "q2"]
    assert result["baseline_value"].to_pylist() == [None, None]
    for wrong_rows in (rows[:1], rows[::-1], [rows[0], rows[0]]):
        with pytest.raises(ProtocolError):
            parquet.write_per_query(wrong_rows, **opts)
    with pytest.raises(ProtocolError, match="required cohort"):
        parquet.read_per_query(ref, **{**opts, "expected_cohorts": ["missing"]})
    with pytest.raises(ArtifactIntegrityError, match="alignment"):
        parquet.read_per_query(ref, **{**opts, "expected_row_ids": ["q2", "q1"]})


def test_prediction_parquet_is_bound_to_attempt_and_whole_file(tmp_path: Path) -> None:
    storage = LocalCASArtifactStore(tmp_path)
    parquet = ParquetStore(storage)
    rows = pa.table({"row_id": ["r1", "r2"], "prediction": [[0.1, 0.9], [0.8, 0.2]]})
    opts = {"expected_row_ids": ["r1", "r2"], **_identity()}
    ref = parquet.write_predictions(rows, **opts)
    assert parquet.read_predictions(ref, **opts).to_pylist() == rows.to_pylist()
    manifest = parquet.manifest(ref, OWNER)
    assert manifest.row_count == 2 and storage.verify(manifest.artifact, OWNER).verified
    with pytest.raises(ProtocolError, match="order"):
        parquet.write_predictions(rows, **{**opts, "expected_row_ids": ["r2", "r1"]})
    with pytest.raises(ArtifactIntegrityError):
        parquet.read_predictions(ref, **{**opts, "attempt_id": "another-attempt"})
    foreign = parquet.write_predictions(rows, **{**opts, "attempt_id": "another-attempt"})
    forged = replace(manifest, parquet_sha256=parquet.manifest(foreign, OWNER).parquet_sha256)
    forged_ref = storage.put(BlobPut(), (canonical_json(forged),), OWNER).ref
    with pytest.raises(ArtifactIntegrityError, match="match its manifest"):
        parquet.read_predictions(forged_ref, **opts)

    blob = storage.cas.blob_path(manifest.parquet_sha256)
    blob.chmod(0o600)
    blob.write_bytes(blob.read_bytes() + b"\0")
    blob.chmod(0o444)
    with pytest.raises(ArtifactIntegrityError):
        parquet.read_predictions(ref, **opts)


def _stages(root: Path) -> tuple[Path, Path, Path]:
    source = root / "source"
    source.mkdir()
    counter = root / "training-invocations"
    scripts = {
        "prep": 'mkdir features; printf "prepared" > features/data',
        "train": 'test "$(cat "$LOOPLAB_STAGE_DIR/inputs/features/data")" = prepared\n'
                 'printf "train\\n" >> "$COUNTER"\nmkdir weights; printf "%s" "$RUN_VALUE" > weights/state',
        "eval": 'cat "$LOOPLAB_STAGE_DIR/inputs/weights/state" > score.txt',
        "post": 'cat "$LOOPLAB_STAGE_DIR/inputs/score" > summary.txt',
    }
    for name, script in scripts.items():
        (source / f"{name}.sh").write_text(f"set -eu\n{script}\n")
    yaml_path = root / "stages.yaml"
    yaml_path.write_text("""
api_version: looplab.stages/v1
stages:
  - id: prep
    role: prepare
    run: {argv: [bash, prep.sh]}
    outputs: {features: features/}
    cache: hermetic
  - id: train
    role: fit
    needs: [prep]
    run: {argv: [bash, train.sh]}
    inputs: {features: "stage:prep/features"}
    outputs: {weights: weights/}
    cache: declared
  - id: eval
    role: score
    needs: [train]
    run: {argv: [bash, eval.sh]}
    inputs: {weights: "stage:train/weights"}
    outputs: {score: score.txt}
    cache: hermetic
  - id: post
    role: postprocess
    needs: [eval]
    run: {argv: [bash, post.sh]}
    inputs: {score: "stage:eval/score"}
    outputs: {summary: summary.txt}
""")
    return source, yaml_path, counter


def test_score_only_resume_never_retrains_and_verifies_producer(tmp_path: Path) -> None:
    source, spec, counter = _stages(tmp_path)
    dag = StageDAG.from_yaml(spec, cache_dir=tmp_path / "cache")
    env = {"COUNTER": str(counter), "RUN_VALUE": "0.91"}
    first = dag.run(source, tmp_path / "first", env=env)
    assert {run.state for run in first.values()} == {StageState.SUCCEEDED}
    assert (tmp_path / "first/stages/post/work/summary.txt").read_text() == "0.91"
    resumed = dag.run(source, tmp_path / "score-retry", resume_from="eval", env=env)
    assert [run.state for run in resumed.values()] == [
        StageState.REUSED, StageState.REUSED, StageState.SUCCEEDED, StageState.SUCCEEDED,
    ]
    assert resumed["train"].output_manifest_ref == first["train"].output_manifest_ref
    assert resumed["train"].reused_from_attempt == "first"
    assert counter.read_text().splitlines() == ["train"]
    assert not (tmp_path / "score-retry/stages/train").exists()
    assert (tmp_path / "score-retry/stages/post/work/summary.txt").read_text() == "0.91"

    with pytest.raises(ArtifactIntegrityError, match="verified producer"):
        dag.run(source, tmp_path / "changed-env", resume_of="first", resume_from="eval",
                env={**env, "RUN_VALUE": "0.92"})
    blob = dag.store.cas.blob_path(sha256(b"0.91").hexdigest())
    blob.chmod(0o600)
    blob.write_bytes(b"0.00")
    blob.chmod(0o444)
    with pytest.raises(ArtifactIntegrityError, match="verified producer for train"):
        dag.run(source, tmp_path / "bad-producer", resume_of="score-retry", resume_from="eval", env=env)
    assert counter.read_text().splitlines() == ["train"]


def test_ll_stage_run_resumes_from_eval(tmp_path: Path) -> None:
    source, spec, counter = _stages(tmp_path)
    cli = (sys.executable, "-m", "looplab_v2.clients.cli", "stage", "run", "--stages", str(spec),
           "--workspace", str(source), "--cache-dir", str(tmp_path / "cache"),
           "--env", f"COUNTER={counter}", "--env", "RUN_VALUE=0.87")
    subprocess.run((*cli, "--run-dir", str(tmp_path / "original")), check=True, capture_output=True)
    retry = subprocess.run((*cli, "--run-dir", str(tmp_path / "retry"), "--resume-of", "original",
                            "--resume-from", "eval"), check=True, capture_output=True)
    assert retry.stderr == b""
    receipts = json.loads(retry.stdout)
    assert receipts["prep"]["state"] == receipts["train"]["state"] == "REUSED"
    assert receipts["eval"]["state"] == "SUCCEEDED"
    assert counter.read_text().splitlines() == ["train"]


def test_cache_requires_attested_runtime_and_hashes_full_source_bytes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    payload = source / "data"
    payload.write_bytes(b"a" * (2 * 1024 * 1024))
    script = StageSpec("extract", "prepare", ("bash", "-c", "cp data output"),
                       outputs={"data": "output"}, cache="hermetic")
    dag = StageDAG((script,), cache_dir=tmp_path / "cache")
    assert dag.run(source, tmp_path / "r1")["extract"].state == StageState.SUCCEEDED
    assert dag.run(source, tmp_path / "r2")["extract"].state == StageState.SUCCEEDED
    with pytest.raises(ProtocolError, match="runtime identity"):
        dag.run(source, tmp_path / "unbound", hermetic=True)
    with pytest.raises(ProtocolError, match="contained executor"):
        dag.run(source, tmp_path / "open-workspace", hermetic=True, runtime_digest="shell-image")

    def executor(
        argv: Sequence[str], cwd: Path, env: Mapping[str, str], stdout: Path, stderr: Path,
        *, timeout_s: float | None = None,
    ) -> tuple[int, bool]:
        # This test double exercises cache admission without claiming a real isolation boundary.
        return run_command(argv, cwd, env, stdout, stderr, timeout_s=timeout_s)

    isolated = {"hermetic": True, "runtime_digest": "shell-image", "executor": executor}
    first = dag.run(source, tmp_path / "r3", **isolated)
    second = dag.run(source, tmp_path / "r4", **isolated)
    assert first["extract"].cache_key == second["extract"].cache_key
    assert second["extract"].state == StageState.REUSED
    with payload.open("r+b") as stream:
        stream.seek(1024 * 1024)
        stream.write(b"b")
    third = dag.run(source, tmp_path / "r5", **isolated)
    assert third["extract"].state == StageState.SUCCEEDED
    assert third["extract"].cache_key != second["extract"].cache_key


def test_dag_refuses_cycles_and_skips_failed_prerequisites(tmp_path: Path) -> None:
    with pytest.raises(ProtocolError, match="cycle"):
        StageDAG((StageSpec("a", "prepare", needs=("b",)), StageSpec("b", "fit", needs=("a",))),
                 cache_dir=tmp_path / "cache")
    source = tmp_path / "source"
    source.mkdir()
    dag = StageDAG((StageSpec("a", "prepare", ("bash", "-c", "exit 12")),
                    StageSpec("b", "fit", ("bash", "-c", "exit 0"), needs=("a",)),
                    StageSpec("c", "profile", ("bash", "-c", "sleep 10"), timeout_s=0.1)),
                   cache_dir=tmp_path / "cache")
    results = dag.run(source, tmp_path / "run")
    assert results["a"].state == StageState.FAILED and results["a"].exit_code == 12
    assert results["b"].state == StageState.SKIPPED
    assert results["c"].state == StageState.FAILED and "deadline" in results["c"].detail


def test_shell_markers_register_checkpoint_and_resume_from_exact_bytes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    helper = f"{shlex.quote(sys.executable)} -m looplab_v2.runtime.bash_reconcile stage"
    (source / "train.sh").write_text(f"""set -eu
{helper} begin train
if [ -z "${{LOOPLAB_RESUME_FROM_CHECKPOINT:-}}" ]; then
    printf stable > weights.partial
    {helper} checkpoint weights.partial --step 3 --meta '{{"batch":3}}'
    exit 9
fi
cat "$LOOPLAB_RESUME_FROM_CHECKPOINT" > weights
printf '{{"weights":"weights"}}' > outputs.json
{helper} done train --outputs outputs.json
""")
    dag = StageDAG((StageSpec("train", "fit", ("bash", "train.sh"), outputs={"weights": "weights"}),),
                   cache_dir=tmp_path / "cache")
    env = {"PYTHONPATH": str(REPO)}
    first = dag.run(source, tmp_path / "first", env=env)
    assert first["train"].exit_code == 9
    marker_root = tmp_path / "first/stages/train/markers/train"
    receipt = marker_root / "checkpoints/3.json"
    assert marker_root.joinpath("begin.json").is_file() and receipt.is_file()
    assert not marker_root.joinpath("done.json").exists()
    resumed = dag.run(source, tmp_path / "second", resume_from="train",
                      resume_from_checkpoint=receipt, env=env)
    assert resumed["train"].state == StageState.SUCCEEDED
    assert (tmp_path / "second/stages/train/work/weights").read_text() == "stable"
    assert (tmp_path / "second/stages/train/markers/train/done.json").is_file()
    with pytest.raises(ArtifactIntegrityError, match="does not match"):
        dag.run(source, tmp_path / "wrong", resume_from="train", resume_from_checkpoint=receipt,
                env={**env, "NEW_PARAMETER": "different"})


def test_ll_wrap_and_adopt_run_real_bash(tmp_path: Path) -> None:
    script = tmp_path / "job.sh"
    script.write_text("""set -eu
printf 'payload\\n' | tr '[:lower:]' '[:upper:]'
printf 'stderr line\\n' >&2
test -d "$LOOPLAB_STAGE_DIR"
mkdir -p "$LOOPLAB_RUN_DIR/artifacts" "$LOOPLAB_RUN_DIR/checkpoints"
printf '{"accuracy":0.8}' > "$LOOPLAB_METRICS_PATH"
printf "weights" > "$LOOPLAB_RUN_DIR/checkpoints/weights"
printf "rows" > "$LOOPLAB_RUN_DIR/artifacts/predictions"
exit 7
""")
    cli = (sys.executable, "-m", "looplab_v2.clients.cli")
    wrapped = tmp_path / "wrapped"
    result = subprocess.run((*cli, "wrap", "--run-dir", str(wrapped), "--", "bash", str(script)),
                            capture_output=True, check=False)
    assert result.returncode == 7, result.stderr.decode()
    assert result.stderr == b""
    observed = json.loads(result.stdout)
    assert observed["provenance_level"] == "WRAPPED_OBSERVED"
    assert observed["metrics"] == {"accuracy": 0.8}
    assert observed["exit_code"] == 7
    assert {"checkpoints/weights", "artifacts/predictions"} <= observed["artifacts"].keys()
    assert (wrapped / "stdout.log").read_text() == "PAYLOAD\n"
    assert (wrapped / "stderr.log").read_text() == "stderr line\n"

    unmanaged = tmp_path / "unmanaged"
    unmanaged.mkdir()
    subprocess.run(("bash", str(script)), env={**os.environ, "LOOPLAB_RUN_DIR": str(unmanaged),
                   "LOOPLAB_STAGE_DIR": str(unmanaged), "LOOPLAB_METRICS_PATH": str(unmanaged / "metrics.json")},
                   check=False, capture_output=True)
    result = subprocess.run((*cli, "adopt", str(unmanaged), "--store", str(tmp_path / "artifacts")),
                            check=True, capture_output=True)
    adopted = json.loads(result.stdout)
    assert result.stderr == b""
    assert adopted["provenance_level"] == "UNMANAGED_ADOPTED"
    assert adopted["measurement_validity"] == "UNVERIFIED_SELF_REPORTED"
    assert adopted["observe_only"] and adopted["exit_code"] is None
    assert adopted["artifacts"]["checkpoints/weights"] == observed["artifacts"]["checkpoints/weights"]


def test_adopt_live_pid_ready_folder_and_bad_evidence_without_writes(tmp_path: Path) -> None:
    store = LocalCASArtifactStore(tmp_path / "store")
    root = tmp_path / "raw"
    root.mkdir()
    (root / "metrics.json").write_text('{"score":0.6,"loss":"unavailable"}')
    (root / "prediction").write_bytes(b"predictions")
    (root / "escape").symlink_to(tmp_path / "secret")
    ready = tmp_path / "external.ready.json"
    ready.write_text('{"run_dir":"raw","artifacts":["prediction","escape","../other"]}')
    observation = adopt_run(ready, store=store, access=OWNER)
    assert observation.provenance_level == ExecutionProvenance.UNMANAGED_ADOPTED
    assert observation.metrics == {"score": 0.6}
    assert observation.measurement_validity == MeasurementValidity.UNVERIFIED_SELF_REPORTED
    assert "prediction" in observation.artifacts and "escape" not in observation.artifacts
    assert len(observation.diagnostics) == 3
    with subprocess.Popen(("bash", "-c", "exec sleep 20"), cwd=root) as process:
        try:
            live = adopt_run(process.pid, store=store, access=OWNER)
            assert live.observe_only and live.pid in live.process_ids and live.run_dir == root.resolve()
            assert live.exit_code is None and live.process_start_time is not None
        finally:
            process.terminate()
    completed = adopt_run(process.pid, store=store, access=OWNER,
                          completed_process_dirs={process.pid: root})
    assert completed.metrics == observation.metrics and not completed.process_ids
    (root / "metrics.json").write_text('{"score":0.6,"score":0.7}')
    malformed = adopt_run(root, store=store, access=OWNER)
    assert not malformed.metrics and malformed.diagnostics
    assert adopt_run(root / "absent", store=store, access=OWNER).diagnostics
    assert {path.name for path in root.iterdir()} == {"metrics.json", "prediction", "escape"}


def test_wrap_missing_executable_records_observation(tmp_path: Path) -> None:
    result = wrap_command([str(tmp_path / "unknown-executable")], tmp_path / "wrap")
    assert result.exit_code is None and result.diagnostics
    assert result.stdout_path.is_file() and result.stderr_path.is_file()


def _git(root: Path, *argv: str, data: bytes | None = None) -> bytes:
    return subprocess.run(("git", "-C", str(root), *argv), input=data,
                          check=True, capture_output=True).stdout


def _git_fingerprint(root: Path) -> dict[str, tuple[int, str]]:
    return {path.relative_to(root).as_posix(): (path.stat().st_mtime_ns, sha256(path.read_bytes()).hexdigest())
            for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize("already_ignored", [False, True])
def test_private_workspace_and_exports_leave_source_git_untouched(tmp_path: Path, already_ignored: bool) -> None:
    source = tmp_path / "user-repo"
    source.mkdir()
    _git(source, "init", "--quiet", "--initial-branch=main")
    _git(source, "fast-import", "--quiet", data=(
        b"blob\nmark :1\ndata 5\nbase\n\n"
        b"commit refs/heads/main\ncommitter Fixture <fixture@localhost> 1700000000 +0000\n"
        b"data 8\nfixture\n\nM 100644 :1 code.txt\n\ndone\n"
    ))
    _git(source, "reset", "--hard", "HEAD")
    if already_ignored:
        (source / ".gitignore").write_text(".looplab/\n")
    (source / "code.txt").write_text("dirty source\n")
    (source / "untracked.txt").write_text("also snapshot this\n")
    before_status = _git(source, "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all")
    before_head = _git(source, "rev-parse", "HEAD")
    before_git = _git_fingerprint(source / ".git")

    workspace = materialize_workspace(source, "candidate")
    assert ".looplab" in workspace.path.parts and "worktrees" in workspace.path.parts
    assert (workspace.path / "code.txt").read_text() == "dirty source\n"
    assert (workspace.path / "untracked.txt").is_file()
    assert workspace.path.joinpath(".git/HEAD").exists()
    (workspace.path / "code.txt").write_text("candidate update\n")
    (workspace.path / "untracked.txt").unlink()
    (workspace.path / "weights.bin").write_bytes(b"\x00\xff\xfe")
    patch = export_patch(workspace, tmp_path / "candidate.patch")
    assert b"candidate update" in patch.read_bytes()
    assert b"GIT binary patch" in patch.read_bytes() and b"deleted file mode" in patch.read_bytes()
    bundle = export_bundle(workspace, tmp_path / "candidate.bundle")
    restored = tmp_path / "restored"
    _git(tmp_path, "clone", "--quiet", "--no-checkout", str(bundle), str(restored))
    refs = _git(restored, "for-each-ref", "--format=%(refname)", "refs/remotes").splitlines()
    ref = next(row.decode() for row in refs if b"looplab-export/" in row)
    assert _git(restored, "show", f"{ref}:weights.bin") == b"\x00\xff\xfe"

    assert _git(source, "rev-parse", "HEAD") == before_head
    assert _git(source, "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all") == before_status
    assert _git_fingerprint(source / ".git") == before_git
    assert (source / "code.txt").read_text() == "dirty source\n"
