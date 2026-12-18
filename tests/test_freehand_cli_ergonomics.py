"""Exercise the FreeHand entry points with the real CLI and local runtimes."""

from io import StringIO
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.sdk import LoopLabClient
from looplab.protocol.dto import AccessContext


ROOT = Path(__file__).resolve().parents[1]
CLI = (sys.executable, "-m", "looplab.clients.cli")


def _process(*args, cwd, stdin=None):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    for key in ("LOOPLAB_GUIDANCE", "LOOPLAB_OWNER_TOKEN", "LOOPLAB_WORKER_TOKEN", "LOOPLAB_ISOLATION_FACTORY"):
        env.pop(key, None)
    return subprocess.run([*CLI, *args], cwd=cwd, env=env, input=stdin, text=True,
                          capture_output=True, timeout=30, check=False)


def _main(client, *args, expected=0):
    output = StringIO()
    result = cli.main(["--json", *args], client=client, stdout=output)
    body = json.loads(output.getvalue())
    assert result == expected, body
    return body


@pytest.fixture
def study(tmp_path, monkeypatch):
    workspace = tmp_path / "source"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state))
    for suffix in ("EVAL_CONTRACT_ID", "SOURCE_DIGEST", "APPLIED_CONFIG_DIGEST", "EXPERIMENT_ID",
                   "ARM_NAME", "ISOLATION_FACTORY"):
        monkeypatch.delenv("LOOPLAB_" + suffix, raising=False)
    access = AccessContext("owner", "freehand", "owner-session", "owner")
    with build_local_runtime(state, namespace_id=access.namespace_id, volatile_demo=True) as runtime:
        client = LoopLabClient(runtime.service, access)
        client.start(create_spec={"study_id": "trial", "task_key": "toy"}, domain="tabular",
                     protocol={"eval_contracts": [{"eval_contract_id": "quality", "closure_sha256": "scorer",
                                                   "release_id": "fixture", "endpoint": "accuracy"}]})
        yield client, runtime, access


def test_submit_bash_shorthand_preserves_shell_and_auto_fills_study(study):
    client, _, _ = study
    script = Path("train.sh")
    script.write_text("printf training\n")
    command = 'bash train.sh | tee "my log"'
    receipt = _main(client, "submit", "--study-id", "trial", "--cmd", command, "--idempotency-key", "train-once")
    stages = receipt["response"]["stages"]
    assert [(row["stage_id"], row["spec"]["argv"]) for row in stages] == [("train", ["bash", "-c", command])]
    attempt = receipt["response"]["attempt"]
    assert attempt["attempt_id"] == "train-once" and attempt["state"] == "READY"
    assert len(attempt["source_digest"]) == len(attempt["applied_config_digest"]) == 64
    assert _main(client, "submit", "trial", "--cmd", command, "--idempotency-key", "train-once") == receipt
    assert client.status(study_id="trial")["science"]["attempts"] == 1


def test_submit_inline_stages_and_protected_yaml(study):
    client, _, _ = study
    receipt = _main(client, "submit", "--study-id", "trial", "--stage", "prep=bash prep.sh", "--cmd", "bash train.sh",
                    "--stage", "eval=bash score-locally.sh", "--stage", "publish=printf x=y")
    stages = receipt["response"]["stages"]
    assert [(row["stage_id"], row["spec"]["needs"]) for row in stages] == [
        ("prep", []), ("train", ["prep"]), ("eval", ["train"]), ("publish", ["eval"]),
    ]
    assert stages[2]["spec"]["role"] == "postprocess"
    assert stages[-1]["spec"]["argv"] == ["bash", "-c", "printf x=y"]
    manifest = Path("stages.yaml")
    manifest.write_text("""api_version: looplab.stages/v1
stages:
  - id: train
    role: fit
    run: {argv: [bash, train.sh]}
  - id: eval
    role: score
    needs: [train]
    evaluator_ref: contract:quality
""")
    refused = _main(client, "submit", "--study-id", "trial", "--stages-file", str(manifest), expected=1)
    assert refused["error"]["code"] == "ISOLATION_UNENFORCEABLE"
    assert "scorer" in refused["error"]["message"]



