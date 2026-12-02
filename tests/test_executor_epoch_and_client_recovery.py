"""CPU acceptance tests for session fences and external client recovery."""
from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest

from looplab.harness.campaign_rbac import (
    CampaignNextStepQueue,
    CampaignRbacRefusal,
    create_campaign_policy,
)
from looplab.harness.client_doctor import run_client_doctor
from looplab.harness.external_attempts import ExternalAttemptRefusal
from looplab.serve.agent_events import _append_ledger, read_outbox
from tests.test_external_client_doctor import _live_server, _prepare_external_run

DIRECTOR = "test-director-token"
AUDITOR = "test-auditor-token"
OLD = {"token": "test-executor-token-old", "session_id": "first", "authority_epoch": 1}
NEW = {"token": "test-executor-token-new", "session_id": "second", "authority_epoch": 2}


@pytest.fixture
def queue(tmp_path):
    queue = CampaignNextStepQueue(tmp_path)
    create_campaign_policy(
        queue.policy_path, budget_gpu_hours=2,
        role_tokens={
            "director": DIRECTOR,
            "cpu_auditor": AUDITOR,
            "executor": {"role": "sole_gpu_executor", **OLD},
        },
    )
    return queue


def handoff(queue, credentials=NEW):
    return queue.handoff_executor(
        token=DIRECTOR, principal_id="executor",
        expected_epoch=1, session_id=credentials["session_id"], new_token=credentials["token"],
    )


def enqueue(queue):
    queue.enqueue_prepared_step(
        token=DIRECTOR, step_id="prepared", name="prepared", argv=[sys.executable, "-V"],
        gpus="auto:1", reserved_gpu_hours=0.1, cpu_validation_receipt="cpu-pass",
    )


def receipt():
    return {"status": "succeeded", "exit_code": 0, "lease_released": True, "gpu_hours": 0.01}


def test_executor_handoff_cas_and_role_checks_precede_allocation(queue):
    enqueue(queue)

    def never_allocate(*args, **kwargs):
        pytest.fail("invalid authority reached the allocator or runner")

    with pytest.raises(CampaignRbacRefusal, match="different session"):
        handoff(queue, {**NEW, "session_id": OLD["session_id"]})
    with pytest.raises(CampaignRbacRefusal, match="not permitted"):
        queue.launch_gpu_direct(token=AUDITOR, name="audit", gpus="all", allocator_factory=never_allocate)

    def rotate(session_id):
        try:
            return handoff(queue, {**NEW, "session_id": session_id})
        except CampaignRbacRefusal as exc:
            assert exc.code == "executor_authority_stale"
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(rotate, ["second", "third"]))
    active, = [result for result in results if result]
    assert active["authority_epoch"] == 2

    for stale in (OLD, {**NEW, "session_id": active["session_id"], "authority_epoch": 1},
                  {**NEW, "session_id": "first"}):
        with pytest.raises(CampaignRbacRefusal):
            queue.dispatch_next_on_release(**stale, runner=never_allocate, allocator_factory=never_allocate)
        with pytest.raises(CampaignRbacRefusal):
            queue.launch_gpu_direct(
                **stale, name="stale", argv=[sys.executable, "-V"], gpus="all",
                runner=never_allocate, allocator_factory=never_allocate,
            )
    dispatched = queue.dispatch_next_on_release(
        **{**NEW, "session_id": active["session_id"]}, runner=lambda **kw: receipt(),
    )
    assert dispatched["status"] == "completed"
    assert queue.dispatch_next_on_release(**{**NEW, "session_id": active["session_id"]}, runner=never_allocate) is None


def test_rotation_preserves_running_lease_and_fences_release_callback(queue):
    enqueue(queue)
    acquired = Event()
    finish = Event()
    seen = []

    class FakeAllocator:
        def acquire(self, **request):
            seen.append("acquired")
            return object()

    def run(**kwargs):
        kwargs["allocator_factory"](None).acquire(count=1)
        acquired.set()
        assert finish.wait(5)
        kwargs["on_lease_released"]()
        return receipt()

    with ThreadPoolExecutor(1) as pool:
        fit = pool.submit(
            queue.launch_gpu_direct, **OLD, name="active-fit", argv=[sys.executable, "-V"],
            gpus="auto:1", reserved_gpu_hours=0.1, runner=run,
            allocator_factory=lambda _: FakeAllocator(),
        )
        try:
            assert acquired.wait(5)
            handoff(queue)
            assert queue.dispatch_next_on_release(**NEW, runner=run) is None
        finally:
            finish.set()
        outcome = fit.result(timeout=5)
    assert seen == ["acquired"]
    assert outcome["campaign_status"] == "completed"
    assert outcome["auto_dispatched"] == []
    assert queue.dispatch_next_on_release(**NEW, runner=lambda **kw: receipt())["step_id"] == "prepared"


