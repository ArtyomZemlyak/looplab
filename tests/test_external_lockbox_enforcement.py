import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from looplab.core.lockbox import LockboxAccessDenied, LockboxDisclosureGuard, sign_dev_gate_receipt
from looplab.engine.holdout import run_external_score
from looplab.harness.external_attempts import wrap_command
from looplab.runtime import landlock, sandbox


def _setup(tmp_path):
    raw = tmp_path / "secret"
    raw.write_bytes(b"holdout")
    guard = LockboxDisclosureGuard(
        tmp_path / "vault", seal_key="test-seal", gate_signing_key="test-sign",
        evaluator_token="test-eval",
    )
    guard.seal_holdout(holdout_id="final", source_file=raw, remove_plaintext_source=True)
    producer = {"producer_id": "candidate", "weights_sha256": "a" * 64}
    receipt = sign_dev_gate_receipt(
        gate_signing_key="test-sign", producer_id="candidate", producer_sha256="a" * 64,
        holdout_id="final", gate_verdict="PASS", contract_digest="1" * 64,
        evidence_digest="2" * 64,
    )
    cwd = tmp_path / "score"
    cwd.mkdir()
    roots = {Path(sys.executable).resolve().parent.parent, Path(sys.base_prefix).resolve(),
             *(Path(p).resolve() for p in ("/lib", "/lib64", "/usr/lib") if Path(p).exists())}
    return dict(
        stage="score", split_mode="final_one_shot", timeout=10,
        argv=[sys.executable, "-I", "-S", "-c",
              "import sys; print(len(sys.stdin.buffer.read()))"],
        cwd=cwd, read_scores=lambda output: {"size": int(output.strip())}, guard=guard,
        allow=[(path, "read") for path in sorted(roots)],
        disclosure=dict(claim_key="first", principal="lockbox_evaluator",
                        evaluator_token="test-eval", producer=producer, holdout_id="final",
                        signed_gate_receipt=receipt),
    )


@pytest.mark.parametrize("role", ["fit", "prepare"])
def test_non_score_cannot_read_sealed_bytes(tmp_path, role):
    args = _setup(tmp_path)
    args["stage"] = role
    with pytest.raises(LockboxAccessDenied) as denied:
        run_external_score(**args)
    assert denied.value.code == "stage_forbidden"


def test_unconfined_native_attestation_is_refused_before_read(tmp_path, monkeypatch):
    args = _setup(tmp_path)

    def fake_run(*_args, launch_receipt, **_kwargs):
        launch_receipt["isolation_tier"] = "unconfined_native_binary"
        return 0, "", "", False

    def unexpected_read(*_args):
        pytest.fail("unattested scorer read the vault")

    monkeypatch.setattr(sandbox, "run_argv", fake_run)
    monkeypatch.setattr(args["guard"], "_read_unsealed_bytes_locked", unexpected_read)
    args["argv"] = ["/bin/true"]
    with pytest.raises(LockboxAccessDenied) as denied:
        run_external_score(**args)
    assert denied.value.code == "isolation_unavailable"


@pytest.mark.skipif(landlock.abi_version() is None, reason="Linux Landlock unavailable")
def test_final_score_is_fenced_one_shot_and_replayable(tmp_path):
    args = _setup(tmp_path)
    vault_file = str(args["guard"].meta_path)
    args["argv"][-1] = (
        "import sys\n"
        "try:\n"
        f"    open({vault_file!r}, 'rb').read()\n"
        "except PermissionError:\n"
        "    print(len(sys.stdin.buffer.read()))\n"
        "else:\n"
        "    sys.exit(9)\n"
    )
    result = run_external_score(**args)
    assert result["metrics"] == {"size": 7}
    assert result["untouched_holdout"]
    assert run_external_score(**args)["replayed"]
    with pytest.raises(LockboxAccessDenied):
        run_external_score(**{**args, "disclosure": {**args["disclosure"], "claim_key": "second",
                                                     "producer": {**args["disclosure"]["producer"],
                                                                  "weights_sha256": "b" * 64}}})


@pytest.mark.skipif(not hasattr(os, "fork") or landlock.abi_version() is None,
                    reason="Linux fork and Landlock required")
