"""Default draft fan-out hands a ready node to the real CPU evaluator."""
import threading
import time

import anyio
import pytest

from looplab.adapters.toytask import ToyTask
from looplab.core.llm import BudgetExceeded
from looplab.events.replay import fold
from tests.factories import TOY_TASK, make_engine


def test_fast_draft_enters_eval_while_its_slow_sibling_is_building(tmp_path, monkeypatch):
    task = ToyTask.load(TOY_TASK)
    engine = make_engine(tmp_path / "run", task=task, n_seeds=2, max_nodes=2,
                         parallel_build=2, role_factory=task.build_roles)
    both_building = threading.Barrier(2, timeout=10)
    build = engine._create_node_guarded

    def timed_build(action, roles, reserved, *args):
        both_building.wait()
        time.sleep({0: 0.8, 1: 0.05}[reserved.node_id])
        build(action, roles, reserved, *args)

    monkeypatch.setattr(engine, "_create_node_guarded", timed_build)
    state = anyio.run(engine.run)
    events = engine.store.read_all()

    def sequence(event_type, node_id):
        return [event.seq for event in events
                if event.type == event_type and event.data.get("node_id") == node_id]

    slow_reserved, = sequence("node_building", 0)
    fast_reserved, = sequence("node_building", 1)
    fast_created, = sequence("node_created", 1)
    fast_started, = sequence("node_eval_started", 1)
    slow_created, = sequence("node_created", 0)
    assert slow_reserved < fast_reserved < fast_created < fast_started < slow_created
    for node_id in (0, 1):
        started, = sequence("node_eval_started", node_id)
        measured, = sequence("node_evaluated", node_id)
        assert started < measured
    assert fold(events).model_dump(mode="json") == state.model_dump(mode="json")


def test_spend_stop_in_later_proposal_preserves_the_admitted_eval(tmp_path, monkeypatch):
    task = ToyTask.load(TOY_TASK)
    engine = make_engine(tmp_path / "run", task=task, n_seeds=4, max_nodes=4,
                         parallel_build=2, role_factory=task.build_roles)
    evaluating = threading.Event()
    run_eval = engine._run_eval
    propose = engine._await_batch_proposal
    proposals = 0

    def finish_after_proposal_stop(*args, **kwargs):
        evaluating.set()
        time.sleep(0.15)
        return run_eval(*args, **kwargs)

    async def stop_second_proposal(state, width):
        nonlocal proposals
        proposals += 1
        if proposals == 2:
            assert await anyio.to_thread.run_sync(evaluating.wait, 5)
            raise BudgetExceeded("fixture proposal reached the spend limit")
        return await propose(state, width)

    monkeypatch.setattr(engine, "_run_eval", finish_after_proposal_stop)
    monkeypatch.setattr(engine, "_await_batch_proposal", stop_second_proposal)
    with pytest.raises(BudgetExceeded, match="fixture proposal"):
        anyio.run(engine.run)

    events = engine.store.read_all()
    started = [e.data["node_id"] for e in events if e.type == "node_eval_started"]
    measured = [e.data["node_id"] for e in events if e.type == "node_evaluated"]
    assert proposals == 2 and len(started) == 1
    assert measured == started
    assert len([e for e in events if e.type == "node_building"]) == 2


def test_streamed_completion_cannot_admit_a_reset_that_replaced_its_attempt(tmp_path, monkeypatch):
    engine = make_engine(tmp_path / "run")
    engine._create_paused = False
    store = engine.store
    store.append("node_created", {"node_id": 0, "parent_ids": [], "operator": "draft",
                                  "idea": {"operator": "draft"}})
    store.append("node_failed", {"node_id": 0, "generation": 0, "error": "failed build"})
    store.append("node_reset", {"node_id": 0, "generation": 0, "from_stage": "implement"})
    state = fold(store.read_all())
    assert state.nodes[0].attempt == 1 and state.nodes[0].status == "pending"

    async def unexpected_eval(*args):
        pytest.fail("the reset attempt needs its own build before evaluation")

    async def dispatch():
        ready, completions = anyio.create_memory_object_stream(1)
        with ready:
            ready.send_nowait({"kind": "evaluate", "node_id": 0, "generation": 0})
        with completions:
            await engine._dispatch_evals([], state, None, ready_builds=completions, research=False)

    monkeypatch.setattr(engine, "_evaluate", unexpected_eval)
    anyio.run(dispatch)
    assert fold(store.read_all()).nodes[0].attempt == 1