@pytest.mark.parametrize("flags", [
    ("--cmd", " "), ("--stage", "missing-equals"),
    ("--stage", "train=true", "--stage", "train=false"),
    ("--cmd", "true", "--stage", "train=false"),
    ("--cmd", "true", "--stages-file", "never-opened.yaml"),
])
def test_invalid_stage_options_do_not_submit(study, flags):
    client, _, _ = study
    assert _main(client, "submit", "--study-id", "trial", *flags, expected=1)["code"] == "INVALID_REQUEST"
    assert client.status(study_id="trial")["science"]["attempts"] == 0


def test_run_bash_uses_private_workspace_and_supports_custom_inline_graph(study):
    client, _, _ = study
    Path("train.sh").write_text("printf 'training'; printf 'weights' > weights\n")
    Path(".git").mkdir()
    marker = Path(".git/config")
    marker.write_text("keep this")
    Path(".venv").mkdir()
    Path(".venv/python").symlink_to(sys.executable)
    receipt = _main(client, "run", "--detached", "--study-id", "trial", "--profile", "L0",
                    "--cmd", "test ! -e .git && test ! -e .venv && bash train.sh", "--stage", "audit=printf checked")
    assert receipt["profile"] == "L0"
    assert all(row["state"] == "SUCCEEDED" for row in receipt["stages"].values())
    assert Path(receipt["stages"]["train"]["stdout_path"]).read_text() == "training"
    resumed = _main(client, "run", "--detached", "--study-id", "trial", "--resume-from", "audit",
                    "--cmd", "test ! -e .git && test ! -e .venv && bash train.sh", "--stage", "audit=printf checked")
    assert resumed["stages"]["train"]["state"] == "REUSED"
    assert not Path("weights").exists()
    assert marker.read_text() == "keep this"
    failed = _main(client, "run", "--detached", "--study-id", "trial", "--cmd", "exit 12",
                   "--stage", "eval=printf forbidden", expected=1)
    assert failed["stages"]["train"]["exit_code"] == 12
    assert failed["stages"]["eval"]["state"] == "SKIPPED"


def test_run_resume_reuses_verified_prerequisites_without_rerunning(study, tmp_path):
    client, _, _ = study
    executions = tmp_path / "fit-executions"
    Path("train.sh").write_text(f"printf x >> {shlex.quote(str(executions))}\nprintf prediction > preds")
    stages = Path("stages.yaml")
    stages.write_text("""api_version: looplab.stages/v1
stages:
  - id: train
    role: fit
    run: {argv: [bash, train.sh]}
    outputs: {predictions: preds}
  - id: eval
    role: postprocess
    needs: [train]
    run: {argv: [bash, score.sh]}
    inputs: {predictions: 'stage:train/predictions'}
""")
    Path("score.sh").write_text('case "$LOOPLAB_STAGE_INPUTS" in *predictions*) printf scored;; *) exit 1;; esac')
    flags = ("run", "--detached", "--study-id", "trial", "--stages-file", str(stages))
    first = _main(client, *flags)
    resumed = _main(client, *flags, "--resume-from", "eval", "--resume-of", first["attempt_id"])
    assert resumed["stages"]["train"]["state"] == "REUSED"
    assert resumed["stages"]["eval"]["state"] == "SUCCEEDED"
    assert executions.read_text() == "x"
    Path("train.sh").write_text("printf changed > preds")
    refused = _main(client, *flags, "--resume-from", "eval", "--resume-of", first["attempt_id"], expected=1)
    assert "no verified producer for train" in refused["message"]
    assert executions.read_text() == "x"


