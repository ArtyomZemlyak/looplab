"""Acceptance tests for Campaign RBAC and atomic Next-Step Queue (OPEN-86-14)."""
from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from looplab.engine.resources import PerDeviceGpuAllocator
from looplab.harness.campaign_rbac import (
    CampaignNextStepQueue,
    CampaignRbacRefusal,
    authenticate_campaign_action,
    create_campaign_policy,
)
from looplab.harness.external_attempts import wrap_command


def test_cpu_auditor_cannot_launch_gpu_and_prepared_queue_dispatches_exactly_once_on_release(
        tmp_path, monkeypatch):
    campaign_dir = tmp_path / "campaign"
    policy_path = campaign_dir / "campaign_policy.json"
    tokens = {
        "dir-main": {"role": "director", "token": "director-secret-token-123"},
        "exec-sole": {"role": "sole_gpu_executor", "token": "executor-secret-token-456"},
        "aud-01": {"role": "cpu_auditor", "token": "auditor-secret-token-789"},
    }
    create_campaign_policy(policy_path, role_tokens=tokens, budget_gpu_hours=2.0)
    queue = CampaignNextStepQueue(campaign_dir, policy_path=policy_path)

    # Self-declared header without a valid token or with an auditor token is rejected fail-closed.
    with pytest.raises(CampaignRbacRefusal, match="verified role token"):
        authenticate_campaign_action(
            policy_path, action="launch_gpu", token=None, declared_role_header="sole_gpu_executor"
        )
    with pytest.raises(CampaignRbacRefusal, match="disagrees with authenticated role"):
        authenticate_campaign_action(
            policy_path,
            action="read_campaign",
            token="auditor-secret-token-789",
            declared_role_header="sole_gpu_executor",
        )

    spawn_log = tmp_path / "spawns.jsonl"
    script = tmp_path / "worker.py"
    script.write_text(
        "import json, os, sys\n"
        f"with open({str(spawn_log)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'step': sys.argv[1], 'pid': os.getpid()}) + '\\n')\n",
        encoding="utf-8",
    )

    # CPU auditor cannot launch GPU directly and cannot enqueue or dispatch GPU queue items.
    with pytest.raises(CampaignRbacRefusal, match="not permitted"):
        queue.launch_gpu_direct(
            token="auditor-secret-token-789",
            name="unauthorized-gpu",
            argv=[sys.executable, str(script), "unauth"],
            run_root=campaign_dir / "runs",
            gpus="auto:1",
        )
    with pytest.raises(CampaignRbacRefusal, match="not permitted"):
        queue.enqueue_prepared_step(
            token="auditor-secret-token-789",
            step_id="step-unauth",
            name="unauth",
            argv=[sys.executable, str(script), "unauth"],
            gpus="0",
            reserved_gpu_hours=0.5,
            cpu_validation_receipt="cpu-check:pass",
        )
    assert not spawn_log.exists()

    # Director reserves 1.2 GPUh for prepared step-1; exceeding remaining 0.8 GPUh is refused.
    enqueued = queue.enqueue_prepared_step(
        token="director-secret-token-123",
        step_id="step-next-01",
        name="next-fit",
        argv=[sys.executable, str(script), "step-next-01"],
        gpus="0",
        reserved_gpu_hours=1.2,
        cwd=tmp_path,
        cpu_validation_receipt="unit-tests:42/42-pass",
    )
    assert enqueued["status"] == "queued"
    with pytest.raises(CampaignRbacRefusal, match="cannot reserve"):
        queue.enqueue_prepared_step(
            token="director-secret-token-123",
            step_id="step-over-budget",
            name="over-budget",
            argv=[sys.executable, str(script), "over"],
            gpus="0",
            reserved_gpu_hours=0.9,
            cwd=tmp_path,
            cpu_validation_receipt="unit-tests:pass",
        )

    inventory = [{"index": 0, "uuid": "GPU-fake-0"}]
    lease_path = tmp_path / "pool.lock"
    monkeypatch.setattr("looplab.runtime.sandbox.process_ownership_alive", lambda _: False)

    def make_alloc(_):
        return PerDeviceGpuAllocator(lease_path, inventory=inventory)

    # Race two concurrent dispatchers upon release of an active fit: step-next-01 must run ONCE!
    def race_dispatch():
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                queue.dispatch_next_on_release,
                token="executor-secret-token-456",
                allocator_factory=make_alloc,
            )
            f2 = pool.submit(
                queue.dispatch_next_on_release,
                token="executor-secret-token-456",
                allocator_factory=make_alloc,
            )
            return [f1.result(), f2.result()]

    dispatch_outcomes = []
    initial_fit = wrap_command(
        name="active-fit",
        argv=[sys.executable, str(script), "active-fit"],
        run_root=campaign_dir / "runs",
        gpus="0",
        cwd=tmp_path,
        allocator_factory=make_alloc,
        on_lease_released=lambda: dispatch_outcomes.extend(race_dispatch()),
    )
    assert initial_fit["status"] == "succeeded"
    non_empty = [item for item in dispatch_outcomes if item is not None]
    assert len(non_empty) == 1
    assert non_empty[0]["step_id"] == "step-next-01"

    # Simulate crash recovery where an item was persisted as `claiming` under a dead PID,
    # while its underlying idempotent receipt already completed: recovery settles without a 2nd spawn.
    queue.enqueue_prepared_step(
        token="director-secret-token-123",
        step_id="step-crash-recover",
        name="crash-fit",
        argv=[sys.executable, str(script), "step-crash-recover"],
        gpus="0",
        reserved_gpu_hours=0.5,
        cwd=tmp_path,
        cpu_validation_receipt="dry-run:pass",
    )
    # Pre-run the underlying idempotent wrap once as if the crashed dispatcher died right after spawn:
    wrap_command(
        name="crash-fit",
        argv=[sys.executable, str(script), "step-crash-recover"],
        run_root=campaign_dir / "runs",
        gpus="0",
        cwd=tmp_path,
        idempotency_key="campaign-step:step-crash-recover",
        allocator_factory=make_alloc,
    )
    state_raw = json.loads(queue.state_path.read_text(encoding="utf-8"))
    for row in state_raw["items"]:
        if row["step_id"] == "step-crash-recover":
            row["status"] = "claiming"
            row["pid"] = 99999999
            row["pid_starttime"] = 1
    queue.state_path.write_text(json.dumps(state_raw), encoding="utf-8")

    recovered = queue.dispatch_next_on_release(
        token="executor-secret-token-456",
        allocator_factory=make_alloc,
    )
    assert recovered is not None and recovered["receipt"]["replayed"] is True

    spawns = [json.loads(line)["step"] for line in spawn_log.read_text(encoding="utf-8").splitlines()]
    assert spawns == ["active-fit", "step-next-01", "step-crash-recover"]
    snap = queue.snapshot(token="auditor-secret-token-789")
    assert snap["reserved_gpu_hours"] == 0.0


