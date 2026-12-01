"""Acceptance tests for the one-shot physically isolated Lockbox Disclosure Guard (OPEN-86-16)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import sys

import pytest

from looplab.core.lockbox import (
    LockboxAccessDenied,
    LockboxDisclosureGuard,
    run_under_training_lockbox_fence,
    sign_dev_gate_receipt,
    sign_lockbox_override,
)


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

    # 1. Physical subprocess fence blocks a training script from opening anything inside vault_dir!
    probe = run_under_training_lockbox_fence(
        vault,
        [
            sys.executable,
            "-c",
            f"open({str(vault / 'disclosure_state.json')!r}, 'rb').read()",
        ],
    )
    assert probe.returncode != 0
    assert "lockbox vault access denied to training principal" in probe.stderr

    # Even raw ciphertext on disk contains zero plaintext targets.
    # (Also guard API denies training principal before touching the sealed blob.)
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


def test_concurrent_claims_and_crash_recovery_issue_single_disclosure_and_audit_override(tmp_path):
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

    # 1. Concurrent claims for the same frozen triple execute physical read/score EXACTLY ONCE!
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

    # 2. Simulate process restart (cold guard instance on same vault_dir):
    #    re-claiming returns the persisted receipt with zero new physical reads.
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
    assert recovered["physical_read_count"] == 1
    assert len(physical_scorer_invocations) == 1

    # 3. Attempting to evaluate a SECOND model on the spent lockbox is refused without override!
    producer_b = {
        "producer_id": "node:11:0",
        "weights_sha256": hashlib.sha256(b"model-b").hexdigest(),
    }
    receipt_b = sign_dev_gate_receipt(
        gate_signing_key="dev-gate-hmac-secret",
        producer_id=producer_b["producer_id"],
        producer_sha256=producer_b["weights_sha256"],
        holdout_id="sealed-14d-holdout",
        gate_verdict="PASS",
        contract_digest="a" * 64,
        evidence_digest="c" * 64,
    )
    with pytest.raises(LockboxAccessDenied, match="already disclosed") as spent_err:
        restarted_guard.disclose_and_score_once(
            claim_key="claim-model-b",
            principal="lockbox_evaluator",
            evaluator_token="lockbox-evaluator-only-token",
            producer=producer_b,
            holdout_id="sealed-14d-holdout",
            signed_gate_receipt=receipt_b,
            scorer_fn=scorer,
        )
    assert spent_err.value.code == "lockbox_already_spent"
    assert len(physical_scorer_invocations) == 1

    # 4. Signed operator override explicitly opens epoch 2 and records an indelible audit entry.
    override = sign_lockbox_override(
        override_signing_key="director-override-hmac-secret",
        override_id="LOCKBOX-OVR-01",
        approved_by="principal-investigator",
        reason="Post-bugfix final release candidate authorized",
        producer_sha256=producer_b["weights_sha256"],
        holdout_sha256=sealed["holdout_sha256"],
    )
    epoch2 = restarted_guard.disclose_and_score_once(
        claim_key="claim-model-b-authorized",
        principal="lockbox_evaluator",
        evaluator_token="lockbox-evaluator-only-token",
        producer=producer_b,
        holdout_id="sealed-14d-holdout",
        signed_gate_receipt=receipt_b,
        scorer_fn=lambda _: {"ndcg_at_10": 0.295},
        operator_override=override,
    )
    assert epoch2["replayed"] is False
    assert epoch2["epoch"] == 2
    assert epoch2["override_id"] == "LOCKBOX-OVR-01"

    audit_events = [
        json.loads(line)["event"]
        for line in (vault / "disclosure_audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert "lockbox_disclosed" in audit_events
    assert "access_denied" in audit_events
    assert audit_events[-1] == "operator_override_disclosed"