def test_sigkill_after_disclosure_intent_is_unknown(tmp_path):
    args = _setup(tmp_path)
    marker = Path(args["cwd"]) / "plaintext-read"
    crash = {**args, "argv": [*args["argv"][:4],
                           "import sys; sys.stdin.buffer.read(); print(7)"]}

    def crash_after_score(_output):
        marker.touch()
        os.kill(os.getpid(), signal.SIGKILL)

    pid = os.fork()
    if pid == 0:
        run_external_score(**{**crash, "read_scores": crash_after_score})
        os._exit(9)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            break
        time.sleep(0.03)
    else:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        pytest.fail("external scorer did not reach crash point")
    assert marker.exists() and os.waitstatus_to_exitcode(status) == -signal.SIGKILL
    result = run_external_score(**args)
    assert result["status"] == "outcome_unknown"
    assert result["disclosures_consumed"] == 1
    assert result["metrics"] is None
    assert not result["untouched_holdout"]


def test_reusable_score_is_explicitly_exploratory(tmp_path):
    result = run_external_score(
        stage="score", split_mode="exploratory_reusable", argv=[sys.executable, "-c", "print(2)"],
        cwd=tmp_path, timeout=5, read_scores=lambda output: {"value": int(output)},
    )
    assert result == {"split_mode": "exploratory_reusable", "untouched_holdout": False,
                      "metrics": {"value": 2}}


@pytest.mark.skipif(landlock.abi_version() is None, reason="Linux Landlock unavailable")
def test_wrap_executes_declared_final_score(tmp_path, monkeypatch):
    args = _setup(tmp_path)
    monkeypatch.setenv("TEST_SEAL", "test-seal")
    monkeypatch.setenv("TEST_SIGN", "test-sign")
    monkeypatch.setenv("TEST_EVAL", "test-eval")
    disclosure = args["disclosure"]
    args["argv"][-1] = ("import json,sys; "
                        "print(json.dumps({'size': len(sys.stdin.buffer.read())}))")
    row = wrap_command(
        name="sealed-score", argv=args["argv"], cwd=args["cwd"],
        run_root=tmp_path / "runs", stage="score",
        external_score={
            "split_mode": "final_one_shot", "metric": {"kind": "stdout_json", "key": "size"},
            "allow": [[str(path), mode] for path, mode in args["allow"]],
            "lockbox": {
                "vault_dir": str(args["guard"].vault_dir), "holdout_id": "final",
                "claim_key": disclosure["claim_key"], "producer": disclosure["producer"],
                "signed_gate_receipt": disclosure["signed_gate_receipt"],
                "credentials_env": {"seal_key": "TEST_SEAL", "gate_signing_key": "TEST_SIGN",
                                    "evaluator_token": "TEST_EVAL"},
            },
        },
    )
    assert row["status"] == "succeeded"
    assert row["metrics"] == {"metric": 7.0}
    assert row["split_mode"] == "final_one_shot"
    assert row["untouched_holdout"] is True
    for value in ("test-seal", "test-sign", "test-eval"):
        assert value not in json.dumps(row)


@pytest.mark.skipif(landlock.abi_version() is None, reason="Linux Landlock unavailable")
def test_stage_dag_executes_declared_final_score(tmp_path, monkeypatch):
    from looplab.harness.stage_dag import run_stage_dag

    args = _setup(tmp_path)
    for name, value in (("TEST_SEAL", "test-seal"), ("TEST_SIGN", "test-sign"),
                        ("TEST_EVAL", "test-eval")):
        monkeypatch.setenv(name, value)
    disclosure = args["disclosure"]
    args["argv"][-1] = (
        "import json,pathlib,sys; n=len(sys.stdin.buffer.read()); "
        "pathlib.Path('score.json').write_text(json.dumps({'size': n})); "
        "print(json.dumps({'size': n}))"
    )
    policy = {
        "split_mode": "final_one_shot", "metric": {"kind": "stdout_json", "key": "size"},
        "allow": [[str(path), mode] for path, mode in args["allow"]]
                 + [[str(args["cwd"]), "readwrite"]],
        "lockbox": {
            "vault_dir": str(args["guard"].vault_dir), "holdout_id": "final",
            "claim_key": disclosure["claim_key"], "producer": disclosure["producer"],
            "signed_gate_receipt": disclosure["signed_gate_receipt"],
            "credentials_env": {"seal_key": "TEST_SEAL", "gate_signing_key": "TEST_SIGN",
                                "evaluator_token": "TEST_EVAL"},
        },
    }
    manifest = {"version": 1, "inputs": {"dataset_schema": "s", "dataset_cutoff": "c",
                                       "checkpoint": None},
                "stages": [{"id": "score", "role": "score", "argv": args["argv"],
                            "outputs": ["score.json"], "external_score": policy}]}
    result = run_stage_dag(manifest, args["cwd"], tmp_path / "journal")
    assert result["score"]["status"] == "succeeded"
    assert json.loads((args["cwd"] / "score.json").read_text()) == {"size": 7}
