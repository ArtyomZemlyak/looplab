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


def test_staggered_2plus2_rotation_and_disjoint_ddp_ports(tmp_path):
    tight_inventory = SimulatedAcceleratorProvider(
        cpu_only_bindings=True, cpu_cores=16, ram_mib=128 * 1024,
    )
    with build_local_runtime(
        tmp_path / "staggered", volatile_demo=True, install_packs=False,
        inventory_provider=tight_inventory, allocator_aging_s=0,
    ) as runtime:
        contracts = (d.EvalContract("open", "closure", "open", "rec"),)
        assert not runtime.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("ml", "training"), domain="domain",
            protocol=c.ProtocolSpec(eval_contracts=contracts),
        ), runtime.owner).error

        def job_stage(name, pair, gate_file, env_out):
            script = (
                'test -z "$CUDA_VISIBLE_DEVICES" || exit 1; '
                'printf "%s %s %s %s" "$LOOPLAB_GPU_INDICES" "$MASTER_ADDR" '
                '"$MASTER_PORT" "$LOOPLAB_MASTER_PORT" > "$2"; '
                'for i in $(seq 1 200); do test -e "$1" && exit 0; sleep 0.05; done; exit 1'
            )
            return d.StageSpec(
                name, "fit", ("sh", "-c", script, "job", str(gate_file), str(env_out)),
                timeout_s=15, resources=pair_request(pair),
            )

        g_w1_01, g_w1_23, g_next_23 = tmp_path / "g1", tmp_path / "g2", tmp_path / "g3"
        e_w1_01, e_w1_23, e_sla_01, e_next_23 = (
            tmp_path / "e1", tmp_path / "e2", tmp_path / "e3", tmp_path / "e4",
        )
        try:
            assert not submit(runtime, "w1_01", stage=job_stage("fit", (0, 1), g_w1_01, e_w1_01)).error
            assert not submit(runtime, "w1_23", stage=job_stage("fit", (2, 3), g_w1_23, e_w1_23)).error
            wait_for(runtime, w1_01="RUNNING", w1_23="RUNNING")

            # Queue next_23 while both pairs are busy so it enters and ages in allocator.queue.
            assert not submit(runtime, "next_23", stage=job_stage("fit", (2, 3), g_next_23, e_next_23)).error
            assert not runtime.tick().errors
            wait_for(runtime, w1_01="RUNNING", w1_23="RUNNING", next_23="READY")

            # Pair (0, 1) finishes early; sla_01 must launch immediately on (0, 1) without livelock.
            g_w1_01.touch()
            wait_for(runtime, w1_01="SUCCEEDED", w1_23="RUNNING", next_23="READY")
            g_sla_01 = tmp_path / "g_sla"
            g_sla_01.touch()
            assert not submit(runtime, "sla_01", stage=job_stage("sla", (0, 1), g_sla_01, e_sla_01)).error
            wait_for(runtime, sla_01="SUCCEEDED", w1_23="RUNNING", next_23="READY")

            idx1, addr1, port1, lport1 = e_w1_01.read_text().split()
            idx2, addr2, port2, lport2 = e_w1_23.read_text().split()
            idx3, addr3, port3, _ = e_sla_01.read_text().split()
            assert (idx1, idx2, idx3) == ("0,1", "2,3", "0,1")
            assert addr1 == addr2 == addr3 == "127.0.0.1"
            assert port1 == lport1 and port2 == lport2 and int(port1) != int(port2)
            assert int(port3) != int(port2)
        finally:
            for gate in (g_w1_01, g_w1_23, g_next_23):
                gate.touch()
        wait_for(runtime, w1_23="SUCCEEDED", next_23="SUCCEEDED")


