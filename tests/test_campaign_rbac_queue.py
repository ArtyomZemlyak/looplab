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
