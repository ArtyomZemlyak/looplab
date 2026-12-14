"""Integration tests for the live authority consumer and its restart boundaries."""

from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Never

import psutil
import pytest
import yaml

from looplab.adapters.compute.accelerators import CPUProvider, LocalInventoryProvider
from looplab.adapters.delivery.mlflow_sink import FileTracker
from looplab.adapters.delivery.outbox_publisher import (
    ApprovalSelection, PublicationDraft, PublicationPhase, PublicationPreview, PublicationStatus,
)
from looplab.blades import parse_manifest
from looplab.blades.registry import CRON, EVERY_NODES, EVERY_SECONDS
from looplab.bootstrap import LocalRuntime, build_local_runtime
from looplab.protocol import commands as c, dto as d
from looplab.runtime import RuntimeSupervisor, SupervisorTickReport


OWNER = d.AccessContext("operator", "local", "operator-session", role="owner")
RUNNER = d.AccessContext("runtime", "local", "runtime-session", capabilities=(
    "read", "outbox:deliver", "compute:place", "compute:observe",
))
CONTRACT = d.EvalContract("eval", "scorer-closure", "release", "score")
UTC = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
POLL = Event()


@pytest.fixture
def local(tmp_path: Path) -> Iterator[LocalRuntime]:
    inventory = LocalInventoryProvider(CPUProvider(core_count=2, ram_mib=1024), accelerators=())
    with build_local_runtime(
        tmp_path / "state", volatile_demo=True, inventory_provider=inventory, install_packs=False,
    ) as runtime:
        runtime.authority._clock = lambda: UTC
        yield runtime


@pytest.fixture
def supervisor(local: LocalRuntime) -> Iterator[RuntimeSupervisor]:
    runtime = RuntimeSupervisor.from_runtime(local, RUNNER, utcnow=lambda: UTC, poll_interval_s=0.01)
    try:
        yield runtime
    finally:
        assert runtime.stop(timeout_s=10)


def _start(local: LocalRuntime) -> d.PolicySnapshot:
    receipt = local.service.start(c.StartCommand(
        create_spec=c.CreateStudySpec("study", "task"), domain="recsys",
        protocol=c.ProtocolSpec(eval_contracts=(CONTRACT,)),
    ), OWNER)
    assert receipt.error is None, receipt.error
    return d.PolicySnapshot(local.authority.snapshot(d.AuthorityQuery("local"), OWNER).revisions[0])


def _submit(local: LocalRuntime, cwd: Path, *steps: tuple[str, str]) -> tuple[d.StageRun, ...]:
    stages = tuple(d.StageSpec(
        name, "fit", ("bash", "-c", script), str(cwd), (steps[index - 1][0],) if index else (),
    ) for index, (name, script) in enumerate(steps))
    receipt = local.service.submit(c.SubmitExperiment(
        "study", c.ExperimentPayload("exp", "attempt", "bash arm", "eval", "src", "cfg", stages),
    ), OWNER)
    assert receipt.error is None, receipt.error
    return receipt.response["stages"]


def _snapshot(local: LocalRuntime) -> d.AuthoritySnapshot:
    return local.authority.snapshot(d.AuthorityQuery("local", "study"), OWNER)


def _outbox(local: LocalRuntime) -> tuple[d.OutboxItem, ...]:
    return local.authority.pending_outbox(OWNER, expected_incarnation=local.authority.health().store_incarnation_id)


def _until(predicate: Callable[[], bool], *, tick: Callable[[], SupervisorTickReport] | None = None) -> None:
    until = monotonic() + 20
    while monotonic() < until:
        if tick is not None:
            result = tick()
            assert not result.errors, result.errors
        if predicate():
            return
        POLL.wait(0.01)
    pytest.fail("The runtime did not reach the expected state")


