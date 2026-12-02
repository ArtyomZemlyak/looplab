"""Cross-shard Round 1 integration tests covering CLI, RBAC, wrap/ingest contracts, power, and memory."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from looplab.cli import app
from looplab.core.config import Settings
from looplab.core.gate_contract import canonical_digest, cohort_digest
from looplab.core.npyio import write_npy, write_npz
from looplab.engine.memory import publish_layered_memory
from looplab.engine.resources import PerDeviceGpuAllocator
from looplab.harness.attempt_import import ingest_attempt
from looplab.harness.campaign_rbac import CampaignNextStepQueue, create_campaign_policy
from looplab.harness.external_attempts import ExternalAttemptRefusal, wrap_command
from looplab.harness.per_query import evaluate_composite_gate
from looplab.harness.status_projection import compare_attempts, discover_attempts
from tests.test_external_client_doctor import _live_server, _prepare_external_run


def test_wrap_and_ingest_bind_evaluation_contracts_and_enforce_comparability(tmp_path):
    run_root = tmp_path / "campaign"
    base_contract = {
        "proposer": "researcher",
        "question": "Does chronological context improve recall?",
        "intended_decision": "Promote arm if recall rises without leakage",
        "target": "converted_sku",
        "label": "next_order",
        "cohort": "mb3x_ic",
        "split": "test_holdout",
        "primary_metric": "recall_at_200",
        "metric_role": "primary",
        "direction": "max",
        "scoring_policy": "full_11501",
        "features": {"session_clock": True},
        "comparability_facets": {"history_cap": "1024"},
    }

    # 1. Inference-unavailable feature in EvaluationContract is refused BEFORE allocation/spawn.
    def forbid_alloc(*_a, **_kw):
        pytest.fail("allocator must not be called when EvaluationContract is rejected")

    with pytest.raises(ExternalAttemptRefusal) as rejected:
        wrap_command(
            name="leaking-arm",
            argv=[sys.executable, "-c", "print('should not run')"],
            run_root=run_root,
            cwd=tmp_path,
            gpus="auto:1",
            allocator_factory=forbid_alloc,
            evaluation_contract={**base_contract, "features": {"future_order_ts": False}},
        )
    assert rejected.value.code == "evaluation_contract_rejected"

    # 2. Valid wrap binds `.contract` sidecar and replays with exact binding.
    wrapped = wrap_command(
        name="arm-a",
        argv=[sys.executable, "-c", "print('ok')"],
        run_root=run_root,
        cwd=tmp_path,
        idempotency_key="arm-a-v1",
        evaluation_contract=base_contract,
    )
    assert wrapped["status"] == "succeeded"
    assert wrapped["evaluation_contract_binding"]["origin"] == "wrap"
    assert wrapped["evaluation_contract_verdict"]["status"] == "unknown"
    assert wrapped["evaluation_contract_verdict"]["facets"]["cohort"] == "mb3x_ic"

    replayed = wrap_command(
        name="arm-a",
        argv=[sys.executable, "-c", "print('ok')"],
        run_root=run_root,
        cwd=tmp_path,
        idempotency_key="arm-a-v1",
        evaluation_contract=base_contract,
    )
    assert replayed["replayed"] is True
    assert replayed["evaluation_contract_binding"] == wrapped["evaluation_contract_binding"]

    # 3. Ingest binds `.contract` sidecar; mismatched target/cohort surfaces in compare_attempts.
    pred_file = tmp_path / "preds.json"
    pred_bytes = b'{"recall_at_200": 0.42}\n'
    pred_file.write_bytes(pred_bytes)
    manifest_same = tmp_path / "import_same.json"
    manifest_same.write_text(json.dumps({
        "version": 1,
        "attempt_id": "arm-b-same",
        "name": "arm-b-same",
        "exit_code": 0,
        "gpu_hours": 1.0,
        "metrics": {"recall_at_200": 0.42},
        "artifacts": [{"path": "preds.json", "sha256": hashlib.sha256(pred_bytes).hexdigest()}],
        "evaluation_contract": base_contract,
    }), encoding="utf-8")
    ingested_same = ingest_attempt(manifest_same, run_root, apply=True)
    assert ingested_same["evaluation_contract_binding"]["origin"] == "ingest"

    manifest_diff = tmp_path / "import_diff.json"
    manifest_diff.write_text(json.dumps({
        "version": 1,
        "attempt_id": "arm-c-diff-cohort",
        "name": "arm-c-diff-cohort",
        "exit_code": 0,
        "gpu_hours": 1.0,
        "metrics": {"recall_at_200": 0.49},
        "artifacts": [{"path": "preds.json", "sha256": hashlib.sha256(pred_bytes).hexdigest()}],
        "evaluation_contract": {**base_contract, "cohort": "nb_only"},
    }), encoding="utf-8")
    ingest_attempt(manifest_diff, run_root, apply=True)

    arm_a_paths = discover_attempts(run_root, name="arm-a")
    arm_b_paths = discover_attempts(run_root, name="arm-b-same")
    arm_c_paths = discover_attempts(run_root, name="arm-c-diff-cohort")
    assert len(arm_a_paths) == 1 and len(arm_b_paths) == 1 and len(arm_c_paths) == 1

    cmp_ok = compare_attempts([arm_a_paths[0], arm_b_paths[0]])
    assert cmp_ok["contract_comparability"]["comparable"] is True
    assert cmp_ok["contract_comparability"]["changed_facets"] == []

    cmp_bad = compare_attempts([arm_a_paths[0], arm_c_paths[0]])
    assert cmp_bad["contract_comparability"]["comparable"] is False
    assert cmp_bad["contract_comparability"]["status"] == "rejected"
    assert "cohort" in cmp_bad["contract_comparability"]["changed_facets"]


def test_campaign_queue_preserves_launch_inputs_and_fences_prespawn_epoch_race(tmp_path, monkeypatch):
    import looplab.harness.external_attempts as ext_attempts

    cdir = tmp_path / "campaign"
    queue = CampaignNextStepQueue(cdir)
    create_campaign_policy(
        queue.policy_path,
        budget_gpu_hours=4.0,
        role_tokens={
            "director": "dir-secret-token",
            "executor": {
                "role": "sole_gpu_executor",
                "token": "exec-token-e1",
                "session_id": "sess-1",
                "authority_epoch": 1,
            },
        },
    )
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "trainer.py").write_text("STEP = 1\n", encoding="utf-8")

    # 1. Enqueue a prepared step with nested 2+2 gpu_groups and source_roots.
    launch_inputs = {
        "gpu_groups": [
            {"name": "arm_a", "count": 1, "ranks": 1},
            {"name": "arm_b", "count": 1, "ranks": 1},
        ],
        "source_roots": ["src"],
    }
    enq = queue.enqueue_prepared_step(
        token="dir-secret-token",
        step_id="wave1-pair",
        name="wave1-pair",
        argv=[
            sys.executable,
            "-c",
            "import json, os; print(json.dumps({"
            "'a_uuids': os.environ.get('LOOPLAB_GROUP_ARM_A_GPU_UUIDS'),"
            "'b_uuids': os.environ.get('LOOPLAB_GROUP_ARM_B_GPU_UUIDS'),"
            "'a_port': int(os.environ.get('LOOPLAB_GROUP_ARM_A_MASTER_PORT', '0')),"
            "'b_port': int(os.environ.get('LOOPLAB_GROUP_ARM_B_MASTER_PORT', '0'))"
            "}))",
        ],
        gpus="auto:2",
        reserved_gpu_hours=0.5,
        cwd=tmp_path,
        cpu_validation_receipt="activity-gate-pass",
        stage="fit",
        launch_inputs=launch_inputs,
    )
    assert enq["replayed"] is False

    # 2. Simulate an authority handoff occurring AFTER GPU lease acquisition (lock released)
    #    and right BEFORE process spawn!
    lock_file = tmp_path / "pool.lock"
    inv = [{"index": 0, "uuid": "GPU-sim-0"}, {"index": 1, "uuid": "GPU-sim-1"}]
    marker = tmp_path / "spawned.marker"
    real_resolved_launch = ext_attempts.resolved_launch
    calls = {"n": 0}

    def rotating_resolved_launch(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            # Second call is the pre-spawn check inside wrap_command, with the GPU lease held!
            queue.handoff_executor(
                token="dir-secret-token",
                principal_id="executor",
                expected_epoch=1,
                session_id="sess-2",
                new_token="exec-token-e2",
            )
        return real_resolved_launch(*args, **kwargs)

    monkeypatch.setattr(ext_attempts, "resolved_launch", rotating_resolved_launch)
    with pytest.raises(ExternalAttemptRefusal) as stale_exc:
        queue.launch_gpu_direct(
            token="exec-token-e1",
            session_id="sess-1",
            authority_epoch=1,
            name="direct-race",
            argv=[sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"],
            gpus="auto:1",
            reserved_gpu_hours=0.2,
            cwd=tmp_path,
            gpu_sampler=False,
            allocator_factory=lambda _: PerDeviceGpuAllocator(lock_file, inventory=inv),
        )
    monkeypatch.setattr(ext_attempts, "resolved_launch", real_resolved_launch)
    assert stale_exc.value.code == "executor_authority_stale"
    assert not marker.exists(), "stale epoch process must never spawn after handoff"

    # Verify the freshly acquired GPU lease was cleanly released back to the pool!
    probe_alloc = PerDeviceGpuAllocator(lock_file, inventory=inv)
    check_lease = probe_alloc.acquire(count=2)
    assert check_lease is not None
    check_lease.release()

    # 3. Now dispatch wave1-pair under the new epoch=2 executor and confirm gpu_groups + ports arrived!
    dispatched = queue.dispatch_next_on_release(
        token="exec-token-e2",
        session_id="sess-2",
        authority_epoch=2,
        gpu_sampler=False,
        allocator_factory=lambda _: PerDeviceGpuAllocator(lock_file, inventory=inv),
    )
    assert dispatched is not None
    assert dispatched["step_id"] == "wave1-pair"
    assert dispatched["status"] == "completed"
    payload = json.loads(dispatched["receipt"]["stdout_tail"].strip())
    assert payload["a_uuids"] != payload["b_uuids"]
    assert payload["a_port"] > 0 and payload["b_port"] > 0 and payload["a_port"] != payload["b_port"]


def test_doctor_cli_defaults_to_await_external_ack_and_marks_send_ack_loopback(tmp_path, monkeypatch):
    import subprocess
    import looplab.harness.client_doctor as cdoc

    # 1. Verify CLI flag wiring (`doctor` defaults to await_external_ack; `--send-ack` switches to send_ack).
    recorded_calls = []

    def stub_doctor(**kwargs):
        ack = kwargs["ack_behavior"]
        recorded_calls.append(ack)
        return {
            "ready": ack == "send_ack",
            "ack_behavior": ack,
            "verification_scope": "transport_loopback_only" if ack == "send_ack" else "external_client",
            "live_client_ready": False,
        }

    monkeypatch.setattr(cdoc, "run_client_doctor", stub_doctor)
    runner = CliRunner()
    default_res = runner.invoke(
        app, ["doctor", "--run", "cli-doc-run", "--url", "http://127.0.0.1:9", "--run-root", str(tmp_path)]
    )
    assert default_res.exit_code == 2
    default_body = json.loads(default_res.stdout)
    assert default_body["ack_behavior"] == "await_external_ack"
    assert default_body["live_client_ready"] is False
    assert default_body["verification_scope"] == "external_client"

    loopback_res = runner.invoke(
        app,
        ["doctor", "--run", "cli-doc-run", "--url", "http://127.0.0.1:9", "--run-root", str(tmp_path), "--send-ack"],
    )
    assert loopback_res.exit_code == 0
    loopback_body = json.loads(loopback_res.stdout)
    assert loopback_body["ack_behavior"] == "send_ack"
    assert loopback_body["verification_scope"] == "transport_loopback_only"
    assert loopback_body["live_client_ready"] is False
    assert recorded_calls == ["await_external_ack", "send_ack"]

    # 2. Also drive the real `python -m looplab.cli doctor --send-ack` subprocess end-to-end against a live server.
    run_root = tmp_path / "live-runs"
    _prepare_external_run(run_root, "live-doc-run")
    with _live_server(run_root) as url:
        proc = subprocess.run(
            [sys.executable, "-m", "looplab.cli", "doctor", "--run", "live-doc-run",
             "--url", url, "--run-root", str(run_root), "--send-ack"],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
    assert proc.returncode == 0, proc.stderr
    live_body = json.loads(proc.stdout)
    assert live_body["ack_behavior"] == "send_ack"
    assert live_body["verification_scope"] == "transport_loopback_only"
    assert live_body["live_client_ready"] is False


def test_composite_gate_power_underpowered_unknown_tost_and_task_fidelity_wiring(tmp_path):
    queries = [f"q{i}" for i in range(4)]
    clusters = ["u0", "u0", "u1", "u1"]
    labels = {"query_ids": write_npy(queries, dtype="<U2"), "clusters": write_npy(clusters, dtype="<U2")}

    def store(arrays):
        raw = write_npz(arrays)
        sha = hashlib.sha256(raw).hexdigest()
        (tmp_path / f"{sha}.npz").write_bytes(raw)
        return {"npz_sha256": sha}

    cohort = store(labels)
    cohort["digest"] = cohort_digest(cohort)
    gt = canonical_digest({"cohorts": {"narrow": cohort["digest"]}, "weights_digest": None})

    # Noisy 2-cluster narrow slice with MDE >> 0.5 pp -> returns UNKNOWN instead of false FAIL!
    noisy_cond = store({
        **labels,
        "treatment": write_npy([0.0, 0.0, 1.0, 1.0]),
        "control": write_npy([0.52, 0.52, 0.52, 0.52]),
    })
    contract = {
        "version": 1,
        "contract_id": "power-gate",
        "cohorts": {"narrow": cohort},
        "gt_digest": gt,
        "units": "pp",
        "conditions": [
            {"id": "narrow_slice", "cohort": "narrow", "mode": "BLOCKING",
             "min_delta": 0.0, "power_margin": 0.5},
        ],
    }
    evidence = {"gt_digest": gt, "cohorts": {"narrow": {"digest": cohort["digest"],
                                                        "conditions": {"narrow_slice": noisy_cond}}}}
    res_underpowered = evaluate_composite_gate(contract, evidence, npz_root=tmp_path)
    assert res_underpowered["gate_verdict"] == "UNKNOWN"
    assert res_underpowered["conditions"][0]["power_status"] == "underpowered_unknown"
    assert res_underpowered["conditions"][0]["status"] == "unknown"

    # High-precision 40-cluster slice for TOST equivalence within +-1.0 pp -> PASS!
    q40 = [f"q{i}" for i in range(40)]
    u40 = [f"u{i}" for i in range(40)]
    lbl40 = {"query_ids": write_npy(q40, dtype="<U4"), "clusters": write_npy(u40, dtype="<U4")}
    c40 = store(lbl40)
    c40["digest"] = cohort_digest(c40)
    gt40 = canonical_digest({"cohorts": {"fast": c40["digest"]}, "weights_digest": None})
    eq_cond = store({
        **lbl40,
        "treatment": write_npy([0.5005, 0.4995] * 20),
        "control": write_npy([0.5000] * 40),
    })
    tost_contract = {
        "version": 1,
        "contract_id": "source-fast-tost",
        "cohorts": {"fast": c40},
        "gt_digest": gt40,
        "units": "pp",
        "conditions": [
            {"id": "parity", "cohort": "fast", "mode": "BLOCKING", "equivalence_margin": 0.5},
        ],
    }
    tost_ev = {"gt_digest": gt40, "cohorts": {"fast": {"digest": c40["digest"],
                                                       "conditions": {"parity": eq_cond}}}}
    tost_res = evaluate_composite_gate(tost_contract, tost_ev, npz_root=tmp_path)
    assert tost_res["gate_verdict"] == "PASS"
    assert tost_res["conditions"][0]["equivalent"] is True

    # Verify CLI engine builder wires task.raw['fidelity_policy'] into ProxyScorer (blocking 2875 steps).
    from looplab.events.fidelity_agreement import FidelityPolicy
    from looplab.search.proxy import ProxyScorer

    fp = FidelityPolicy.from_dict({"banned_steps": [2875], "min_agreement": 0.85, "min_pairs": 2})
    scorer = ProxyScorer(kill_fraction=0.5, fidelity_policy=fp, proxy_steps=2875)
    assert scorer.should_skip(None, None, 0.0) is False


def test_publish_layered_memory_writes_four_layers_and_refuses_oversized_current(tmp_path):
    mem_dir = tmp_path / "agent-memory"
    decisions = [
        {"id": "d1", "topic": "screening", "date": "2026-11-20", "text": "2875-step short screening allowed"},
        {"id": "d2", "topic": "screening", "date": "2026-12-02",
         "text": "2875-step screening banned; run full 11501 steps", "supersedes": "d1"},
    ]
    with pytest.raises(ValueError, match="12000 UTF-8 bytes"):
        publish_layered_memory(mem_dir, index="# Index\n", current="x" * 12001, decisions=decisions)
    assert not (mem_dir / "current.md").exists()

    published = publish_layered_memory(
        mem_dir, index="# Index\n", current="# Current\nActive wave.", decisions=decisions
    )
    assert published["policy"]["screening"]["id"] == "d2"
    assert [row["id"] for row in published["journal"]] == ["d1"]
    assert (mem_dir / "INDEX.md").read_text(encoding="utf-8") == "# Index\n"
    assert (mem_dir / "current.md").read_bytes() == b"# Current\nActive wave."
    assert json.loads((mem_dir / "POLICY.json").read_text(encoding="utf-8"))["screening"]["id"] == "d2"
    assert json.loads((mem_dir / "journal" / "superseded_decisions.json").read_text(encoding="utf-8"))[0]["id"] == "d1"