def test_direct_and_queued_budget_caps_overrun_accounting_and_idempotency_conflict(
    tmp_path, monkeypatch
):
    """P1-03 + P2-06 regression: direct GPU launches go through the same reserve/settle ledger and
    bounded profile as queued launches; budget=0 refuses direct GPU launch; multi-GPU wall ceiling
    binds `reserved_gpu_hours / n_gpus`; quarantine overrun is charged and blocks subsequent work;
    re-enqueuing a step_id with modified parameters raises `idempotency_conflict`."""
    campaign_dir = tmp_path / "campaign_budget"
    policy_path = campaign_dir / "campaign_policy.json"
    tokens = {
        "dir-main": {"role": "director", "token": "director-secret-token-123"},
        "exec-sole": {"role": "sole_gpu_executor", "token": "executor-secret-token-456"},
    }
    create_campaign_policy(policy_path, role_tokens=tokens, budget_gpu_hours=0.0)
    zero_queue = CampaignNextStepQueue(campaign_dir, policy_path=policy_path)

    invoked = []
    with pytest.raises(CampaignRbacRefusal) as zero_err:
        zero_queue.launch_gpu_direct(
            token="executor-secret-token-456",
            reserved_gpu_hours=0.1,
            name="zero-budget-direct",
            argv=[sys.executable, "-c", "print('x')"],
            gpus="0",
            runner=lambda **kw: invoked.append(kw) or {"status": "succeeded", "exit_code": 0, "gpu_hours": 0.01},
        )
    assert zero_err.value.code == "budget_exceeded"
    assert invoked == []

    # Now create a 1.0 GPUh campaign and verify bounded profile (2 GPUs, 0.5 GPUh -> max 900s wall)
    # plus quarantine overrun accounting (`measured=1.5 > reserve=0.25` -> committed=1.5, overrun=1.25).
    create_campaign_policy(policy_path, role_tokens=tokens, budget_gpu_hours=1.0)
    queue = CampaignNextStepQueue(campaign_dir, policy_path=policy_path)

    enq1 = queue.enqueue_prepared_step(
        token="director-secret-token-123",
        step_id="step-overrun",
        name="fit-2gpu",
        argv=[sys.executable, "-c", "print('ok')"],
        gpus="0,1",
        reserved_gpu_hours=0.25,
        cwd=tmp_path,
        cpu_validation_receipt="cpu-smoke:ok",
    )
    assert enq1["replayed"] is False

    # Exact replay succeeds with replayed=True; modified request under same step_id conflicts!
    enq1_replay = queue.enqueue_prepared_step(
        token="director-secret-token-123",
        step_id="step-overrun",
        name="fit-2gpu",
        argv=[sys.executable, "-c", "print('ok')"],
        gpus="0,1",
        reserved_gpu_hours=0.25,
        cwd=tmp_path,
        cpu_validation_receipt="cpu-smoke:ok",
    )
    assert enq1_replay["replayed"] is True

    with pytest.raises(CampaignRbacRefusal) as conflict_err:
        queue.enqueue_prepared_step(
            token="director-secret-token-123",
            step_id="step-overrun",
            name="fit-2gpu",
            argv=[sys.executable, "-c", "print('tampered')"],
            gpus="0,1",
            reserved_gpu_hours=0.25,
            cwd=tmp_path,
            cpu_validation_receipt="cpu-smoke:ok",
        )
    assert conflict_err.value.code == "idempotency_conflict"

    captured_caps = []

    def fake_overrun_runner(**kw):
        captured_caps.append(kw.get("max_gpu_seconds_cap"))
        return {
            "status": "succeeded",
            "exit_code": 0,
            "lease_released": True,
            "gpu_hours": 1.5,
        }

    disp = queue.dispatch_next_on_release(
        token="executor-secret-token-456",
        runner=fake_overrun_runner,
    )
    assert disp is not None
    # 0.25 GPUh = 900 GPU-seconds hard cap passed to wrap_command (450s wall across 2 GPUs)!
    assert captured_caps[0] == pytest.approx(900.0)

    snap = queue.snapshot(token="director-secret-token-123")
    assert snap["committed_gpu_hours"] == pytest.approx(1.5)
    assert snap["quarantine_overrun_gpu_hours"] == pytest.approx(1.25)
    assert snap["remaining_gpu_hours"] == 0.0

    # Budget is now exhausted: neither direct GPU launch nor enqueue can proceed!
    with pytest.raises(CampaignRbacRefusal, match="cannot launch direct GPU step"):
        queue.launch_gpu_direct(
            token="executor-secret-token-456",
            reserved_gpu_hours=0.1,
            name="blocked-after-overrun",
            argv=[sys.executable, "-c", "print('no')"],
            gpus="0",
            runner=fake_overrun_runner,
        )