def _add_blade(
    local: LocalRuntime, policy: d.PolicySnapshot, run: Callable[[d.TaskEnvelope], d.AcceptanceReceipt],
    *, on: Mapping[str, object],
) -> None:
    manifest = parse_manifest(yaml.safe_dump({
        "api_version": "looplab.blade/v1", "id": "runtime.observer", "version": "1.0.0", "kind": "validator",
        "on": on, "blocks": [], "enforcement": "async",
        "origin": {"type": "incident", "ref": "issue:runtime-observation"},
        "selftest": {"positive": [{"input": {"bad": True}, "expected": "fail"}],
                     "negative": [{"input": {"bad": False}, "expected": "pass"}]},
        "implementation": {"adapter": "python-pure", "entry": "example:run", "digest": d.content_digest("observer")},
    }))
    actor = d.OwnerGrant(OWNER)
    revision = local.blades.install(d.VerifiedBundle(manifest, d.ArtifactRef(manifest.manifest_digest)), actor)
    local.blades.bind_runner(revision, run, actor)
    local.blades.activate(revision.selection, policy, actor)


def test_monotonic_paged_projection_and_mlflow_delivery_survive_restart(local: LocalRuntime, tmp_path: Path) -> None:
    _start(local)
    grant = d.AuthorityEvent("knowledge-read-grant", "local", "knowledge.acl_granted", OWNER.principal_id, {
        "acl_grant": {"acl_policy_id": "default", "principal_pattern": OWNER.principal_id, "permission": "read"},
    })
    local.authority.transact(d.LockScope("local", ("namespace",)),
                             lambda _view, _time: d.CommitPlan(events=(grant,)))
    receipt = local.service.submit(c.SubmitProblem(
        "study", c.ProblemPayload("slow-queries", resolution_criteria="Measure the regression"),
    ), OWNER)
    assert receipt.error is None, receipt.error

    first = RuntimeSupervisor.from_runtime(local, RUNNER, page_size=1, dispatcher=None)
    try:
        tick = first.tick()
        assert isinstance(tick, SupervisorTickReport)
        assert not tick.errors
        assert tick.projected_events == tick.sink_events_queued == 1
        assert tick.watermark.last_authority_seq < receipt.committed_seq
    finally:
        assert first.stop(timeout_s=10)

    second = RuntimeSupervisor.from_runtime(local, RUNNER, page_size=2, dispatcher=None)
    try:
        tick = second.tick()
        assert not tick.errors
        assert tick.projected_events == tick.sink_events_queued == 2
        assert tick.watermark.last_authority_seq == receipt.committed_seq
        assert second.tick().projected_events == 0
        assert second.tick().sink_events_queued == 0
    finally:
        assert second.stop(timeout_s=10)

    problem = local.knowledge.query(d.GraphQuery("local", entity_id="slow-queries"), OWNER)
    assert problem.entities[0]["type_id"] == "Problem"
    store = tmp_path / "tracker"
    tracker = FileTracker(store)
    assert local.event_sink.drain(tracker) == 3
    assert local.event_sink.drain(tracker) == 0
    tracked = [json.loads(path.read_text())["event"] for path in store.glob("*.json")]
    assert {row["event_type"] for row in tracked} == {"study.started", "knowledge.acl_granted", "problem.recorded"}