def test_parked_cards_do_not_stall_prefetch_and_multi_study_graph(tmp_path):
    from looplab.web.app import graph_projection

    with flex_runtime(tmp_path) as lab:
        spec = c.ProtocolSpec(
            eval_contracts=(d.EvalContract("open", "closure", "open", "rec"),),
            prefetch_depth=1,
        )
        assert not lab.service.submit(
            c.SubmitAmend("ml", c.AmendPayload("Enable prefetch", protocol=spec), protocol_rev=1),
            lab.owner,
        ).error
        assert not lab.service.submit(
            c.SubmitCard("ml", c.CardPayload("parked-card", "hyp", prepared=True)), lab.owner,
        ).error
        # Atomic protocol + card amendment: add a new contract while parking the card.
        spec2 = c.ProtocolSpec(
            eval_contracts=(
                d.EvalContract("open", "closure", "open", "rec"),
                d.EvalContract("lc_full", "lc-closure", "lc", "cart"),
            ),
            prefetch_depth=1,
        )
        atomic = lab.service.submit(
            c.SubmitAmend(
                "ml",
                c.AmendPayload("Add contract and park card", protocol=spec2,
                               plan={"cards": {"parked-card": {"action": "park"}}}),
                protocol_rev=2,
            ),
            lab.owner,
        )
        assert not atomic.error, atomic.error
        cards = [row for row in snapshot(lab).cards if row.card_id == "parked-card"]
        assert len(cards) == 1 and cards[0].plan["parked"] is True

        gate = tmp_path / "hold"
        wait_sh = 'for i in $(seq 1 200); do test -e "$1" && exit 0; sleep 0.05; done; exit 1'
        stage = d.StageSpec(
            "fit", "fit", ("sh", "-c", wait_sh, "job", str(gate)), timeout_s=15,
        )
        try:
            assert not submit(lab, "active", stage=stage).error
            wait_for(lab, active="RUNNING")
            obligations = [
                ob for ob in snapshot(lab).obligations
                if ob.study_id == "ml" and ob.kind == "prepare_card"
                and ob.state == d.ObligationState.PENDING
            ]
            assert len(obligations) == 1
        finally:
            gate.touch()
        wait_for(lab, active="SUCCEEDED")

        # Failed branch cannot be a supersession replacement.
        assert not submit(lab, "failed-branch", stage=d.StageSpec("fit", "fit", ("false",))).error
        wait_for(lab, **{"failed-branch": "FAILED"})
        assert not submit(lab, "pending-branch").error
        assert amend(
            lab, 3, attempts={"pending-branch": {"action": "supersede", "replacement": "failed-branch"}},
        ).error

        # Multi-study graph projection retains strategy_summaries for all studies.
        assert not lab.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("scale-large", "training"), domain="domain",
            protocol=c.ProtocolSpec(eval_contracts=(d.EvalContract("open", "closure", "open", "rec"),)),
        ), lab.owner).error
        full = lab.service.status(c.StatusCommand(detail="full"), lab.owner)
        meter = lab.service.status(c.StatusCommand("ml"), lab.owner)
        projected = graph_projection(full, meter)
        assert set(projected["strategy_summaries"]) == {"ml", "scale-large"}
        assert projected["strategy_summaries"]["ml"]["reason"] == "Add contract and park card"

    # Leased devices preserve explicit gpu_indices ordering regardless of UUID sort order.
    alloc = GangResourceAllocator(inventory_provider(), aging_s=0)
    try:
        reversed_pair = pair_request((3, 2))
        lease = alloc.reserve(alloc.plan(reversed_pair, alloc.inventory(d.PoolRef("local"))), d.ActionKey("rev"))
        assert [row["gpu_index"] for row in alloc.leased_devices(lease.ref)] == [3, 2]
    finally:
        alloc.close()


def test_first_slot_failure_is_not_masked_by_second_exit(lab):
    for name, pair, code in (("slot-a", (0, 1), 17), ("slot-b", (2, 3), 0)):
        stage = d.StageSpec("predict", "predict", ("sh", "-c", f"exit {code}"),
                            resources=pair_request(pair), timeout_s=10)
        receipt = submit(lab, name, stage=stage)
        if receipt.error:
            pytest.fail(str(receipt.error))
    wait_for(lab, **{"slot-a": "FAILED", "slot-b": "SUCCEEDED"})
    if {s.attempt_id: s.exit_code for s in snapshot(lab).stages} != {"slot-a": 17, "slot-b": 0}:
        pytest.fail("The ledger did not retain both return codes")