def test_queue_forbids_raw_secret_argv_and_resolves_credential_refs_only_in_executor(tmp_path):
    """P1-04 regression: raw secret argv is rejected before disk persistence; `{credential:name}`
    stores zero secrets in `next_step_queue.json`, renders `***` to `cpu_auditor` / `director` /
    `sole_gpu_executor` in `snapshot()`, and resolves only inside executor context."""
    campaign_dir = tmp_path / "campaign_secrets"
    policy_path = campaign_dir / "campaign_policy.json"
    tokens = {
        "dir-main": {"role": "director", "token": "director-secret-token-123"},
        "exec-sole": {"role": "sole_gpu_executor", "token": "executor-secret-token-456"},
        "aud-01": {"role": "cpu_auditor", "token": "auditor-secret-token-789"},
    }
    create_campaign_policy(policy_path, role_tokens=tokens, budget_gpu_hours=2.0)
    queue = CampaignNextStepQueue(campaign_dir, policy_path=policy_path)

    with pytest.raises(CampaignRbacRefusal) as raw_err:
        queue.enqueue_prepared_step(
            token="director-secret-token-123",
            step_id="step-raw-secret",
            name="train-secret",
            argv=["train", "--api-key", "supersecret-value-xyz"],
            gpus="0",
            reserved_gpu_hours=0.5,
            cwd=tmp_path,
            cpu_validation_receipt="cpu:ok",
        )
    assert raw_err.value.code == "secret_argv_forbidden"
    assert not queue.state_path.exists()

    enq = queue.enqueue_prepared_step(
        token="director-secret-token-123",
        step_id="step-cred-ref",
        name="train-ref",
        argv=["train", "--api-key", "{credential:service_key}"],
        credential_refs={"service_key": "EXECUTOR_ONLY_SERVICE_KEY"},
        gpus="0",
        reserved_gpu_hours=0.5,
        cwd=tmp_path,
        cpu_validation_receipt="cpu:ok",
    )
    assert "supersecret-live-999" not in json.dumps(enq)
    assert enq["argv"] == ["train", "--api-key", "***"]
    assert "claim_token" not in enq and "pid" not in enq

    disk_text = queue.state_path.read_text(encoding="utf-8")
    assert "supersecret-live-999" not in disk_text

    for role_tok in ("auditor-secret-token-789", "director-secret-token-123", "executor-secret-token-456"):
        snap = queue.snapshot(token=role_tok)
        assert snap["items"][0]["argv"] == ["train", "--api-key", "***"]
        assert "credential_refs" not in snap["items"][0]
        assert "claim_token" not in snap["items"][0]

    seen_exec_argv = []

    def spy_runner(**kw):
        seen_exec_argv.append(kw["argv"])
        return {"status": "succeeded", "exit_code": 0, "lease_released": True, "gpu_hours": 0.1}

    disp = queue.dispatch_next_on_release(
        token="executor-secret-token-456",
        executor_env={"EXECUTOR_ONLY_SERVICE_KEY": "supersecret-live-999"},
        runner=spy_runner,
    )
    assert disp is not None and disp["status"] == "completed"
    assert seen_exec_argv == [["train", "--api-key", "supersecret-live-999"]]