def test_rotation_while_waiting_for_lease_never_reaches_allocator_again(queue, tmp_path):
    from looplab.engine.resources import PerDeviceGpuAllocator

    enqueue(queue)
    lock = tmp_path / "fake-pool.lock"
    allocator = PerDeviceGpuAllocator(lock, inventory=[{"index": 0, "uuid": "GPU-fake-0"}])
    held = allocator.acquire(count=1)
    assert held is not None
    acquisitions = []

    class WaitingAllocator(PerDeviceGpuAllocator):
        def acquire(self, **request):
            acquisitions.append(request)
            return super().acquire(**request)

    try:
        # A wait for the fixture's simulated device rotates authority before the next acquire.
        with pytest.raises(ExternalAttemptRefusal) as stale:
            queue.dispatch_next_on_release(
                **OLD, allocator_factory=lambda _: WaitingAllocator(lock, inventory=allocator.inventory),
                sleep=lambda _: handoff(queue), gpu_sampler=False,
            )
        assert stale.value.code == "executor_authority_stale"
        assert len(acquisitions) == 1
        assert queue.snapshot(token=DIRECTOR)["items"][0]["status"] == "queued"
    finally:
        held.release()

    outcome = queue.dispatch_next_on_release(
        **NEW, allocator_factory=lambda _: WaitingAllocator(lock, inventory=allocator.inventory),
        gpu_sampler=False,
    )
    assert outcome["status"] == "completed"
    assert outcome["receipt"]["spawned"] is True


def test_doctor_recovers_same_action_across_missed_wakeup_and_external_ack(tmp_path):
    root = tmp_path / "runs"
    run_id = "recovery"
    _prepare_external_run(root, run_id)
    with _live_server(root) as server:
        args = {"client": "codex", "run_id": run_id, "server_url": server,
                "run_root": root, "call_timeout_s": 2}
        first = run_client_doctor(**args)
        assert first["ack_behavior"] == "await_external_ack"
        assert first["signal_phase"] == "recorded"
        assert first["live_client_ready"] is False
        key = first["unfinished_action_key"]
        event_id = first["event_id"]
        saved, = (root / ".agent-events").glob("doctor-*.json")
        state = json.loads(saved.read_text())
        assert state["cursor"] == event_id
        # Simulate the client stopping after durable outbox publication but before reading its receipt.
        saved.write_text(json.dumps({**state, "cursor": -1, "signal_phase": None}))

        _append_ledger(root, {"status": "delivered", "hook": "codex", "event_ids": [event_id], "runs": [run_id]})
        missed = run_client_doctor(**args)
        assert missed["signal_phase"] == "delivered"
        assert missed["unfinished_action_key"] == key

        url = f"{server}/api/runs/{run_id}/agent-event-ack"
        body = {"expected_generation": first["generation"], "event_id": event_id,
                "recipient": "codex", "disposition": "acknowledged"}
        assert httpx.post(url, json={**body, "action_id": "early-effect", "phase": "effect_started",
                                    "evidence_ref": "attempt:1"}).status_code == 409
        assert httpx.post(url, json={**body, "action_id": "external-ack"}).status_code == 200
        acked = run_client_doctor(**args)
        assert acked["signal_phase"] == "external_acked"
        assert not acked["live_client_ready"]
        assert acked["unfinished_action_key"] == key

        for phase in ("working_observed", "effect_started"):
            observation = {**body, "action_id": phase, "phase": phase, "evidence_ref": f"client:{phase}"}
            first_response = httpx.post(url, json=observation)
            assert first_response.status_code == 200
            assert httpx.post(url, json=observation).json() == first_response.json()
            observed = run_client_doctor(**args)
            assert observed["signal_phase"] == phase
            assert observed["live_client_ready"]
        assert observed["unfinished_action_key"] is None
        assert run_client_doctor(**args)["event_id"] == event_id
        handoffs = read_outbox(root, run_id=run_id, kinds=["agent_handoff"])["events"]
        assert [row["action_id"] for row in handoffs] == [key]

        loopback = run_client_doctor(**args, ack_behavior="send_ack")
        assert loopback["ready"]
        assert loopback["verification_scope"] == "transport_loopback_only"
        assert not loopback["live_client_ready"]