@pytest.mark.parametrize("profile", [None, "L0", "L1", "L1-Sealed", "L2-Host", "L2-Container", "L2-Blind-Vault"])
def test_isolated_run_refuses_412_and_never_launches_without_physical_boundary(tmp_path, profile):
    marker = tmp_path / "spawned"
    result = _process("run", "--detached", "--study-id", "trial", "--isolated", "--cmd", "touch spawned",
                      *(("--profile", profile) if profile else ()), cwd=tmp_path)
    assert result.returncode == 1
    body = json.loads(result.stdout)
    assert body["code"] == "ISOLATION_UNENFORCEABLE" and body["http_status"] == 412
    assert not marker.exists() and not (tmp_path / ".looplab").exists()


@pytest.mark.parametrize("attested", [True, False])
def test_isolated_run_uses_the_prepared_boundary_and_never_falls_back(study, monkeypatch, attested):
    from looplab.adapters.isolation.profiles import BoundaryEvidence, CapabilityVector, ProfileIsolationProvider
    from looplab.protocol.dto import IsolationContour

    client, _, _ = study
    calls = []

    class ControlledBoundary:
        def probe(self, request):
            return BoundaryEvidence(CapabilityVector(process_containment=True), "test-probe")

        def prepare(self, plan, ref):
            calls.append(("prepare", ref))

        def attest(self, plan, ref, nonce):
            calls.append(("attest", ref))
            return self.probe(plan.request) if attested else None

        def run(self, plan, ref, argv, *, input, timeout_s):
            calls.append(("launch", ref))
            return subprocess.CompletedProcess(argv, 0, b"simulated boundary output", b"")

        def destroy(self, plan, ref):
            calls.append(("destroy", ref))
            return "test-teardown"

    provider = ProfileIsolationProvider({IsolationContour.L1: ControlledBoundary()})

    def launch(boundary, argv, cwd, env, stdout, stderr, *, timeout_s):
        assert not (cwd / "eval").exists()
        assert not (cwd / "Lockbox").exists()
        assert "LOOPLAB_OWNER_TOKEN" not in env
        result = provider.run(boundary.ref, boundary.nonce, tuple(argv))
        stdout.write_bytes(result.stdout)
        stderr.write_bytes(result.stderr)
        return result.returncode, False

    monkeypatch.setattr(cli, "_isolation_runtime", lambda: (provider, launch, None))
    for protected in ("eval", "Lockbox"):
        Path(protected).mkdir()
        (Path(protected) / "protected").write_text("private fixture")
    body = _main(client, "run", "--detached", "--study-id", "trial", "--isolated", "--profile", "L1",
                 "--cmd", "touch spawned", expected=0 if attested else 1)
    if attested:
        assert Path(body["stages"]["train"]["stdout_path"]).read_text() == "simulated boundary output"
        assert [action for action, _ in calls] == ["prepare", "attest", "attest", "launch", "destroy"]
    else:
        assert body["http_status"] == 412 and body["code"] == "ISOLATION_UNENFORCEABLE"
        assert [action for action, _ in calls] == ["prepare", "attest", "destroy"]
    assert len({ref for _, ref in calls}) == 1
    assert not list(Path(os.environ["LOOPLAB_STATE_DIR"]).rglob("spawned"))


def _read_observation_manifest(runtime, access, submission):
    from looplab.protocol.dto import ArtifactRef

    receipt = submission["response"]["attempt"]
    ref = ArtifactRef(**receipt["artifact_refs"][-1])
    with runtime.artifacts.open(ref, None, access) as stream:
        return receipt, json.load(stream)