def test_unsettled_attempt_stays_settlement_pending_and_reconciles_once(tmp_path):
    """C5-04 regression: if runner returns `running` or terminal before `lease_released=True`,
    queue item enters `settlement_pending`, keeps `reserved_gpu_hours` locked, charges 0 to
    `committed_gpu_hours`, and charges exactly once upon reconciliation."""
    campaign_dir = tmp_path / "campaign_unsettled"
    policy_path = campaign_dir / "campaign_policy.json"
    tokens = {
        "dir-main": {"role": "director", "token": "director-secret-token-123"},
        "exec-sole": {"role": "sole_gpu_executor", "token": "executor-secret-token-456"},
    }
    create_campaign_policy(policy_path, role_tokens=tokens, budget_gpu_hours=1.0)
    queue = CampaignNextStepQueue(campaign_dir, policy_path=policy_path)

    queue.enqueue_prepared_step(
        token="director-secret-token-123",
        step_id="step-unsettled",
        name="fit-unsettled",
        argv=[sys.executable, "-c", "print('run')"],
        gpus="0",
        reserved_gpu_hours=0.8,
        cwd=tmp_path,
        cpu_validation_receipt="cpu:ok",
    )

    # Simulate crash/timeout between process exit (`status="succeeded"`) and lease release (`lease_released=False`)!
    disp = queue.dispatch_next_on_release(
        token="executor-secret-token-456",
        runner=lambda **kw: {"status": "succeeded", "exit_code": 0, "lease_released": False},
    )
    assert disp is not None and disp["status"] == "settlement_pending"
    assert disp["charged_gpu_hours"] is None

    snap_mid = queue.snapshot(token="director-secret-token-123")
    assert snap_mid["committed_gpu_hours"] == 0.0
    assert snap_mid["reserved_gpu_hours"] == pytest.approx(0.8)
    assert snap_mid["settlement_pending_gpu_hours"] == pytest.approx(0.8)
    # Remaining budget is 0.2, so reserving 0.5 is blocked while settlement_pending holds 0.8!
    with pytest.raises(CampaignRbacRefusal, match="cannot reserve"):
        queue.enqueue_prepared_step(
            token="director-secret-token-123",
            step_id="step-blocked",
            name="fit-2",
            argv=[sys.executable, "-c", "print('2')"],
            gpus="0",
            reserved_gpu_hours=0.5,
            cwd=tmp_path,
            cpu_validation_receipt="cpu:ok",
        )

    # Now write the settled receipt on disk (`lease_released=True, gpu_hours=0.35`) and reconcile twice:
    from looplab.harness.external_attempts import _digest
    rdir = campaign_dir / "runs" / "fit-unsettled" / "attempts"
    rdir.mkdir(mode=0o700, parents=True)
    rfile = rdir / f"{_digest('campaign-step:step-unsettled')[:32]}.json"
    rfile.write_text(
        json.dumps({
            "request_digest": "abc",
            "status": "succeeded",
            "exit_code": 0,
            "lease_released": True,
            "gpu_hours": 0.35,
        }),
        encoding="utf-8",
    )
    rec1 = queue.reconcile_settlements(token="executor-secret-token-456")
    rec2 = queue.reconcile_settlements(token="executor-secret-token-456")
    assert len(rec1) == 1 and rec1[0]["charged_gpu_hours"] == pytest.approx(0.35)
    assert rec2 == []
    snap_after = queue.snapshot(token="director-secret-token-123")
    assert snap_after["committed_gpu_hours"] == pytest.approx(0.35)
    assert snap_after["reserved_gpu_hours"] == 0.0
    assert snap_after["settlement_pending_gpu_hours"] == 0.0