def test_async_blades_do_not_gate_bash_and_timers_fire_once(local: LocalRuntime, tmp_path: Path) -> None:
    policy = _start(local)
    entered, unblock, finished = Event(), Event(), Event()
    seen = []
    clock = [UTC]

    def observer(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        kind = envelope.context["event_type"]
        seen.append((kind, envelope.context.get("settled_nodes")))
        if kind == "study.started":
            entered.set()
            assert unblock.wait(10)
            finished.set()
        return d.AcceptanceReceipt(True, "observer-evidence")

    _add_blade(local, policy, observer, on={
        "events": ["study.started"], "every_nodes": 1, "every_s": 15, "cron": "1 12 * * 2",
    })
    supervisor = RuntimeSupervisor.from_runtime(local, RUNNER, utcnow=lambda: clock[0])
    try:
        assert supervisor.tick().blade_events_queued == 1
        assert entered.wait(10)
        _submit(local, tmp_path, ("train", "printf ready > trained"))
        _until(lambda: _snapshot(local).attempts[0].state == d.AttemptState.SUCCEEDED, tick=supervisor.tick)
        assert (tmp_path / "trained").read_text() == "ready"
        assert not finished.is_set()

        clock[0] = UTC + timedelta(minutes=1)
        assert supervisor.tick().timer_dispatches == 3
        assert supervisor.tick().timer_dispatches == 0
        assert not supervisor.stop(timeout_s=0.01)
    finally:
        unblock.set()
        assert supervisor.stop(timeout_s=10)

    assert sorted(seen[1:]) == sorted([(CRON, 1), (EVERY_NODES, 1), (EVERY_SECONDS, 1)])
    reopened = RuntimeSupervisor.from_runtime(local, RUNNER, utcnow=lambda: clock[0])
    try:
        report = reopened.tick()
        assert report.timer_dispatches == 0
        assert not report.errors
    finally:
        assert reopened.stop(timeout_s=10)
    assert sum(kind == "study.started" for kind, _ in seen) == 1


def test_stage_dag_launches_in_order_and_releases_each_reservation(
    local: LocalRuntime, supervisor: RuntimeSupervisor, tmp_path: Path,
) -> None:
    _start(local)
    _submit(local, tmp_path, ("prep", "printf first > result"), ("train", "printf second >> result"))
    assert [row.kind for row in _outbox(local) if row.kind != "project_knowledge"] == ["place_stage"]
    placed = supervisor.tick()
    assert not placed.errors
    assert [row.kind for row in _outbox(local)] == ["launch_stage"]
    assert not (tmp_path / "result").exists()
    _until(lambda: not _outbox(local) and _snapshot(local).attempts[0].state == d.AttemptState.SUCCEEDED,
           tick=supervisor.tick)
    assert (tmp_path / "result").read_text() == "firstsecond"
    stages = _snapshot(local).stages
    assert [stage.state for stage in stages] == [d.StageState.SUCCEEDED, d.StageState.SUCCEEDED]
    assert all(stage.termination_confirmed for stage in stages)
    assert all(local.allocator.reconcile(stage.reservation_ref).state == "RELEASED" for stage in stages)
    assert all(local.isolation.destroy(stage.boundary, stage.execution_fence).destroyed for stage in stages)


@pytest.mark.parametrize("already_launched", [True, False])
def test_abort_cancels_or_suppresses_launch_and_releases(
    local: LocalRuntime, supervisor: RuntimeSupervisor, tmp_path: Path, already_launched: bool,
) -> None:
    _start(local)
    _submit(local, tmp_path, ("train", "printf live > started; exec sleep 60"))
    assert not supervisor.tick().errors
    if already_launched:
        _until(lambda: (tmp_path / "started").exists(), tick=supervisor.tick)
    else:
        assert [row.kind for row in _outbox(local)] == ["launch_stage"]
    stopped = local.service.finish(c.FinishCommand("study", "abort", "", ()), OWNER)
    assert stopped.error is None, stopped.error
    assert any(row.kind == "cancel_stage" for row in _outbox(local))
    _until(lambda: not _outbox(local) and _snapshot(local).studies[0].state == d.StudyState.ABORTED,
           tick=supervisor.tick)
    stage, = _snapshot(local).stages
    assert stage.state == d.StageState.CANCELLED
    assert stage.termination_confirmed
    assert local.allocator.reconcile(stage.reservation_ref).state == "RELEASED"
    assert (tmp_path / "started").exists() is already_launched


def test_forced_cancellation_records_delivery_when_supervisor_cannot_write_result(
    local: LocalRuntime, supervisor: RuntimeSupervisor, tmp_path: Path,
) -> None:
    _start(local)
    _submit(local, tmp_path, ("train", "printf live > started; exec sleep 60"))
    _until(lambda: (tmp_path / "started").exists(), tick=supervisor.tick)
    stage, = _snapshot(local).stages
    pid, started = stage.native_handle["native_id"].split(":", 1)
    process = psutil.Process(int(pid))
    assert process.create_time() == float(started)
    process.suspend()
    try:
        stopped = local.service.finish(c.FinishCommand("study", "abort", "", ()), OWNER)
        assert stopped.error is None, stopped.error
        _until(lambda: not _outbox(local) and _snapshot(local).studies[0].state == d.StudyState.ABORTED,
               tick=supervisor.tick)
    finally:
        with suppress(psutil.NoSuchProcess):
            process.resume()
    stage, = _snapshot(local).stages
    assert stage.state == d.StageState.CANCELLED and stage.termination_confirmed
    assert local.allocator.reconcile(stage.reservation_ref).state == "RELEASED"


def test_cancelled_placement_replays_teardown_when_acknowledgement_is_lost(
    local: LocalRuntime, supervisor: RuntimeSupervisor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _start(local)
    _submit(local, tmp_path, ("train", "printf unexpected > spawned"))
    placement = next(row for row in _outbox(local) if row.kind == "place_stage")

    def interrupt_grant(request: d.StagePlacement, access: d.AccessContext) -> Never:
        raise OSError("Grant was interrupted before commit")

    monkeypatch.setattr(local.service, "grant_stage", interrupt_grant)
    assert "Grant was interrupted" in supervisor.tick().errors[0]
    reservation = d.ReservationRef(placement.key.action_id)
    assert local.allocator.reconcile(reservation).state == "RESERVED"
    aborted = local.service.finish(c.FinishCommand("study", "abort", "", ()), OWNER)
    assert aborted.error is None, aborted.error

    acknowledge = local.authority.acknowledge_outbox

    def interrupt_ack(access: d.AccessContext, key: d.ActionKey, *, expected_incarnation: str) -> bool:
        if key == placement.key:
            raise OSError("Placement acknowledgement was lost")
        return acknowledge(access, key, expected_incarnation=expected_incarnation)

    monkeypatch.setattr(local.authority, "acknowledge_outbox", interrupt_ack)
    assert "Placement acknowledgement was lost" in supervisor.tick().errors[0]
    assert local.allocator.reconcile(reservation).state == "RELEASED"
    monkeypatch.setattr(local.authority, "acknowledge_outbox", acknowledge)
    assert not supervisor.tick().errors
    assert not _outbox(local)
    assert not (tmp_path / "spawned").exists()


def test_interrupted_launch_reconciles_without_spawning_twice(
    local: LocalRuntime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _start(local)
    _submit(local, tmp_path, ("train", "printf once >> invocations"))
    original = local.compute.launch
    calls = []

    def lost_reply(grant: d.ExecutionGrant) -> Never:
        calls.append(grant.invocation_key)
        original(grant)
        raise OSError("Lost launch reply")

    first = RuntimeSupervisor.from_runtime(local, RUNNER, dispatcher=None)
    monkeypatch.setattr(local.compute, "launch", lost_reply)
    try:
        assert not first.tick().errors
        report = first.tick()
        assert len(report.errors) == 1 and "Lost launch reply" in report.errors[0]
        assert [row.kind for row in _outbox(local)] == ["launch_stage"]
    finally:
        assert first.stop(timeout_s=10)

    with build_local_runtime(local.state_dir, volatile_demo=True, inventory_provider=local.allocator.provider) as fresh:
        reopened = RuntimeSupervisor.from_runtime(fresh, RUNNER, dispatcher=None)
        try:
            _until(lambda: not _outbox(fresh) and _snapshot(fresh).attempts[0].state == d.AttemptState.SUCCEEDED,
                   tick=reopened.tick)
        finally:
            assert reopened.stop(timeout_s=10)
        stage, = _snapshot(fresh).stages
        assert fresh.allocator.reconcile(stage.reservation_ref).state == "RELEASED"

    assert len(calls) == 1
    assert (tmp_path / "invocations").read_text() == "once"


def test_unproven_launch_failure_holds_occupancy_until_reconciliation(
    local: LocalRuntime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _start(local)
    _submit(local, tmp_path, ("train", "printf unexpected > spawned"))
    calls = []

    def interrupted(grant: d.ExecutionGrant) -> Never:
        calls.append(grant.invocation_key)
        raise OSError("Unconfirmed submission")

    monkeypatch.setattr(local.compute, "launch", interrupted)
    runtime = RuntimeSupervisor.from_runtime(local, RUNNER, dispatcher=None)
    try:
        assert not runtime.tick().errors
        assert "Unconfirmed submission" in runtime.tick().errors[0]
        stage, = _snapshot(local).stages
        assert stage.state == d.StageState.UNKNOWN
        assert not stage.termination_confirmed
        assert local.allocator.reconcile(stage.reservation_ref).state == "RESERVED"
    finally:
        assert runtime.stop(timeout_s=10)

    reopened = RuntimeSupervisor.from_runtime(local, RUNNER, dispatcher=None)
    try:
        assert not reopened.tick().errors
        assert reopened.tick().outbox_deferred == 1
    finally:
        assert reopened.stop(timeout_s=10)
    assert calls == [stage.invocation_key]
    assert [row.kind for row in _outbox(local)] == ["launch_stage"]
    assert not (tmp_path / "spawned").exists()


def test_isolated_stage_requires_a_compute_backend_that_uses_the_boundary(
    local: LocalRuntime, supervisor: RuntimeSupervisor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    contour = d.IsolationContour.L1
    monkeypatch.setattr(local.isolation, "probe", lambda request: d.IsolationCapabilities((contour,)))
    receipt = local.service.start(c.StartCommand(
        create_spec=c.CreateStudySpec("study", "task"), domain="recsys", mode="isolated",
        protocol=c.ProtocolSpec(eval_contracts=(CONTRACT,), isolation_minimum=contour),
    ), OWNER)
    assert receipt.error is None, receipt.error
    _submit(local, tmp_path, ("train", "printf unexpected > spawned"))
    report = supervisor.tick()
    assert len(report.errors) == 1
    assert "cannot launch in the prepared boundary" in report.errors[0]
    stage, = _snapshot(local).stages
    assert stage.state == d.StageState.READY and stage.reservation_ref is None
    assert not (tmp_path / "spawned").exists()


def test_publication_requires_approval_and_remote_readback(
    local: LocalRuntime, supervisor: RuntimeSupervisor, tmp_path: Path,
) -> None:
    _start(local)
    key = d.ActionKey("design")
    draft = PublicationDraft(d.PublicationTarget("test", "design-page", "local"),
                             PublicationPreview("workspace", "Scientific design"),
                             d.ArtifactRef(d.content_digest("design")), PublicationPhase.PRE_RUN, study_id="study")
    effects = (
        d.OutboxItem(key, "local", "study", "publish", "design", {"draft": d.to_wire(draft)}),
        d.OutboxItem(d.ActionKey("deliver-design"), "local", "study", "deliver_publication", "design"),
    )
    local.authority.transact(d.LockScope("local", ("namespace",)), lambda _view, _time: d.CommitPlan(outbox=effects))

    publishing, unblock = Event(), Event()

    class Publisher:
        def __init__(self) -> None:
            self.writes: list[tuple[d.ApprovedPublication, d.ActionKey]] = []
            self.reads: list[d.PublicationTarget] = []

        def publish(self, plan: d.ApprovedPublication, action: d.ActionKey) -> d.PublicationReceipt:
            self.writes.append((plan, action))
            publishing.set()
            assert unblock.wait(10)
            return d.PublicationReceipt(plan.target, "1", plan.content_ref.sha256)

        def readback(self, target: d.PublicationTarget) -> d.ReadbackReceipt:
            self.reads.append(target)
            return d.ReadbackReceipt(target, "1", draft.content_ref.sha256, verified=True)

    publisher = Publisher()
    local.service.publisher = publisher
    assert not supervisor.tick().errors
    job = local.publications.get("local", key)
    assert job.status == PublicationStatus.AWAITING_APPROVAL
    assert publisher.writes == []
    approved = local.publications.approve(ApprovalSelection(key, job.revision, job.draft.digest), OWNER)
    try:
        _until(publishing.is_set, tick=supervisor.tick)
        _submit(local, tmp_path, ("train", "printf ready > trained"))
        _until(lambda: _snapshot(local).attempts[0].state == d.AttemptState.SUCCEEDED, tick=supervisor.tick)
        assert (tmp_path / "trained").read_text() == "ready"
        assert publisher.reads == []
    finally:
        unblock.set()
    _until(lambda: not _outbox(local), tick=supervisor.tick)
    assert publisher.writes == [(approved.plan(), key)]
    assert publisher.reads == [draft.target]
    assert local.publications.get("local", key).status == PublicationStatus.PUBLISHED


def test_daemon_start_stop_and_restart(local: LocalRuntime, supervisor: RuntimeSupervisor, tmp_path: Path) -> None:
    _start(local)
    _submit(local, tmp_path, ("train", "printf done > daemon"))
    supervisor.start()
    supervisor.start()
    _until(lambda: _snapshot(local).attempts[0].state == d.AttemptState.SUCCEEDED and not _outbox(local))
    assert supervisor.stop(timeout_s=10)
    assert supervisor.stop(timeout_s=0)
    assert (tmp_path / "daemon").read_text() == "done"

    approved = local.service.finish(c.FinishCommand("study", "complete", "", ()), OWNER)
    assert approved.error is None, approved.error
    assert approved.response["study"].state == d.StudyState.COMPLETED
    supervisor.start()
    _until(lambda: local.knowledge.watermark("local").last_authority_seq >= approved.committed_seq)
    assert supervisor.stop(timeout_s=10)


def test_stop_drains_admitted_ticks_and_rejects_reentrant_stop(
    supervisor: RuntimeSupervisor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, queued, unblock = Event(), Event(), Event()
    step = supervisor._step
    tick = supervisor._tick
    calls = 0

    def blocked_step() -> tuple[SupervisorTickReport, d.AuthoritySnapshot | None, tuple[d.AuthorityEvent, ...]]:
        if not entered.is_set():
            with pytest.raises(RuntimeError, match="callback cannot synchronously stop"):
                supervisor.stop(timeout_s=0)
            entered.set()
            assert unblock.wait(10)
        return step()

    async def signal_tick() -> SupervisorTickReport:
        nonlocal calls
        calls += 1
        if calls == 2:
            queued.set()
        return await tick()

    monkeypatch.setattr(supervisor, "_step", blocked_step)
    monkeypatch.setattr(supervisor, "_tick", signal_tick)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(supervisor.tick)
        try:
            assert entered.wait(10)
            second = pool.submit(supervisor.tick)
            assert queued.wait(10)
            assert not supervisor.stop(timeout_s=0)
            with pytest.raises(RuntimeError, match="supervisor is stopping"):
                supervisor.tick()
        finally:
            unblock.set()
        assert not first.result(timeout=10).errors
        assert not second.result(timeout=10).errors
    assert supervisor.stop(timeout_s=10)
    assert not supervisor.tick().errors


def test_final_node_cadence_is_offered_when_study_finishes_between_ticks(
    local: LocalRuntime, supervisor: RuntimeSupervisor,
) -> None:
    policy = _start(local)
    seen = []

    def observe(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        seen.append((envelope.context["event_type"], envelope.context["settled_nodes"]))
        return d.AcceptanceReceipt(True, "cadence-evidence")

    _add_blade(local, policy, observe, on={"every_nodes": 1})
    adopted = local.service.submit(c.SubmitAdopt(
        "study", c.AdoptPayload("exp", "attempt", "raw Bash", "eval", "src", "cfg"),
    ), OWNER)
    assert adopted.error is None, adopted.error
    ended = local.service.finish(c.FinishCommand("study", "complete", "", ()), OWNER)
    assert ended.error is None, ended.error
    assert ended.response["study"].state == d.StudyState.COMPLETED
    assert supervisor.tick().timer_dispatches == 1
    assert supervisor.tick().timer_dispatches == 0
    assert supervisor.stop(timeout_s=10)
    assert seen == [(EVERY_NODES, 1)]


def test_interrupted_preparation_releases_without_spawn(local, tmp_path):
    _start(local)
    stage, = _submit(local, tmp_path, ("train", "touch should-not-exist"))
    assert not local.tick().errors
    assert local.supervisor._journal.remember("launch", stage.invocation_key, "PREPARING")
    _until(lambda: not _outbox(local), tick=local.tick)
    stage, = _snapshot(local).stages
    assert stage.termination_confirmed and stage.state == d.StageState.CRASHED
    assert local.allocator.reconcile(stage.reservation_ref).state == "RELEASED"
    assert not (tmp_path / "should-not-exist").exists()


@pytest.mark.parametrize("missing", [False, True])
def test_zero_exit_needs_verified_outputs_and_retries_storage_only(local, tmp_path, monkeypatch, missing):
    import errno
    from looplab.runtime.managed_stage import capture_source

    _start(local)
    src = tmp_path / "workspace"
    src.mkdir()
    marker = tmp_path / "calls"
    source = capture_source(src, local.artifacts, OWNER, excluded=set())
    script = f"printf x >> {marker} && echo result > output"
    if missing:
        script += " && rm output && rmdir ../work"
    spec = d.StageSpec("train", "fit", ("bash", "-c", script), outputs={"result": "output"})
    submitted = local.service.submit(c.SubmitExperiment("study", c.ExperimentPayload(
        "exp", "attempt", "arm", "eval", source.sha256, d.content_digest((spec,)), (spec,), source_ref=source,
    )), OWNER)
    assert not submitted.error
    put = local.artifacts.put

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "disk full")

    if missing:
        _until(lambda: _snapshot(local).stages[0].termination_confirmed, tick=local.tick)
        assert _snapshot(local).stages[0].state == d.StageState.FAILED
    else:
        monkeypatch.setattr(local.artifacts, "put", full)
        _until(lambda: _snapshot(local).stages[0].termination_confirmed, tick=local.tick)
        assert _snapshot(local).stages[0].state == d.StageState.EXITED
        assert any(item.kind == "collect_outputs" for item in _outbox(local))
        _until(lambda: not _snapshot(local).stages[0].release_pending, tick=local.tick)
        monkeypatch.setattr(local.artifacts, "put", put)
        _until(lambda: _snapshot(local).stages[0].state == d.StageState.SUCCEEDED, tick=local.tick)
        assert _snapshot(local).stages[0].output_manifest_ref
    assert marker.read_text() == "x"


def test_abort_settles_exited_stage_when_output_storage_is_full(local, tmp_path, monkeypatch):
    import errno
    from looplab.runtime.managed_stage import capture_source

    _start(local)
    src = tmp_path / "workspace"
    src.mkdir()
    source = capture_source(src, local.artifacts, OWNER, excluded=set())
    spec = d.StageSpec("train", "fit", ("bash", "-c", "echo result > output"), outputs={"result": "output"})
    submitted = local.service.submit(c.SubmitExperiment("study", c.ExperimentPayload(
        "exp", "attempt", "arm", "eval", source.sha256, d.content_digest((spec,)), (spec,), source_ref=source,
    )), OWNER)
    assert not submitted.error

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(local.artifacts, "put", full)
    _until(lambda: _snapshot(local).stages[0].termination_confirmed, tick=local.tick)
    assert _snapshot(local).stages[0].state == d.StageState.EXITED
    aborted = local.service.finish(c.FinishCommand("study", "abort", "disk full", ()), OWNER)
    assert not aborted.error
    _until(lambda: _snapshot(local).studies[0].state == d.StudyState.ABORTED, tick=local.tick)
    snap = _snapshot(local)
    assert snap.stages[0].state == d.StageState.CANCELLED
    assert snap.attempts[0].state == d.StageState.CANCELLED
    assert not [item for item in _outbox(local) if item.kind in {"cancel_stage", "collect_outputs"}]