def test_wrap_shell_captures_outputs_and_registers_honest_observation(study):
    client, runtime, access = study
    Path("train.sh").write_text(
        'printf "stdout:%s" "$1"; printf "stderr" >&2\n'
        'printf \'{"accuracy":0.76}\' > "$LOOPLAB_METRICS_PATH"\n'
        'printf model > "$LOOPLAB_OUT_DIR/weights"\n'
        'test -z "$LOOPLAB_OWNER_TOKEN"\n'
    )
    result = _main(client, "wrap", "--study-id", "trial", "--", "bash", "train.sh", "--a b")
    assert result["argv"] == ["bash", "train.sh", "--a b"]
    assert result["provenance_level"] == "WRAPPED_OBSERVED"
    assert result["metrics"] == {"accuracy": 0.76}
    assert Path(result["stdout_path"]).read_text() == "stdout:--a b"
    assert Path(result["stderr_path"]).read_text() == "stderr"
    assert "artifacts/weights" in result["artifacts"]
    receipt, manifest = _read_observation_manifest(runtime, access, result["submission"])
    assert receipt["measurement_validity"] == "UNVERIFIED_SELF_REPORTED"
    assert manifest["provenance_level"] == "WRAPPED_OBSERVED"
    assert manifest["exit_code"] == 0


def test_wrap_without_study_propagates_child_exit(tmp_path):
    result = _process("wrap", "--run-dir", str(tmp_path / "wrapped"), "--", "bash", "-c",
                      'printf "called"; exit 7', cwd=tmp_path)
    assert result.returncode == 7
    assert json.loads(result.stdout)["exit_code"] == 7
    assert (tmp_path / "wrapped" / "stdout.log").read_text() == "called"


def test_adopt_unmanaged_directory_is_read_only_idempotent_and_self_reported(study, tmp_path):
    client, runtime, access = study
    run = tmp_path / "raw"
    run.mkdir()
    subprocess.run(["bash", "-c", 'mkdir artifacts; printf sample > artifacts/weights; '
                    'printf \'{"loss":0.5,"bad":"missing"}\' > metrics.json'], cwd=run, check=True)
    before = {p.relative_to(run): p.read_bytes() for p in run.rglob("*") if p.is_file()}
    flags = ("adopt", str(run), "--study-id", "trial")
    result = _main(client, *flags)
    assert result == _main(client, *flags)
    assert result["provenance_level"] == "UNMANAGED_ADOPTED"
    assert result["metrics"] == {"loss": 0.5} and result["diagnostics"]
    receipt, manifest = _read_observation_manifest(runtime, access, result["submission"])
    assert receipt["provenance_level"] == manifest["provenance_level"] == "UNMANAGED_ADOPTED"
    assert receipt["execution_outcome"] is None
    assert client.status(study_id="trial")["science"]["attempts"] == 1
    assert {p.relative_to(run): p.read_bytes() for p in run.rglob("*") if p.is_file()} == before
    missing = _main(client, "adopt", "missing-directory", "--study-id", "trial", expected=1)
    assert "submission" not in missing and missing["diagnostics"]


def test_adopt_live_pid_is_observation_only(tmp_path):
    (tmp_path / "metrics.json").write_text('{"score":5}')
    with subprocess.Popen(["sleep", "20"], cwd=tmp_path) as process:
        try:
            result = _process("adopt", str(process.pid), "--store", str(tmp_path / "cas"), cwd=tmp_path)
            assert result.returncode == 0, result.stderr
            body = json.loads(result.stdout)
            assert body["observe_only"] and body["exit_code"] is None
            assert body["pid"] == process.pid and body["metrics"] == {"score": 5}
            assert process.poll() is None
        finally:
            process.terminate()


def test_stage_markers_from_inside_bash(study):
    client, _, _ = study
    ll = f"PYTHONPATH={shlex.quote(str(ROOT))} {shlex.join(CLI)}"
    Path("train.sh").write_text(
        f"set -e\n{ll} stage begin train\nprintf weights > checkpoint\n"
        f"{ll} stage checkpoint checkpoint --step 4 --meta '{{\"seed\":2}}'\n"
        "printf '{\"weights\":\"checkpoint\"}' > outputs.json\n"
        f"{ll} stage done train --outputs outputs.json\n"
    )
    result = _main(client, "run", "--detached", "--study-id", "trial", "--cmd", "bash train.sh")
    output = Path(result["stages"]["train"]["stdout_path"]).read_text().splitlines()
    begin, checkpoint, done = map(json.loads, output)
    markers = Path(result["run_dir"]) / "stages" / "train" / "markers" / "train"
    assert begin["stage_id"] == "train" and begin["inputs"] == {}
    assert json.loads((markers / "checkpoints" / "4.json").read_text())["manifest"] == checkpoint["checkpoint_sha256"]
    assert json.loads((markers / "done.json").read_text()) == done


