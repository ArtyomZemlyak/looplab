"""Plan changes through the real authority, supervisor and CPU-only device simulator."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from io import StringIO
import json
from threading import Barrier
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
import pytest

from looplab import build_local_runtime
from looplab.adapters.compute.accelerators import SimulatedAcceleratorProvider
from looplab.adapters.compute.allocator import GangResourceAllocator
from looplab.clients import cli
from looplab.clients.sdk import Reply
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.web.app import _mount_knowledge
from looplab.web.static_ui import HTML


def inventory_provider():
    return SimulatedAcceleratorProvider(cpu_only_bindings=True, cpu_cores=32, ram_mib=256 * 1024)


def pair_request(indices):
    return d.ResourceSpec(accelerator_count=2, gpu_indices=indices, cpu_cores=8, ram_mib=65536, gang=2)


@pytest.fixture
def lab(tmp_path):
    with flex_runtime(tmp_path) as runtime:
        yield runtime


@contextmanager
def flex_runtime(tmp_path):
    with build_local_runtime(tmp_path / "engine", volatile_demo=True, install_packs=False,
                             inventory_provider=inventory_provider(), allocator_aging_s=0) as runtime:
        contracts = (d.EvalContract("open", "closure", "open", "rec"),
                     d.EvalContract("live", "live-closure", "live", "cart"))
        receipt = runtime.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("ml", "training"), domain="domain",
            protocol=c.ProtocolSpec(eval_contracts=contracts),
        ), runtime.owner)
        assert not receipt.error
        yield runtime


def snapshot(lab):
    return lab.service.status(c.StatusCommand("ml", "full"), lab.owner)


def amend(lab, rev, **plan):
    return lab.service.submit(c.SubmitAmend(
        "ml", c.AmendPayload("Optimize before scaling", plan=plan), protocol_rev=rev,
    ), lab.owner)


def submit(lab, name, *, stage=None, card=None, source=None, git_info=None):
    stages = (stage or d.StageSpec("run", "fit", ("true",)),)
    payload = c.ExperimentPayload("exp-" + name, name, name, "open", source.sha256 if source else "src",
                                  d.content_digest(stages), stages, card_id=card, source_ref=source,
                                  git_provenance=git_info or {})
    return lab.service.submit(c.SubmitExperiment("ml", payload), lab.owner)


def wait_for(lab, **expected):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        report = lab.tick()
        assert not report.errors, report.errors
        rows = {row.attempt_id: row for row in snapshot(lab).attempts}
        if all(rows[key].state == value for key, value in expected.items()):
            return rows
        sleep(.025)
    pytest.fail(str({key: value.state for key, value in rows.items()}))


def test_live_pivot_and_disjoint_slots(lab, tmp_path):
    flag = tmp_path / "release"
    command = ('test -z "$CUDA_VISIBLE_DEVICES" || exit 1; '
               'for i in $(seq 1 200); do test -e "$1" && exit 0; sleep 0.05; done; exit 1')
    for name, pair, role in (("sla", (0, 1), "sla"), ("train", (2, 3), "fit"), ("later", (0, 1), "fit")):
        stage = d.StageSpec(role, role, ("sh", "-c", command, "job", str(flag)), timeout_s=15,
                            resources=pair_request(pair))
        assert not submit(lab, name, stage=stage).error
    try:
        wait_for(lab, sla="RUNNING", train="RUNNING", later="READY")
        jobs = {row.attempt_id: row for row in snapshot(lab).stages}
        assert set(jobs["sla"].reserved_resource_ids).isdisjoint(jobs["train"].reserved_resource_ids)
        assert not jobs["later"].execution_fence
        bad = amend(lab, 1, attempts={"later": {"action": "park"}, "train": {"action": "park"}})
        assert bad.error and snapshot(lab).studies[0].protocol_rev == 1
        assert not amend(lab, 1, attempts={"later": {"action": "park"}}, strategy={"mode": "freehand"}).error
        assert amend(lab, 1, attempts={"later": {"action": "resume"}}).error
        assert not lab.tick().errors
        for stage in snapshot(lab).stages:
            if stage.attempt_id != "later":
                assert stage.execution_fence == jobs[stage.attempt_id].execution_fence
                assert stage.state == d.StageState.RUNNING and not stage.cancel_requested
    finally:
        flag.touch()
    rows = wait_for(lab, sla="SUCCEEDED", train="SUCCEEDED", later="READY")
    assert rows["train"].protocol_rev == 1 and rows["later"].plan["parked"]
    assert not amend(lab, 2, attempts={"later": {"action": "resume", "priority": 50}},
                     strategy={"anchor_attempt_id": "train"}).error
    assert wait_for(lab, later="SUCCEEDED")["later"].plan["priority"] == 50


def test_revise_between_reservation_and_grant(lab, monkeypatch):
    assert not submit(lab, "next").error
    grant = lab.service.grant_stage

    def park_before_grant(request, access):
        assert not amend(lab, 1, attempts={"next": {"action": "park"}}).error
        return grant(request, access)

    monkeypatch.setattr(lab.service, "grant_stage", park_before_grant)
    assert not lab.tick().errors
    monkeypatch.setattr(lab.service, "grant_stage", grant)
    assert not lab.tick().errors
    assert not any(row["busy"] for row in lab.allocator.inventory(d.PoolRef("local")).resources)
    assert not snapshot(lab).stages[0].execution_fence
    assert not amend(lab, 2, attempts={"next": {"action": "resume"}}).error
    wait_for(lab, next="SUCCEEDED")
    events = lab.authority.events(None, 100, lab.owner).items
    assert sum(event.event_type == "execution_intent" for event in events) == 1


def test_queue_priority_and_supersession(lab):
    stage = d.StageSpec("run", "fit", ("true",), resources=pair_request((0, 1)))
    for name in ("first", "second", "old"):
        assert not submit(lab, name, stage=stage).error
    assert not amend(lab, 1, attempts={"old": {"action": "supersede", "replacement": "second"},
                                       "second": {"action": "reprioritize", "priority": 9}}).error
    assert not lab.tick().errors
    states = {row.attempt_id: row.state for row in snapshot(lab).stages}
    assert states == {"first": "READY", "second": "GRANTED", "old": "SUPERSEDED"}
    assert amend(lab, 2, attempts={"old": {"action": "resume"}}).error
    wait_for(lab, first="SUCCEEDED", second="SUCCEEDED", old="SUPERSEDED")


def test_planned_cards_and_cli_projection(lab):
    for name in ("w33", "w4b"):
        card = c.CardPayload(name, "hyp", prepared=True)
        assert not lab.service.submit(c.SubmitCard("ml", card), lab.owner).error
    client = Mock()
    client.status.return_value = d.to_wire(snapshot(lab))
    client.invoke.return_value = Reply(200, {})
    plan = {"cards": {"w33": {"action": "park"}, "w4b": {"action": "supersede", "replacement": "w33"}}}
    args = ["amend", "--study", "ml", "--plan", json.dumps(plan), "--reason", "Delay 7M", "--expected-rev", "1"]
    assert cli.main([*args, "--preview"], client=client, stdout=StringIO()) == 0
    client.invoke.assert_not_called()
    assert cli.main(args, client=client, stdout=StringIO()) == 0
    request = client.invoke.call_args.args[1]
    result = lab.service.dispatch("submit", request, lab.owner)
    assert not result.error and lab.service.dispatch("submit", request, lab.owner) == result
    assert submit(lab, "early", card="w33").error
    assert submit(lab, "dead", card="w4b").error
    client.status.return_value = d.to_wire(snapshot(lab))
    out = StringIO()
    assert cli.main(["lineage", "--study", "ml"], client=client, stdout=out) == 0
    assert all(value in out.getvalue() for value in ("Delay 7M", "PARKED", "SUPERSEDED"))
    app = FastAPI()
    app.state.auth = lambda _: lab.owner
    _mount_knowledge(app, lab.service)
    endpoint = next(route.endpoint for route in app.routes if route.path == "/api/knowledge")
    data = json.loads(endpoint(SimpleNamespace(app=app), kind="Lineage", study_id="ml").body)
    summary = data["strategy_summary"]
    assert summary["protocol_rev"] == 2 and summary["reason"] == "Delay 7M"
    assert {row["status"] for row in summary["planned_cards"]} == {"PARKED", "SUPERSEDED"}
    assert "plan.planned_cards" in HTML and "item.plan_status" in HTML and "innerHTML" not in HTML
    meter = lab.service.status(c.StatusCommand("ml"), lab.owner)
    assert meter["queue"]["parked"] == 1 and meter["queue"]["prepared_cards"] == 0
    assert not amend(lab, 2, cards={"w33": {"action": "resume", "priority": 2}}).error
    assert submit(lab, "ok", card="w33").response["attempt"].plan["priority"] == 2


def test_racing_reservations_cannot_steal_pair(tmp_path):
    inventory = inventory_provider()
    leases = [GangResourceAllocator(inventory, database=tmp_path / "slots") for _ in range(3)]
    try:
        pool = d.PoolRef("shared")
        barrier = Barrier(3)

        def compete(i):
            pair = (0, 1) if i < 2 else (2, 3)
            plan = leases[i].plan(pair_request(pair), leases[i].inventory(pool))
            barrier.wait(timeout=5)
            # Even disjoint GPUs initially selected the same eight CPU cores.
            # Like the supervisor, replan stale reservations against a fresh snapshot.
            for _ in range(3):
                try:
                    return leases[i].reserve(plan, d.ActionKey(str(i)))
                except ProtocolError as exc:
                    assert exc.code == ErrorCode.RESOURCE_BUSY
                    plan = leases[i].plan(plan.request, leases[i].inventory(pool))
                    if isinstance(plan, d.NoPlacement):
                        return None
            pytest.fail("Free pair did not converge after contention")

        with ThreadPoolExecutor(3) as executor:
            a, b, other = executor.map(compete, range(3))
        assert bool(a) != bool(b) and other
        assert {r["gpu_index"] for r in leases[0].leased_devices(other.ref)} == {2, 3}
        assert set((a or b).plan.resource_ids).isdisjoint(other.plan.resource_ids)
    finally:
        for allocator in leases:
            allocator.close()


def test_adopt_keeps_original_revision_across_strategy_update(lab):
    payload = c.AdoptPayload("external", "pid", "training", "open", "src", "cfg", observe_only=True,
                             observed_pid=42, observed_process_start_time=12, observed_boot_id="boot",
                             observed_run_dir="/runs")
    assert not lab.service.submit(c.SubmitAdopt("ml", payload), lab.owner).error
    assert not amend(lab, 1, strategy={"selection_notes": "Optimize first"}).error
    ended = replace(payload, observe_only=False, update_existing=True, observed_exit_code=0)
    result = lab.service.submit(c.SubmitAdopt("ml", ended, protocol_rev=2), lab.owner)
    assert not result.error and result.response["attempt"].protocol_rev == 1
    assert result.response["attempt"].state == "SUCCEEDED"


def test_invalid_plan_does_not_mutate_or_start(lab):
    assert not submit(lab, "a").error
    assert not submit(lab, "b").error
    assert amend(lab, 1, strategy={"anchor_attempt_id": "a"}).error
    assert amend(lab, 1, attempts={"a": {"action": "supersede", "replacement": "b"},
                                   "b": {"action": "supersede", "replacement": "a"}}).error
    assert amend(lab, 1, attempts={"a": {"action": "reprioritize", "priority": True}}).error
    update = c.AmendPayload("pause", plan={"attempts": {"a": {"action": "park"}}})
    assert lab.service.submit(c.SubmitAmend("ml", update), lab.owner).error
    assert snapshot(lab).studies[0].protocol_rev == 1
    assert not lab.service.submit(c.SubmitAmend("ml", update, protocol_rev=1), lab.owner).error
    assert lab.service.finish(c.FinishCommand("ml", "complete", "", ()), lab.owner).error
    assert snapshot(lab).studies[0].state == "OPEN"


def test_priority_survives_queue_reopen_and_remote_refuses_indices(tmp_path):
    from looplab.adapters.compute.cluster_adapters import SlurmComputeBackend
    from .test_compute_allocator import grant_for

    database = tmp_path / "allocator"
    pool = d.PoolRef("local")
    provider = inventory_provider()
    spec = pair_request((0, 1))
    first = GangResourceAllocator(provider, database=database, aging_s=0)
    try:
        first.enqueue(spec, pool, d.ActionKey("a"))
        first.enqueue(spec, pool, d.ActionKey("b"), priority=5)
    finally:
        first.close()
    second = GangResourceAllocator(provider, database=database, aging_s=0)
    try:
        assert second.dispatch(pool).ref.reservation_id == "b"
        assert second.dispatch(pool) is None
    finally:
        second.close()
    with pytest.raises(ProtocolError, match="physical GPU indices"):
        SlurmComputeBackend(tmp_path / "remote", cluster="test").render_launch(grant_for("gang", spec))