def test_cli_wrap_integrates_campaign_rbac_and_preserves_standalone_mode(tmp_path, monkeypatch):
    """C5-06 regression: `looplab wrap` supports explicit standalone mode (`trust_scope ==
    'standalone_wrap'`) AND campaign RBAC mode (`enqueue`, `direct` with auto-dispatch, `snapshot`)."""
    from typer.testing import CliRunner
    from looplab.cli import app

    runner = CliRunner()
    script = tmp_path / "echo_step.py"
    log_file = tmp_path / "cli_steps.jsonl"
    script.write_text(
        "import json, sys\n"
        f"open({str(log_file)!r}, 'a', encoding='utf-8').write(json.dumps(sys.argv[1]) + '\\n')\n",
        encoding="utf-8",
    )

    # 1. Standalone mode (no --campaign-dir)
    res_standalone = runner.invoke(
        app,
        ["wrap", "--name", "standalone-job", "--run-root", str(tmp_path / "sruns"), "--", sys.executable, str(script), "standalone"],
    )
    assert res_standalone.exit_code == 0, res_standalone.output
    assert json.loads(res_standalone.output)["trust_scope"] == "standalone_wrap"

    # 2. Campaign mode via CLI: auditor denied, director enqueues CPU/GPU step, executor dispatches!
    cdir = tmp_path / "cli_campaign"
    create_campaign_policy(
        cdir / "campaign_policy.json",
        role_tokens={
            "dir": {"role": "director", "token": "cli-director-token-111"},
            "exec": {"role": "sole_gpu_executor", "token": "cli-executor-token-222"},
            "aud": {"role": "cpu_auditor", "token": "cli-auditor-token-333"},
        },
        budget_gpu_hours=2.0,
    )

    monkeypatch.setenv("LOOPLAB_CAMPAIGN_TOKEN", "cli-auditor-token-333")
    res_denied = runner.invoke(
        app,
        ["wrap", "--campaign-dir", str(cdir), "--name", "unauth", "--", sys.executable, str(script), "no"],
    )
    assert res_denied.exit_code != 0

    monkeypatch.setenv("LOOPLAB_CAMPAIGN_TOKEN", "cli-director-token-111")
    res_enq = runner.invoke(
        app,
        [
            "wrap",
            "--campaign-dir",
            str(cdir),
            "--campaign-mode",
            "enqueue",
            "--step-id",
            "cli-q1",
            "--name",
            "cli-queued",
            "--gpus",
            "auto:0",
            "--reserved-gpu-hours",
            "0.25",
            "--cpu-validation-receipt",
            "pytest:green",
            "--",
            sys.executable,
            str(script),
            "queued-run",
        ],
    )
    assert res_enq.exit_code == 0, res_enq.output
    assert json.loads(res_enq.output)["status"] == "queued"

    monkeypatch.setenv("LOOPLAB_CAMPAIGN_TOKEN", "cli-executor-token-222")
    res_disp = runner.invoke(
        app,
        ["wrap", "--campaign-dir", str(cdir), "--campaign-mode", "dispatch"],
    )
    assert res_disp.exit_code == 0, res_disp.output
    assert json.loads(res_disp.output)["dispatched"]["status"] == "completed"

    logged = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert logged == ["standalone", "queued-run"]