@pytest.mark.parametrize(("format_name", "dial"), [
    ("text", "freehand"), ("skill", "advisory"), ("agents-md", "strict"), ("hooks", "strict"),
])
def test_guide_formats_guidance_and_file_output(tmp_path, format_name, dial):
    args = ("guide", "--format", format_name, "--guidance", dial)
    inline = _process(*args, cwd=tmp_path)
    assert inline.returncode == 0, inline.stderr
    if format_name == "hooks":
        hooks = json.loads(inline.stdout)["hooks"]
        assert set(hooks) == {"PreToolUse", "Stop"}
        assert "--guidance strict" in hooks["PreToolUse"][0]["hooks"][0]["command"]
    else:
        assert 200 <= len(inline.stdout.split()) <= 350
        assert all(phrase in inline.stdout for phrase in ("Bash", "ll submit", "ll wrap", "ll adopt", "--resume-from"))
        if format_name == "skill":
            assert inline.stdout.startswith("---\nname: looplab-freehand\n")
            assert "preflight work" in inline.stdout
        if format_name == "agents-md":
            assert "scoped inputs and output schema" in inline.stdout
    path = tmp_path / "guidance" / format_name
    generated = _process(*args, "--out", str(path), cwd=tmp_path)
    assert generated.returncode == 0 and path.read_text() == inline.stdout
    path.write_text("owner edits")
    refused = _process(*args, "--out", str(path), cwd=tmp_path)
    assert refused.returncode == 1 and path.read_text() == "owner edits"


@pytest.mark.parametrize("drain", [False, True])
def test_live_adoption_updates_same_attempt_and_closes_without_rerun(study, tmp_path, drain, monkeypatch):
    from types import SimpleNamespace
    from looplab.adapters.compute.accelerators import NvidiaGPUProvider
    from looplab.clients.http_server import HeaderAuth
    from looplab.clients.sdk import OWNER_HEADER
    from looplab.web.app import create_app
    from tests.test_clients_and_delivery import TestClient

    client, runtime, access = study
    folder = tmp_path / "training"
    folder.mkdir()
    with (folder / "state.pt").open("wb") as stream:
        stream.truncate(100 * 1024**2)
    progress = folder / "PROGRESS.json"
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"]) as child:
        devices = (SimpleNamespace(external_pids=(child.pid,)), SimpleNamespace(external_pids=()))
        monkeypatch.setattr(NvidiaGPUProvider, "devices", lambda _: devices)
        args = ("adopt", str(child.pid), "--study-id", "trial", "--run-dir", str(folder))
        try:
            for step, hours in ((12000, 78.5), (12500, 81.0), (13000, 80.5)):
                progress.write_text(json.dumps({"step": step, "total_steps": 46422, "gpu_hours_cum": hours}))
                observed = _main(client, *args)
                attempt, manifest = _read_observation_manifest(runtime, access, observed["submission"])
                assert attempt["state"] == "RUNNING" and attempt["progress"]["step"] == step
                assert attempt["provenance_level"] == "UNMANAGED_ADOPTED"
                assert attempt["measurement_validity"] == "UNVERIFIED_SELF_REPORTED"
                assert manifest["external_artifacts"][0]["skipped_reason"] == "exceeds_cas_limit"
                meter = client.status(study_id="trial")
                assert meter["science"]["attempts"] == 1 and "best" not in meter["science"]
                assert meter["resources"]["gpu_h_spent"] == (78.5 if step == 12000 else 81)
                assert meter["resources"]["step"] == step
            assert sum(p.stat().st_size for p in (runtime.state_dir / "artifacts").rglob("*") if p.is_file()) < 2**20
            assert child.poll() is None
            app = create_app(runtime.service, auth=HeaderAuth(owners={"fixture": access}))
            with TestClient(app, headers={OWNER_HEADER: "fixture"}) as http:
                overview = http.get("/api/overview?study_id=trial").json()["meter"]
                assert overview["resources"]["observed_accelerators"] == 1
                assert overview["resources"]["step"] == 13000
                info = http.get("/api/attempts/" + attempt["attempt_id"]).json()
                assert info["attempt"]["progress"]["total_steps"] == 46422
                assert info["badges"]["provenance"] == "UNMANAGED_ADOPTED"
            if drain:
                reply = client.invoke("finish", {"study_id": "trial", "intent": "complete",
                                                 "summary": "done", "fact_refs": []})
                assert reply.status == 200 and client.status(study_id="trial")["state"] == "DRAINING"
        finally:
            child.terminate()
    closed = _main(client, *args, "--exit-code", "1")["submission"]["response"]["attempt"]
    assert closed["state"] == "FAILED" and closed["attempt_id"] == attempt["attempt_id"]
    if drain:
        assert client.status(study_id="trial")["state"] == "COMPLETED"
    assert client.status(study_id="trial")["resources"]["active_slots"] == 0


