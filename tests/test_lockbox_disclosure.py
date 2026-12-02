"""Acceptance and regression tests for the Lockbox Disclosure Guard (OPEN-86-16, C4/C5 fixes)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys

import anyio
import pytest

from looplab.adapters.repo_task import EvalSpec, RepoTask
from looplab.core.gate_contract import canonical_digest, cohort_digest, evaluate_gate_contract
from looplab.core.lockbox import (
    LockboxAccessDenied,
    LockboxDisclosureGuard,
    probe_training_lockbox_isolation,
    run_under_training_lockbox_fence,
    sign_dev_gate_receipt,
    sign_lockbox_override,
)
from looplab.core.models import Idea
from looplab.events.invalidation import node_evidence, revoke_evidence
from looplab.events.replay import fold
from looplab.trust import paired
from tests.factories import make_engine

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "repo_fixture"


def _setup_guard(tmp_path):
    vault = tmp_path / "lockbox_vault"
    raw_holdout = tmp_path / "raw_post_cutoff_holdout.jsonl"
    raw_holdout.write_bytes(b'{"query_id": 1, "target": 42}\n{"query_id": 2, "target": 99}\n')
    guard = LockboxDisclosureGuard(
        vault,
        seal_key="vault-master-seal-secret",
        gate_signing_key="dev-gate-hmac-secret",
        evaluator_token="lockbox-evaluator-only-token",
        override_signing_key="director-override-hmac-secret",
    )
    sealed = guard.seal_holdout(
        holdout_id="sealed-14d-holdout",
        source_file=raw_holdout,
        remove_plaintext_source=True,
    )
    assert not raw_holdout.exists()
    return guard, vault, sealed


def test_dev_gate_failure_or_training_principal_is_denied_file_access_before_read(tmp_path):
    guard, vault, _ = _setup_guard(tmp_path)
    producer = {
        "producer_id": "node:7:0",
        "weights_sha256": hashlib.sha256(b"candidate-weights-v1").hexdigest(),
    }

    # 1. Kernel isolation must block the read where available; unsupported hosts fail closed.
    if probe_training_lockbox_isolation()["os_isolation_available"]:
        probe = run_under_training_lockbox_fence(
            vault,
            [
                sys.executable,
                "-c",
                f"open({str(vault / 'disclosure_state.json')!r}, 'rb').read()",
            ],
        )
        assert probe.returncode != 0
    else:
        with pytest.raises(LockboxAccessDenied) as denied_isolation:
            run_under_training_lockbox_fence(
                vault,
                [sys.executable, "-c", f"open({str(vault / 'disclosure_state.json')!r}, 'rb').read()"],
            )
        assert denied_isolation.value.code == "isolation_unavailable"

    read_calls = []

    def counting_scorer(data: bytes) -> dict:
        read_calls.append(len(data))
        return {"recall_at_20": 0.31}

    pass_receipt = sign_dev_gate_receipt(
        gate_signing_key="dev-gate-hmac-secret",
        producer_id=producer["producer_id"],
        producer_sha256=producer["weights_sha256"],
        holdout_id="sealed-14d-holdout",
        gate_verdict="PASS",
        contract_digest="1" * 64,
        evidence_digest="2" * 64,
    )

    with pytest.raises(LockboxAccessDenied, match="forbidden") as denied_principal:
        guard.disclose_and_score_once(
            claim_key="claim-train-attempt",
            principal="training",
            evaluator_token="lockbox-evaluator-only-token",
            producer=producer,
            holdout_id="sealed-14d-holdout",
            signed_gate_receipt=pass_receipt,
            scorer_fn=counting_scorer,
        )
    assert denied_principal.value.code == "principal_forbidden"
    assert read_calls == []

    # 2. Dev Composite Gate FAIL or UNKNOWN or invalidated producer is denied BEFORE reading holdout.
    for bad_verdict in ("FAIL", "UNKNOWN"):
        bad_receipt = sign_dev_gate_receipt(
            gate_signing_key="dev-gate-hmac-secret",
            producer_id=producer["producer_id"],
            producer_sha256=producer["weights_sha256"],
            holdout_id="sealed-14d-holdout",
            gate_verdict=bad_verdict,
            contract_digest="1" * 64,
            evidence_digest="2" * 64,
        )
        with pytest.raises(LockboxAccessDenied, match="PASS") as denied_gate:
            guard.disclose_and_score_once(
                claim_key=f"claim-{bad_verdict.lower()}",
                principal="lockbox_evaluator",
                evaluator_token="lockbox-evaluator-only-token",
                producer=producer,
                holdout_id="sealed-14d-holdout",
                signed_gate_receipt=bad_receipt,
                scorer_fn=counting_scorer,
            )
        assert denied_gate.value.code == "dev_gate_not_passed"
        assert read_calls == []

    with pytest.raises(LockboxAccessDenied, match="invalidated") as denied_revoked:
        guard.disclose_and_score_once(
            claim_key="claim-revoked",
            principal="lockbox_evaluator",
            evaluator_token="lockbox-evaluator-only-token",
            producer=producer,
            holdout_id="sealed-14d-holdout",
            signed_gate_receipt=pass_receipt,
            scorer_fn=counting_scorer,
            invalidated_subjects={producer["producer_id"]},
        )
    assert denied_revoked.value.code == "producer_invalidated"
    assert read_calls == []


@pytest.mark.skipif(
    not probe_training_lockbox_isolation()["os_isolation_available"],
    reason="Linux Landlock LSM unavailable on this kernel",
)
def test_os_level_fence_blocks_python_S_python_I_native_cat_openat_and_inherited_fds(tmp_path):
    """P1-01 regression: python -S, python -I, native binaries, dirfd openat, and parent descriptors
    cannot read the lockbox vault, while legitimate scratch/workdir writes still succeed."""
    _guard, vault, _ = _setup_guard(tmp_path)
    state_file = str(vault / "disclosure_state.json")
    work = tmp_path / "workdir"
    work.mkdir()

    # 1. python -S (skips sitecustomize.py)
    res_s = run_under_training_lockbox_fence(
        vault,
        [sys.executable, "-S", "-c", f"open({state_file!r}, 'rb').read()"],
        cwd=work,
    )
    assert res_s.returncode != 0

    # 2. python -I (isolated mode ignores PYTHONPATH)
    res_i = run_under_training_lockbox_fence(
        vault,
        [sys.executable, "-I", "-c", f"open({state_file!r}, 'rb').read()"],
        cwd=work,
    )
    assert res_i.returncode != 0

    # 3. Native child process (/bin/cat)
    cat_bin = shutil.which("cat")
    if cat_bin:
        res_cat = run_under_training_lockbox_fence(vault, [cat_bin, state_file], cwd=work)
        assert res_cat.returncode != 0

    # 4. Directory-descriptor openat attempt
    res_openat = run_under_training_lockbox_fence(
        vault,
        [
            sys.executable,
            "-S",
            "-c",
            f"import os; d = os.open({str(vault)!r}, os.O_RDONLY); os.open('disclosure_state.json', os.O_RDONLY, dir_fd=d)",
        ],
        cwd=work,
    )
    assert res_openat.returncode != 0

    # 5. Parent open file descriptor is NOT inherited (`close_fds=True`)
    leaked_fd = os.open(state_file, os.O_RDONLY)
    os.set_inheritable(leaked_fd, True)
    try:
        res_fd = run_under_training_lockbox_fence(
            vault,
            [sys.executable, "-S", "-c", f"import os; os.read({leaked_fd}, 64)"],
            cwd=work,
        )
        assert res_fd.returncode != 0
    finally:
        os.close(leaked_fd)

    # 5b. Sibling symlink pointing to vault or vault's parent cannot escape Landlock complement
    sym_to_vault = tmp_path / "sneaky_vault_link"
    sym_to_vault.symlink_to(vault)
    res_sym = run_under_training_lockbox_fence(
        vault,
        [sys.executable, "-S", "-c", f"open({str(sym_to_vault / 'disclosure_state.json')!r}, 'rb').read()"],
        cwd=work,
    )
    assert res_sym.returncode != 0

    # 6. Legitimate workdir and tempfile writes succeed cleanly under Landlock
    res_ok = run_under_training_lockbox_fence(
        vault,
        [
            sys.executable,
            "-S",
            "-c",
            "import pathlib, tempfile\n"
            "pathlib.Path('train_out.txt').write_text('ok')\n"
            "with tempfile.NamedTemporaryFile('w') as f:\n"
            "    f.write('scratch')\n",
        ],
        cwd=work,
    )
    assert res_ok.returncode == 0, res_ok.stderr
    assert (work / "train_out.txt").read_text() == "ok"

    # 7. Crowded parent directory (>200 KiB of sibling paths > Linux 128 KiB MAX_ARG_STRLEN) must not E2BIG
    crowded = tmp_path / "crowded"
    crowded_vault = crowded / "vault"
    crowded_vault.mkdir(parents=True, mode=0o700)
    crowded_secret = crowded_vault / "secret.bin"
    crowded_secret.write_bytes(b"top-secret")
    crowded_work = crowded / "work"
    crowded_work.mkdir()
    pad_suffix = "x" * 56
    for idx in range(2600):
        os.mkdir(crowded / f"sib_{idx:04d}_{pad_suffix}")
    res_crowded_ok = run_under_training_lockbox_fence(
        crowded_vault,
        [sys.executable, "-S", "-c", "print('crowded-ok')"],
        cwd=crowded_work,
    )
    assert res_crowded_ok.returncode == 0, res_crowded_ok.stderr
    assert "crowded-ok" in res_crowded_ok.stdout
    res_crowded_deny = run_under_training_lockbox_fence(
        crowded_vault,
        [sys.executable, "-S", "-c", f"open({str(crowded_secret)!r}, 'rb').read()"],
        cwd=crowded_work,
    )
    assert res_crowded_deny.returncode != 0


def test_crash_between_plaintext_read_and_commit_never_rereads_on_cold_restart(tmp_path):
    """P0-01 regression: fault injection after reading plaintext (or inside scorer_fn, or leaving
    raw `disclosing` state from SIGKILL) records durable intent beforehand and returns
    `outcome_unknown` on cold restart without ever invoking `scorer_fn` a second time."""
    guard, vault, _sealed = _setup_guard(tmp_path)
    producer = {
        "producer_id": "node:42:0",
        "weights_sha256": hashlib.sha256(b"candidate-42").hexdigest(),
    }
    receipt = sign_dev_gate_receipt(
        gate_signing_key="dev-gate-hmac-secret",
        producer_id=producer["producer_id"],
        producer_sha256=producer["weights_sha256"],
        holdout_id="sealed-14d-holdout",
        gate_verdict="PASS",
        contract_digest="3" * 64,
        evidence_digest="4" * 64,
    )

    plaintext_exposures = []

    def crashing_scorer(data: bytes) -> dict:
        assert b'"target": 42' in data
        plaintext_exposures.append(len(data))
        raise RuntimeError("simulated worker OOM after seeing plaintext")

    with pytest.raises(RuntimeError, match="simulated worker OOM"):
        guard.disclose_and_score_once(
            claim_key="claim-crash-1",
            principal="lockbox_evaluator",
            evaluator_token="lockbox-evaluator-only-token",
            producer=producer,
            holdout_id="sealed-14d-holdout",
            signed_gate_receipt=receipt,
            scorer_fn=crashing_scorer,
        )

    assert len(plaintext_exposures) == 1

    # Also simulate hard SIGKILL where state on disk was left directly in `"disclosing"` before `finally`.
    persisted = json.loads((vault / "disclosure_state.json").read_text(encoding="utf-8"))
    assert persisted["disclosures_consumed"] == 1
    assert persisted["confirmed_reads"] == 0
    persisted["status"] = "disclosing"
    persisted["claims"]["claim-crash-1"]["status"] = "disclosing"
    persisted["active_receipt"]["status"] = "disclosing"
    (vault / "disclosure_state.json").write_text(json.dumps(persisted, sort_keys=True), encoding="utf-8")

    cold_guard = LockboxDisclosureGuard(
        vault,
        seal_key="vault-master-seal-secret",
        gate_signing_key="dev-gate-hmac-secret",
        evaluator_token="lockbox-evaluator-only-token",
        override_signing_key="director-override-hmac-secret",
    )

    def never_called_scorer(_data: bytes) -> dict:
        plaintext_exposures.append(999)
        raise AssertionError("scorer_fn must NEVER run again after unsettled disclosure")

    # Retry with same claim_key -> outcome_unknown, zero new reads!
    recovered_same = cold_guard.disclose_and_score_once(
        claim_key="claim-crash-1",
        principal="lockbox_evaluator",
        evaluator_token="lockbox-evaluator-only-token",
        producer=producer,
        holdout_id="sealed-14d-holdout",
        signed_gate_receipt=receipt,
        scorer_fn=never_called_scorer,
    )
    assert recovered_same["status"] == "outcome_unknown"
    assert recovered_same["outcome_unknown"] is True
    assert recovered_same["replayed"] is True
    assert recovered_same["disclosures_consumed"] == 1
    assert recovered_same["confirmed_reads"] == 0
    assert recovered_same["physical_read_count"] == 0
    assert len(plaintext_exposures) == 1

    # Retry with a fresh claim_key for the same triple -> also outcome_unknown, zero new reads!
    recovered_other_key = cold_guard.disclose_and_score_once(
        claim_key="claim-crash-2",
        principal="lockbox_evaluator",
        evaluator_token="lockbox-evaluator-only-token",
        producer=producer,
        holdout_id="sealed-14d-holdout",
        signed_gate_receipt=receipt,
        scorer_fn=never_called_scorer,
    )
    assert recovered_other_key["status"] == "outcome_unknown"
    assert recovered_other_key["outcome_unknown"] is True
    assert recovered_other_key["disclosures_consumed"] == 1
    assert recovered_other_key["confirmed_reads"] == 0
    assert len(plaintext_exposures) == 1


def test_concurrent_claims_and_single_use_override_across_claims_and_triples(tmp_path):
    """C5-03 regression: concurrent claims execute once, and a signed override_id is consumed in the
    durable pre-read intent so it cannot be reused under another claim_key or another gate receipt."""
    guard, vault, sealed = _setup_guard(tmp_path)
    producer_a = {
        "producer_id": "node:10:0",
        "weights_sha256": hashlib.sha256(b"model-a").hexdigest(),
    }
    receipt_a = sign_dev_gate_receipt(
        gate_signing_key="dev-gate-hmac-secret",
        producer_id=producer_a["producer_id"],
        producer_sha256=producer_a["weights_sha256"],
        holdout_id="sealed-14d-holdout",
        gate_verdict="PASS",
        contract_digest="a" * 64,
        evidence_digest="b" * 64,
    )

    physical_scorer_invocations = []

    def scorer(data: bytes) -> dict:
        assert b'"target": 42' in data
        physical_scorer_invocations.append(1)
        return {"ndcg_at_10": 0.284}

    def claim_worker(key: str):
        return guard.disclose_and_score_once(
            claim_key=key,
            principal="lockbox_evaluator",
            evaluator_token="lockbox-evaluator-only-token",
            producer=producer_a,
            holdout_id="sealed-14d-holdout",
            signed_gate_receipt=receipt_a,
            scorer_fn=scorer,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(claim_worker, ["claim-1", "claim-1", "claim-2", "claim-3"]))

    assert len(physical_scorer_invocations) == 1
    assert {r["replayed"] for r in results} == {False, True}
    assert all(r["metrics"] == {"ndcg_at_10": 0.284} for r in results)
    assert all(r["epoch"] == 1 for r in results)
    assert all(r["disclosures_consumed"] == 1 and r["confirmed_reads"] == 1 for r in results)

    restarted_guard = LockboxDisclosureGuard(
        vault,
        seal_key="vault-master-seal-secret",
        gate_signing_key="dev-gate-hmac-secret",
        evaluator_token="lockbox-evaluator-only-token",
        override_signing_key="director-override-hmac-secret",
    )
    recovered = restarted_guard.disclose_and_score_once(
        claim_key="claim-after-restart",
        principal="lockbox_evaluator",
        evaluator_token="lockbox-evaluator-only-token",
        producer=producer_a,
        holdout_id="sealed-14d-holdout",
        signed_gate_receipt=receipt_a,
        scorer_fn=scorer,
    )
    assert recovered["replayed"] is True
    assert recovered["confirmed_reads"] == 1
    assert len(physical_scorer_invocations) == 1

    producer_b = {
        "producer_id": "node:11:0",
        "weights_sha256": hashlib.sha256(b"model-b").hexdigest(),
    }
    receipt_b1 = sign_dev_gate_receipt(
        gate_signing_key="dev-gate-hmac-secret",
        producer_id=producer_b["producer_id"],
        producer_sha256=producer_b["weights_sha256"],
        holdout_id="sealed-14d-holdout",
        gate_verdict="PASS",
        contract_digest="a" * 64,
        evidence_digest="c" * 64,
    )
    receipt_b2 = sign_dev_gate_receipt(
        gate_signing_key="dev-gate-hmac-secret",
        producer_id=producer_b["producer_id"],
        producer_sha256=producer_b["weights_sha256"],
        holdout_id="sealed-14d-holdout",
        gate_verdict="PASS",
        contract_digest="a" * 64,
        evidence_digest="d" * 64,
    )
    with pytest.raises(LockboxAccessDenied, match="already disclosed") as spent_err:
        restarted_guard.disclose_and_score_once(
            claim_key="claim-model-b",
            principal="lockbox_evaluator",
            evaluator_token="lockbox-evaluator-only-token",
            producer=producer_b,
            holdout_id="sealed-14d-holdout",
            signed_gate_receipt=receipt_b1,
            scorer_fn=scorer,
        )
    assert spent_err.value.code == "lockbox_already_spent"

    override = sign_lockbox_override(
        override_signing_key="director-override-hmac-secret",
        override_id="LOCKBOX-OVR-01",
        approved_by="principal-investigator",
        reason="Post-bugfix final release candidate authorized",
        producer_sha256=producer_b["weights_sha256"],
        holdout_sha256=sealed["holdout_sha256"],
        gate_receipt_sha256=receipt_b1["signed_payload_sha256"],
    )
    epoch2 = restarted_guard.disclose_and_score_once(
        claim_key="claim-model-b-authorized",
        principal="lockbox_evaluator",
        evaluator_token="lockbox-evaluator-only-token",
        producer=producer_b,
        holdout_id="sealed-14d-holdout",
        signed_gate_receipt=receipt_b1,
        scorer_fn=lambda _: {"ndcg_at_10": 0.295},
        operator_override=override,
    )
    assert epoch2["replayed"] is False
    assert epoch2["epoch"] == 2
    assert epoch2["override_id"] == "LOCKBOX-OVR-01"

    # Exact replay of the same claim_key + override returns epoch 2 without a new read.
    epoch2_replay = restarted_guard.disclose_and_score_once(
        claim_key="claim-model-b-authorized",
        principal="lockbox_evaluator",
        evaluator_token="lockbox-evaluator-only-token",
        producer=producer_b,
        holdout_id="sealed-14d-holdout",
        signed_gate_receipt=receipt_b1,
        scorer_fn=lambda _: (_ for _ in ()).throw(AssertionError("must not re-run")),
        operator_override=override,
    )
    assert epoch2_replay["replayed"] is True
    assert epoch2_replay["epoch"] == 2

    # Reusing the SAME override_id under a different claim_key (even with same producer/holdout) MUST FAIL!
    with pytest.raises(LockboxAccessDenied) as reuse_claim_err:
        restarted_guard.disclose_and_score_once(
            claim_key="claim-model-b-second-key",
            principal="lockbox_evaluator",
            evaluator_token="lockbox-evaluator-only-token",
            producer=producer_b,
            holdout_id="sealed-14d-holdout",
            signed_gate_receipt=receipt_b1,
            scorer_fn=lambda _: {"ndcg_at_10": 0.999},
            operator_override=override,
        )
    assert reuse_claim_err.value.code == "override_already_consumed"

    # Reusing with a different gate receipt fails on gate_receipt_sha256 binding / consumed check!
    with pytest.raises(LockboxAccessDenied) as reuse_gate_err:
        restarted_guard.disclose_and_score_once(
            claim_key="claim-model-b-third-key",
            principal="lockbox_evaluator",
            evaluator_token="lockbox-evaluator-only-token",
            producer=producer_b,
            holdout_id="sealed-14d-holdout",
            signed_gate_receipt=receipt_b2,
            scorer_fn=lambda _: {"ndcg_at_10": 0.999},
            operator_override=override,
        )
    assert reuse_gate_err.value.code in ("override_binding_mismatch", "override_already_consumed")


def test_versioned_reseal_is_idempotent_and_preserves_prior_blob_on_interrupted_reseal(
    tmp_path, monkeypatch
):
    """C5-09 regression: identical source reseal is a no-op; source replacement requires signed
    override, writes an immutable versioned blob first, and leaves v1 intact if metadata commit fails."""
    guard, vault, sealed_v1 = _setup_guard(tmp_path)

    # 1. Re-sealing identical bytes is idempotent (`seal_version == 1, replayed == True`).
    same_src = tmp_path / "same_holdout.jsonl"
    same_src.write_bytes(b'{"query_id": 1, "target": 42}\n{"query_id": 2, "target": 99}\n')
    replay_seal = guard.seal_holdout(holdout_id="sealed-14d-holdout", source_file=same_src)
    assert replay_seal["replayed"] is True
    assert replay_seal["seal_version"] == 1

    # 2. Re-sealing different bytes without override is refused.
    new_src = tmp_path / "new_holdout_v2.jsonl"
    new_bytes = b'{"query_id": 10, "target": 777}\n'
    new_src.write_bytes(new_bytes)
    new_sha = hashlib.sha256(new_bytes).hexdigest()
    with pytest.raises(LockboxAccessDenied) as forbidden_err:
        guard.seal_holdout(holdout_id="sealed-14d-holdout-v2", source_file=new_src)
    assert forbidden_err.value.code == "reseal_forbidden"

    # 3. Fault injection before metadata pointer flip keeps v1 intact and readable!
    reseal_ovr = sign_lockbox_override(
        override_signing_key="director-override-hmac-secret",
        override_id="RESEAL-OVR-01",
        approved_by="research-director",
        reason="Rotate post-cutoff window",
        producer_sha256="f" * 64,
        holdout_sha256=new_sha,
        holdout_id="sealed-14d-holdout-v2",
    )
    import looplab.core.lockbox as lockbox_mod
    real_write = lockbox_mod.strict_atomic_write_text

    def fail_before_pointer(path: Path, content: str):
        raise OSError("injected power loss after writing versioned blob")

    monkeypatch.setattr(lockbox_mod, "strict_atomic_write_text", fail_before_pointer)
    with pytest.raises(OSError, match="injected power loss"):
        guard.seal_holdout(
            holdout_id="sealed-14d-holdout-v2",
            source_file=new_src,
            operator_override=reseal_ovr,
        )
    monkeypatch.setattr(lockbox_mod, "strict_atomic_write_text", real_write)

    # Vault metadata still points to v1 and unseals v1 bytes cleanly!
    meta_after_crash = json.loads((vault / ".sealed" / "metadata.json").read_text(encoding="utf-8"))
    assert meta_after_crash["seal_version"] == 1
    assert meta_after_crash["holdout_sha256"] == sealed_v1["holdout_sha256"]

    # 4. Clean authorized reseal advances seal_version to 2 behind atomic pointer.
    sealed_v2 = guard.seal_holdout(
        holdout_id="sealed-14d-holdout-v2",
        source_file=new_src,
        operator_override=reseal_ovr,
    )
    assert sealed_v2["replayed"] is False
    assert sealed_v2["seal_version"] == 2
    assert len(list((vault / ".sealed" / "versions").glob("*.sealed"))) == 2


def test_interrupted_reseal_cannot_reset_one_shot_state_for_previous_holdout(tmp_path, monkeypatch):
    guard, vault, _ = _setup_guard(tmp_path)
    producer = {"producer_id": "node:old", "weights_sha256": hashlib.sha256(b"old").hexdigest()}
    receipt = sign_dev_gate_receipt(
        gate_signing_key="dev-gate-hmac-secret",
        producer_id=producer["producer_id"],
        producer_sha256=producer["weights_sha256"],
        holdout_id="sealed-14d-holdout",
        gate_verdict="PASS",
        contract_digest="1" * 64,
        evidence_digest="2" * 64,
    )
    first = guard.disclose_and_score_once(
        claim_key="claim-old-1", principal="lockbox_evaluator",
        evaluator_token="lockbox-evaluator-only-token", producer=producer,
        holdout_id="sealed-14d-holdout", signed_gate_receipt=receipt,
        scorer_fn=lambda data: {"read": len(data)},
    )
    assert first["confirmed_reads"] == 1

    new_src = tmp_path / "new_holdout.jsonl"
    new_bytes = b'{"query_id": 99, "target": 999}\n'
    new_src.write_bytes(new_bytes)
    override = sign_lockbox_override(
        override_signing_key="director-override-hmac-secret",
        override_id="RESEAL-CRASH-01", approved_by="director", reason="rotate holdout",
        producer_sha256="f" * 64, holdout_sha256=hashlib.sha256(new_bytes).hexdigest(),
        holdout_id="sealed-14d-holdout-v2",
    )
    import looplab.core.lockbox as lockbox_mod
    real_write = lockbox_mod.strict_atomic_write_text

    def fail_on_meta(path: Path, content: str):
        if path.name == "metadata.json":
            raise OSError("injected crash between state and metadata")
        return real_write(path, content)

    monkeypatch.setattr(lockbox_mod, "strict_atomic_write_text", fail_on_meta)
    with pytest.raises(OSError, match="between state and metadata"):
        guard.seal_holdout(holdout_id="sealed-14d-holdout-v2", source_file=new_src,
                           operator_override=override)
    monkeypatch.setattr(lockbox_mod, "strict_atomic_write_text", real_write)

    state = json.loads((vault / "disclosure_state.json").read_text(encoding="utf-8"))
    meta = json.loads((vault / ".sealed" / "metadata.json").read_text(encoding="utf-8"))
    assert state["seal_version"] == 2 and meta["seal_version"] == 1
    cold_guard = LockboxDisclosureGuard(
        vault, seal_key="vault-master-seal-secret", gate_signing_key="dev-gate-hmac-secret",
        evaluator_token="lockbox-evaluator-only-token",
        override_signing_key="director-override-hmac-secret",
    )
    with pytest.raises(LockboxAccessDenied) as denied:
        cold_guard.disclose_and_score_once(
            claim_key="claim-old-2", principal="lockbox_evaluator",
            evaluator_token="lockbox-evaluator-only-token", producer=producer,
            holdout_id="sealed-14d-holdout", signed_gate_receipt=receipt,
            scorer_fn=lambda _data: pytest.fail("old holdout must not be read again"),
        )
    assert denied.value.code == "vault_commit_mismatch"


def _build_passing_gate_fixture():
    cohort = {"query_ids": ["q1", "q2", "q3", "q4"], "clusters": [1, 2, 3, 4], "weights": None}
    cohort["digest"] = cohort_digest(cohort)
    gt = canonical_digest({"cohorts": {"dev": cohort["digest"]}, "weights_digest": None})
    contract = {
        "version": 1,
        "contract_id": "dev-composite-v1",
        "gt_digest": gt,
        "cohorts": {"dev": cohort},
        "conditions": [
            {
                "id": "recall_gain",
                "cohort": "dev",
                "kind": "mean",
                "direction": "max",
                "min_delta": 0.05,
                "mode": "BLOCKING",
            }
        ],
    }
    evidence = {
        "gt_digest": gt,
        "cohorts": {
            "dev": {
                "digest": cohort["digest"],
                "conditions": {
                    "recall_gain": {
                        "treatment": [0.4, 0.5, 0.45, 0.55],
                        "control": [0.2, 0.25, 0.2, 0.3],
                    }
                },
            }
        },
    }
    verdict = evaluate_gate_contract(
        contract,
        evidence,
        contrast=lambda k, v, c: paired.paired_mean_delta(v["treatment"], v["control"], c),
        holm=paired.holm,
    )
    assert verdict["gate_verdict"] == "PASS"
    return contract, evidence, verdict


def test_engine_sealed_holdout_enforces_composite_gate_and_invalidation_ledger_end_to_end(
    tmp_path, monkeypatch
):
    """P1-02 end-to-end regression: `engine/holdout.py` sealed lockbox path computes
    `evaluate_gate_contract`, reads the fresh `Invalidation Ledger` projection, denies disclosure
    when upstream/node/gate evidence is invalidated, and discloses at most once when valid."""
    monkeypatch.setenv("LOOPLAB_LOCKBOX_SEAL_KEY", "engine-seal-secret")
    monkeypatch.setenv("LOOPLAB_LOCKBOX_GATE_KEY", "engine-gate-hmac")
    monkeypatch.setenv("LOOPLAB_LOCKBOX_EVALUATOR_TOKEN", "engine-eval-token")

    scorer_dir = tmp_path / "host-scorers"
    scorer_dir.mkdir()
    scorer_prog = scorer_dir / "sealed_scorer.py"
    scorer_prog.write_text(
        "import json, os\n"
        "hp = os.environ['LOOPLAB_SEALED_HOLDOUT_PATH']\n"
        "rows = [json.loads(line) for line in open(hp, encoding='utf-8') if line.strip()]\n"
        "x = float(json.load(open('config.json', encoding='utf-8')).get('x', 0.0))\n"
        "target_mean = sum(r['target'] for r in rows) / len(rows)\n"
        "print(json.dumps({'metric': -abs(x - target_mean)}))\n",
        encoding="utf-8",
    )

    contract, gate_evidence, verdict = _build_passing_gate_fixture()

    class FixedDev:
        def implement(self, idea: Idea) -> str:
            self.last_files = {"config.json": json.dumps({"x": 70.5})}
            return ""

    # Predict deterministic node artifact digest for FixedDev (`code=""`, `files={"config.json": ...}`).
    expected_node_bytes = json.dumps(
        {"code": "", "files": {"config.json": json.dumps({"x": 70.5})}},
        sort_keys=True,
    ).encode("utf-8")
    expected_weights_sha = hashlib.sha256(expected_node_bytes).hexdigest()

    # --- Run 1: upstream evidence invalidated in EventStore BEFORE holdout_phase -> DENIED, 0 reads!
    vault_revoked = tmp_path / "vault_revoked"
    raw_revoked = tmp_path / "holdout_revoked.jsonl"
    raw_revoked.write_bytes(b'{"query_id": 1, "target": 42}\n{"query_id": 2, "target": 99}\n')
    guard_revoked = LockboxDisclosureGuard(
        vault_revoked,
        seal_key="engine-seal-secret",
        gate_signing_key="engine-gate-hmac",
        evaluator_token="engine-eval-token",
    )
    guard_revoked.seal_holdout(
        holdout_id="sealed-holdout-1", source_file=raw_revoked, remove_plaintext_source=True
    )
    signed_revoked = sign_dev_gate_receipt(
        gate_signing_key="engine-gate-hmac",
        producer_id="node:0:0",
        producer_sha256=expected_weights_sha,
        holdout_id="sealed-holdout-1",
        gate_verdict="PASS",
        contract_digest=verdict["contract_digest"],
        evidence_digest=verdict["evidence_digest"],
        evidence_refs=["upload:dev-vectors-v1"],
    )
    task_revoked = RepoTask(
        id="sealed-revoked",
        goal="maximize metric",
        direction="max",
        editable_path=str(FIXTURE),
        edit_surface=["*.json"],
        protect=["ttrain.py"],
        eval=EvalSpec(
            command=[sys.executable, "ttrain.py"],
            metric={"kind": "stdout_json", "key": "metric"},
            timeout=60,
            holdout_scorer={
                "command": [sys.executable, str(scorer_prog)],
                "timeout": 60,
                "lockbox": {
                    "vault_dir": str(vault_revoked),
                    "holdout_id": "sealed-holdout-1",
                    "gate_contract": contract,
                    "gate_evidence": gate_evidence,
                    "signed_gate_receipt": signed_revoked,
                    "evidence_refs": ["upload:dev-vectors-v1"],
                },
            },
        ),
    )
    researcher, _ = task_revoked.build_roles()
    eng_revoked = make_engine(
        tmp_path / "run_revoked",
        task=task_revoked,
        researcher=researcher,
        developer=FixedDev(),
        n_seeds=1,
        max_nodes=1,
    )
    # Withdraw the upstream dev evidence in the authoritative run log!
    revoke_evidence(eng_revoked.store, "upload:dev-vectors-v1", "corrupted dev cohort mask")
    state_revoked = anyio.run(eng_revoked.run)
    assert state_revoked.finished
    holdout_rows_rev = [e.data for e in eng_revoked.store.read_all() if e.type == "holdout_evaluated"]
    assert len(holdout_rows_rev) == 1
    assert holdout_rows_rev[0]["protocol"] == "sealed_lockbox"
    assert holdout_rows_rev[0]["lockbox_status"] == "denied:producer_invalidated"
    assert holdout_rows_rev[0]["metric"] is None
    assert state_revoked.nodes[0].holdout_metric is None
    vault_state_rev = json.loads((vault_revoked / "disclosure_state.json").read_text(encoding="utf-8"))
    assert vault_state_rev["disclosures_consumed"] == 0
    assert vault_state_rev["confirmed_reads"] == 0

    # --- Run 2: valid Dev Gate + clean Invalidation Ledger -> discloses ONCE; post-hoc gate
    # revocation in EventStore also clears `holdout_metric` on replay!
    vault_ok = tmp_path / "vault_ok"
    raw_ok = tmp_path / "holdout_ok.jsonl"
    raw_ok.write_bytes(b'{"query_id": 1, "target": 42}\n{"query_id": 2, "target": 99}\n')
    guard_ok = LockboxDisclosureGuard(
        vault_ok,
        seal_key="engine-seal-secret",
        gate_signing_key="engine-gate-hmac",
        evaluator_token="engine-eval-token",
    )
    guard_ok.seal_holdout(
        holdout_id="sealed-holdout-2", source_file=raw_ok, remove_plaintext_source=True
    )
    signed_ok = sign_dev_gate_receipt(
        gate_signing_key="engine-gate-hmac",
        producer_id=node_evidence(0, 0),
        producer_sha256=expected_weights_sha,
        holdout_id="sealed-holdout-2",
        gate_verdict="PASS",
        contract_digest=verdict["contract_digest"],
        evidence_digest=verdict["evidence_digest"],
    )
    task_ok = RepoTask(
        id="sealed-ok",
        goal="maximize metric",
        direction="max",
        editable_path=str(FIXTURE),
        edit_surface=["*.json"],
        protect=["ttrain.py"],
        eval=EvalSpec(
            command=[sys.executable, "ttrain.py"],
            metric={"kind": "stdout_json", "key": "metric"},
            timeout=60,
            holdout_scorer={
                "command": [sys.executable, str(scorer_prog)],
                "timeout": 60,
                "lockbox": {
                    "vault_dir": str(vault_ok),
                    "holdout_id": "sealed-holdout-2",
                    "gate_contract": contract,
                    "gate_evidence": gate_evidence,
                    "signed_gate_receipt": signed_ok,
                },
            },
        ),
    )
    researcher_ok, _ = task_ok.build_roles()
    eng_ok = make_engine(
        tmp_path / "run_ok",
        task=task_ok,
        researcher=researcher_ok,
        developer=FixedDev(),
        n_seeds=1,
        max_nodes=1,
    )
    state_ok = anyio.run(eng_ok.run)
    assert state_ok.finished
    holdout_rows_ok = [e.data for e in eng_ok.store.read_all() if e.type == "holdout_evaluated"]
    assert len(holdout_rows_ok) == 1
    assert holdout_rows_ok[0]["protocol"] == "sealed_lockbox"
    assert holdout_rows_ok[0]["lockbox_status"] == "disclosed"
    assert state_ok.nodes[0].holdout_metric == pytest.approx(0.0)
    vault_state_ok = json.loads((vault_ok / "disclosure_state.json").read_text(encoding="utf-8"))
    assert vault_state_ok["disclosures_consumed"] == 1
    assert vault_state_ok["confirmed_reads"] == 1

    # Revoking the gate receipt after the fact clears holdout_metric during fold!
    revoke_evidence(
        eng_ok.store,
        f"gate:{signed_ok['signed_payload_sha256']}",
        "gate receipt withdrawn after audit",
    )
    refolded = fold(eng_ok.store.read_all())
    assert refolded.nodes[0].holdout_metric is None