def test_wrapped_progress_and_custom_limit(study):
    client, _, _ = study
    result = _main(client, "wrap", "--study-id", "trial", "--max-artifact-bytes", "2", "--", "sh", "-c",
                   """echo '{"step":3}' > "$LOOPLAB_RUN_DIR/PROGRESS.json"; echo large > "$LOOPLAB_OUT_DIR/data" """)
    assert result["submission"]["response"]["attempt"]["provenance_level"] == "WRAPPED_OBSERVED"
    assert result["metrics"]["step"] == 3
    assert result["external_artifacts"][0]["size_bytes"] == 6


def test_contract_selection_and_renewal(study):
    client, _, _ = study
    term = client.status(study_id="trial")["driver_term"]
    assert client.renew_driver("trial")["response"]["driver"]["driver_term"] == term
    with pytest.raises(ValueError, match="amend"):
        cli._contract_id({"eval_contracts": []}, None)
    revision = {"eval_contracts": [{"eval_contract_id": name, "inferential_tier": level} for name, level in
                                   (("open", "EXPLORATORY"), ("closed", "FINAL_LOCKBOX"))]}
    assert cli._contract_id(revision, None, exploratory_auto=True) == "open"
    with pytest.raises(ValueError, match="exploratory"):
        cli._contract_id(revision, "closed", exploratory_auto=True)
    with pytest.raises(ValueError, match="exploratory"):
        cli._contract_id({"eval_contracts": revision["eval_contracts"][1:]}, None, exploratory_auto=True)
    with pytest.raises(ValueError, match="Multiple.*open, closed"):
        cli._contract_id(revision, None)
    with pytest.raises(ValueError, match="Unknown.*open, closed"):
        cli._contract_id(revision, "typo")


def test_managed_no_wait_and_chunked_wait(study, monkeypatch):
    client, runtime, _ = study
    calls = []
    original = client.invoke

    def invoke(verb, args):
        if verb == "wait":
            calls.append(args)
            if len(calls) == 1:
                return cli.Reply(200, {"timed_out": True})
            return original(verb, {**args, "timeout_s": 5})
        return original(verb, args)

    monkeypatch.setattr(client, "invoke", invoke)
    args = ("run", "--study-id", "trial", "--cmd", "true")
    assert _main(client, *args, "--no-wait")["attempt_id"] and not calls
    runtime.supervisor.start()
    settled = _main(client, *args, "--wait-timeout-s", "0")
    assert settled["state"] == "SUCCEEDED"
    assert len(calls) >= 2 and calls[0]["timeout_s"] == 300
