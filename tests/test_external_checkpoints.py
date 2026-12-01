"""External stage and live-eval decisions use the real run ledger and HTTP boundary."""
import json
import math
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from fastapi.testclient import TestClient
import anyio
import pytest

from looplab.core.config import Settings
from looplab.engine.eval_stages import EvalStagesMixin
from looplab.engine.eval_log_plan import eval_log_plan, snapshot_training_logs
from looplab.engine.external_watch import observe_external_eval
from looplab.engine.asha_monitor import IntermediateSample
from looplab.events.eventstore import EventStore
from looplab.harness.checkpoints import CheckpointSubjectGone, answer_for, ask
from looplab.runtime.command_eval import run_command_eval
from looplab.serve.run_commands import run_generation_token
from looplab.serve.server import make_app


def seeded(tmp_path):
    rd = tmp_path / "runs" / "demo"
    rd.mkdir(parents=True)
    (rd / "config.snapshot.json").write_text(json.dumps(
        Settings(backend="toy", external_harness=True).model_dump(mode="json")))
    store = EventStore(rd / "events.jsonl")
    store.append("run_started", {"run_id": "demo", "task_id": "task", "goal": "g",
                                 "direction": "min"})
    store.append("node_created", {"node_id": 0, "parent_ids": [], "operator": "draft",
                                  "idea": {"operator": "draft"}, "code": "print(1)"})
    return rd, store, TestClient(make_app(tmp_path / "runs"))


def test_stage_check_blocks_and_applies_lifecycle_fenced_verdict(tmp_path):
    rd, store, client = seeded(tmp_path)
    generation = run_generation_token(store.read_all())
    worker = SimpleNamespace(run_dir=rd, _redact=lambda text: text)
    node = SimpleNamespace(id=0, attempt=0)
    fn = EvalStagesMixin._external_stage_check_fn(
        worker, node, rd, [{"name": "train", "check": True}], threading.Event())
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(fn, "train", "Saved checkpoint", "loss decreases")
        for _ in range(100):
            response = client.get("/api/runs/demo/harness-checkpoints",
                                  params={"expected_generation": generation})
            assert response.status_code == 200, response.text
            questions = response.json()["pending"]
            if questions:
                break
            time.sleep(0.01)
        assert len(questions) == 1 and not future.done()
        q = questions[0]
        assert q["phase_id"] == "stage_check" and q["expectation"] == "loss decreases"
        body = {"expected_generation": generation, "checkpoint_id": q["checkpoint_id"],
                "action_id": "stage-1", "verdict": "fail",
                "failure_kind": "declared_condition_violated", "reason": "Loss never decreased"}
        assert client.post("/api/runs/demo/harness-checkpoints", json={**body,
                           "expected_generation": "0" * 64}).status_code == 409
        assert client.post("/api/runs/demo/harness-checkpoints", json=body).status_code == 200
        assert client.post("/api/runs/demo/harness-checkpoints", json=body).json()["replayed"]
        verdict = future.result(timeout=5)
        assert verdict.kind == "declared_condition_violated"
        assert not client.get("/api/runs/demo/harness-checkpoints",
                              params={"expected_generation": generation}).json()["pending"]


def test_external_deadline_grace_waits_for_agent_and_never_uses_internal_judge(tmp_path):
    rd, store, client = seeded(tmp_path)
    generation = run_generation_token(store.read_all())
    worker = SimpleNamespace(run_dir=rd, external_harness=True, eval_deadline_grace_s=1.0,
                             _redact=lambda value: value.replace("secret", "[redacted]"),
                             _reflect_client=lambda: (_ for _ in ()).throw(
                                 AssertionError("internal deadline judge was invoked")))
    node = SimpleNamespace(id=0, attempt=0)
    assert EvalStagesMixin._deadline_grace_fn(worker, node) is None
    cancel = threading.Event()
    callback = EvalStagesMixin._external_deadline_grace_fn(worker, node, cancel)
    assert callback is not None
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            for index, verdict in enumerate(("extend", "stop")):
                future = pool.submit(callback, "training near end; secret")
                questions = []
                for _ in range(200):
                    questions = client.get("/api/runs/demo/harness-checkpoints", params={
                        "expected_generation": generation}).json()["pending"]
                    if questions:
                        break
                    time.sleep(0.01)
                assert len(questions) == 1 and not future.done()
                q = questions[0]
                assert q["phase_id"] == "deadline_grace"
                assert "secret" not in q["observation"]
                answer = {"expected_generation": generation, "checkpoint_id": q["checkpoint_id"],
                          "action_id": f"deadline-{index}", "verdict": verdict,
                          "reason": "near completed checkpoint" if index == 0 else "no progress"}
                assert client.post("/api/runs/demo/harness-checkpoints", json={
                    **answer, "verdict": "watch"}).status_code == 400
                assert client.post("/api/runs/demo/harness-checkpoints", json=answer).status_code == 200
                result = future.result(timeout=3)
                assert (math.isinf(result) if verdict == "extend" else result == 0.0)
        finally:
            cancel.set()


def test_a_re_measurement_of_an_evaluated_node_asks_no_question_nobody_can_answer(tmp_path):
    """A confirm re-run of an EVALUATED node (the operator's `force_confirm` in external mode) runs
    the same stage chain, and `ask` refuses its lifecycle. Both callbacks retried that refusal
    forever — confirm's cancel fires only when the lifecycle MOVES — so a checked stage or a
    deadline wedged the pass (critic 2026-09-29, driven). MUTATION: drop either
    `except CheckpointSubjectGone` -> its call never returns before the cancel below."""
    rd, store, _client = seeded(tmp_path)
    store.append("node_evaluated", {"node_id": 0, "metric": 1.0})
    with pytest.raises(CheckpointSubjectGone):
        ask(rd, 0, 0, "stage_check", stage="train")
    assert issubclass(CheckpointSubjectGone, ValueError)   # every earlier catcher still catches it
    worker = SimpleNamespace(run_dir=rd, external_harness=True, eval_deadline_grace_s=1.0,
                             _redact=lambda text: text)
    node = SimpleNamespace(id=0, attempt=0)
    cancel = threading.Event()
    check = EvalStagesMixin._external_stage_check_fn(
        worker, node, rd, [{"name": "train", "check": True}], cancel)
    grace = EvalStagesMixin._external_deadline_grace_fn(worker, node, cancel)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            verdict = pool.submit(check, "train", "Saved checkpoint").result(timeout=5)
            extension = pool.submit(grace, "training near end").result(timeout=5)
        finally:
            cancel.set()   # a mutant's spin ends here instead of hanging the session
    # RECORDED inconclusive on the stage row (never a silent pass, never a failure it did not see),
    # and no extension: a missing answer is never permission to extend.
    assert verdict.kind == "inconclusive" and "no pending lifecycle" in verdict.concern
    assert extension == 0.0
    assert not (rd / "harness_checkpoints.jsonl").exists(), "no question was published"


def test_only_a_proven_move_is_the_typed_refusal(tmp_path, monkeypatch):
    """The type means "no question about this lifecycle can EVER be answered", and a caller stops
    asking on it. A read that does not show the node, or shows it at an EARLIER generation, proves
    nothing moved — the read may be behind — so it stays a plain `ValueError` the callbacks retry
    (critic 2026-09-29). MUTATION: fold `node is None` back into the typed branch -> the torn read
    below is the type, and a live stage check would be recorded inconclusive over a hiccup."""
    import looplab.harness.checkpoints as checkpoints

    rd, store, _client = seeded(tmp_path)
    with pytest.raises(ValueError) as behind:
        ask(rd, 0, 1, "stage_check", stage="train")         # the log is still at generation 0
    assert not isinstance(behind.value, CheckpointSubjectGone)
    real = checkpoints.EventStore.read_all
    monkeypatch.setattr(checkpoints.EventStore, "read_all", lambda self: [])
    with pytest.raises(ValueError) as torn:
        ask(rd, 0, 0, "stage_check", stage="train")         # a read that shows no node at all
    assert not isinstance(torn.value, CheckpointSubjectGone)
    monkeypatch.setattr(checkpoints.EventStore, "read_all", real)
    assert ask(rd, 0, 0, "stage_check", stage="train")["node_generation"] == 0
    store.append("node_reset", {"node_id": 0, "from_stage": "eval"})
    with pytest.raises(CheckpointSubjectGone):
        ask(rd, 0, 0, "stage_check", stage="train")         # generation 1 now: proven moved


def test_a_final_observation_of_a_reset_lifecycle_ends_quietly(tmp_path):
    """The watcher's final pass re-raises a failed observation, on purpose: the final gate must not
    skip one. A lifecycle a reset MOVED is not a failed observation — nothing about it can be
    asked — and raising it failed an attempt that no longer exists (critic 2026-09-29).
    MUTATION: drop `except CheckpointSubjectGone` in `observe_external_eval` -> this raises."""
    rd, store, _client = seeded(tmp_path)
    workdir = rd / "nodes" / "node_0"
    workdir.mkdir(parents=True)
    snapshot = snapshot_training_logs(workdir)
    (workdir / "eval.log").write_text("epoch 1 loss=1.5\n")
    store.append("node_reset", {"node_id": 0, "from_stage": "eval"})
    a = SimpleNamespace(workdir=workdir, node_id=0, generation=0,
                        _log_plan=eval_log_plan([]), _log_snapshot=snapshot,
                        _live_questions=[], kill_signal={}, _seen={}, start_seq=1, node=None)
    asked = []
    engine = SimpleNamespace(run_dir=rd, _eval_spec={"metric": {"kind": "stdout_json"}},
                             _monitor_cadence=lambda: 600.0, _redact=lambda value: value,
                             _train_monitor_kill=False, store=store, _write_lock=anyio.Lock(),
                             _eval_intervention_seen=lambda *args: asked.append(args) or "reset")

    async def final_review():
        with anyio.fail_after(10):
            await observe_external_eval(engine, a, threading.Event(), "train_monitor",
                                        final_pass=True)

    anyio.run(final_review)
    assert a._live_questions == [] and a.kill_signal == {}
    assert not (rd / "harness_checkpoints.jsonl").exists(), "no question was published"
    # The final pass runs after the intervention watcher stopped, so the reset it found is handed to
    # the settle, which records a superseded lifecycle instead of an ordinary stale terminal.
    assert a._seen == {"kind": "reset"} and asked == [(0, 0, 1, None)]


def test_agent_deadline_answer_changes_real_stage_outcome_and_records_grace(tmp_path):
    rd, store, client = seeded(tmp_path)
    generation = run_generation_token(store.read_all())
    (rd / "slow.py").write_text(
        "import json,time\n"
        "for _ in range(12):\n"
        "    print('progress', flush=True); time.sleep(0.1)\n"
        "print(json.dumps({'metric': 0.5}), flush=True)\n", encoding="utf-8")
    worker = SimpleNamespace(run_dir=rd, external_harness=True, eval_deadline_grace_s=2.0,
                             _redact=lambda value: value)
    cancel = threading.Event()
    callback = EvalStagesMixin._external_deadline_grace_fn(
        worker, SimpleNamespace(id=0, attempt=0), cancel, stage_name=lambda: "train")
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            future = pool.submit(run_command_eval, [sys.executable, "slow.py"], str(rd), 0.5,
                                 {"kind": "stdout_json", "key": "metric"},
                                 stages=[{"name": "train", "command": [sys.executable, "slow.py"]}],
                                 on_deadline=callback, deadline_grace_max_s=2.0)
            questions = []
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not future.done():
                questions = client.get("/api/runs/demo/harness-checkpoints", params={
                    "expected_generation": generation}).json()["pending"]
                if questions:
                    break
                time.sleep(0.01)
            assert len(questions) == 1 and not future.done(), (
                future.result() if future.done() else "checkpoint did not open within 10s")
            assert questions[0]["stage"] == "train"
            response = client.post("/api/runs/demo/harness-checkpoints", json={
                "expected_generation": generation,
                "checkpoint_id": questions[0]["checkpoint_id"],
                "action_id": "deadline-real-eval", "verdict": "extend",
                "reason": "allow one bounded extension"})
            assert response.status_code == 200, response.text
            result = future.result(timeout=8)
            assert result.metric == 0.5
            assert result.stages[0]["deadline_grace_s"] == 2.0
        finally:
            cancel.set()


def test_monitor_answer_cannot_claim_kill_without_authority_or_after_terminal(tmp_path):
    rd, store, client = seeded(tmp_path)
    generation = run_generation_token(store.read_all())
    q = ask(rd, 0, 0, "asha_live", observation="objective=0.4", kill_enabled=False)
    body = {"expected_generation": generation, "checkpoint_id": q["checkpoint_id"],
            "action_id": "rank-1", "verdict": "abort", "reason": "under threshold"}
    assert client.post("/api/runs/demo/harness-checkpoints", json=body).status_code == 400
    body["verdict"] = "watch"
    assert client.post("/api/runs/demo/harness-checkpoints", json=body).status_code == 200
    assert answer_for(rd, q["checkpoint_id"])["verdict"] == "watch"
    next_q = ask(rd, 0, 0, "train_monitor", observation="loss=1", kill_enabled=True)
    store.append("node_failed", {"node_id": 0, "generation": 0,
                                 "error": "external stop", "reason": "aborted"})
    assert client.post("/api/runs/demo/harness-checkpoints", json=body).json()["replayed"]
    assert client.post("/api/runs/demo/harness-checkpoints", json={**body,
                       "checkpoint_id": next_q["checkpoint_id"],
                       "action_id": "monitor-2", "verdict": "abort"}).status_code == 409


def test_reclaimed_evaluator_hides_stale_unanswered_checkpoint(tmp_path):
    rd, store, client = seeded(tmp_path)
    generation = run_generation_token(store.read_all())
    store.append("eval_invocation_claimed", {"node_id": 0, "generation": 0,
                                               "attempt": 0, "invocation_id": "same-id"})
    stale = ask(rd, 0, 0, "stage_check", stage="prep", observation="done")
    store.append("eval_invocation_claimed", {"node_id": 0, "generation": 0,
                                               "attempt": 0, "invocation_id": "same-id",
                                               "after_interrupted_attempt": True})
    assert not client.get("/api/runs/demo/harness-checkpoints",
                          params={"expected_generation": generation}).json()["pending"]
    body = {"expected_generation": generation, "checkpoint_id": stale["checkpoint_id"],
            "action_id": "old-answer", "verdict": "proceed", "reason": "old attempt"}
    assert client.post("/api/runs/demo/harness-checkpoints", json=body).status_code == 409
    fresh = ask(rd, 0, 0, "stage_check", stage="prep", observation="done again")
    assert client.get("/api/runs/demo/harness-checkpoints",
                      params={"expected_generation": generation}).json()["pending"][0][
                          "checkpoint_id"] == fresh["checkpoint_id"]


def test_real_pipeline_waits_for_external_check_before_next_stage(tmp_path):
    rd, store, client = seeded(tmp_path)
    generation = run_generation_token(store.read_all())
    workdir = rd / "nodes" / "node_0"
    workdir.mkdir(parents=True)
    stages = [{"name": "prep", "command": [sys.executable, "-c", "print('prepared')"],
               "check": True},
              {"name": "score", "command": [sys.executable, "-c",
                "import json; open('score_ran','w').write('yes'); print(json.dumps({'metric': 0.9}))"]}]
    worker = SimpleNamespace(run_dir=rd, _redact=lambda text: text)
    fn = EvalStagesMixin._external_stage_check_fn(
        worker, SimpleNamespace(id=0, attempt=0), workdir, stages, threading.Event())
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run_command_eval, [sys.executable, "-c", "pass"],
                             str(workdir), 15, {"kind": "stdout_json", "key": "metric"},
                             stages=stages, check_fn=fn)
        for _ in range(200):
            questions = client.get("/api/runs/demo/harness-checkpoints",
                                   params={"expected_generation": generation}).json()["pending"]
            if questions:
                break
            time.sleep(0.01)
        assert len(questions) == 1
        assert not (workdir / "score_ran").exists()
        response = client.post("/api/runs/demo/harness-checkpoints", json={
            "expected_generation": generation, "checkpoint_id": questions[0]["checkpoint_id"],
            "action_id": "prep-ok", "verdict": "proceed", "reason": "prep completed"})
        assert response.status_code == 200, response.text
        result = future.result(timeout=10)
        assert (workdir / "score_ran").read_text() == "yes"
        assert result.metric == 0.9


def test_enabled_live_monitor_opens_question_and_agent_answers(tmp_path):
    rd, store, client = seeded(tmp_path)
    generation = run_generation_token(store.read_all())
    workdir = rd / "nodes" / "node_0"
    workdir.mkdir(parents=True)
    snapshot = snapshot_training_logs(workdir)
    (workdir / "eval.log").write_text("epoch 1 loss=1.5\n")
    a = SimpleNamespace(workdir=workdir, node_id=0, generation=0,
                        _log_plan=eval_log_plan([]), _log_snapshot=snapshot,
                        _live_questions=[], kill_signal={})
    engine = SimpleNamespace(run_dir=rd, _eval_spec={"metric": {"kind": "stdout_json"}},
                             _monitor_cadence=lambda: 0.02, _redact=lambda value: value,
                             _train_monitor_kill=False, store=store, _write_lock=anyio.Lock())
    cancel = threading.Event()

    async def scenario():
        async with anyio.create_task_group() as group:
            group.start_soon(observe_external_eval, engine, a, cancel, "train_monitor")
            with anyio.fail_after(4):
                while not a._live_questions:
                    await anyio.sleep(0.01)
            questions = client.get("/api/runs/demo/harness-checkpoints",
                                   params={"expected_generation": generation}).json()["pending"]
            assert len(questions) == 1 and questions[0]["phase_id"] == "train_monitor"
            assert questions[0]["kill_enabled"] is False
            response = client.post("/api/runs/demo/harness-checkpoints", json={
                "expected_generation": generation, "checkpoint_id": questions[0]["checkpoint_id"],
                "action_id": "monitor-ok", "verdict": "continue", "reason": "loss is finite"})
            assert response.status_code == 200, response.text
            with anyio.fail_after(4):
                while not any(event.type == "train_monitor_alert" for event in store.read_all()):
                    await anyio.sleep(0.01)
            cancel.set()
            group.cancel_scope.cancel()

    anyio.run(scenario)
    assert answer_for(rd, a._live_questions[0])["verdict"] == "continue"
    assert any(event.type == "train_monitor_alert" and
               event.data.get("source") == "external_agent"
               for event in store.read_all())


def test_fast_external_training_still_requires_final_monitor_answer(tmp_path):
    rd, store, client = seeded(tmp_path)
    generation = run_generation_token(store.read_all())
    workdir = rd / "nodes" / "node_0"
    workdir.mkdir(parents=True)
    snapshot = snapshot_training_logs(workdir)
    (workdir / "eval.log").write_text("epoch 1 loss=1.5\n")
    a = SimpleNamespace(workdir=workdir, node_id=0, generation=0,
                        _log_plan=eval_log_plan([]), _log_snapshot=snapshot,
                        _live_questions=[], kill_signal={})
    engine = SimpleNamespace(run_dir=rd, _eval_spec={"metric": {"kind": "stdout_json"}},
                             _monitor_cadence=lambda: 600.0, _redact=lambda value: value,
                             _train_monitor_kill=False, store=store, _write_lock=anyio.Lock())

    async def scenario():
        async with anyio.create_task_group() as group:
            async def final_review():
                await observe_external_eval(engine, a, threading.Event(), "train_monitor",
                                            final_pass=True)
            group.start_soon(final_review)
            with anyio.fail_after(4):
                while not a._live_questions:
                    await anyio.sleep(0.01)
            questions = client.get("/api/runs/demo/harness-checkpoints",
                                   params={"expected_generation": generation}).json()["pending"]
            assert len(questions) == 1 and not questions[0]["kill_enabled"]
            assert client.post("/api/runs/demo/harness-checkpoints", json={
                "expected_generation": generation, "checkpoint_id": questions[0]["checkpoint_id"],
                "action_id": "fast-monitor-ok", "verdict": "continue", "reason": "healthy"}).status_code == 200
        await observe_external_eval(engine, a, threading.Event(), "train_monitor",
                                    final_pass=True)

    anyio.run(scenario)
    assert len(a._live_questions) == 1
    assert answer_for(rd, a._live_questions[0])["verdict"] == "continue"


def test_asha_stop_requires_same_resource_evidence_and_grace(tmp_path, monkeypatch):
    import looplab.engine.external_watch as watch

    rd, store, client = seeded(tmp_path)
    generation = run_generation_token(store.read_all())
    workdir = rd / "nodes" / "node_0"
    workdir.mkdir(parents=True)
    snapshot = snapshot_training_logs(workdir)
    (workdir / "eval.log").write_text('{"metric": 0.9, "epoch": 2}\n')
    monkeypatch.setattr(watch, "latest_intermediate_sample",
                        lambda *args: IntermediateSample(0.9, "epoch", 2))
    monkeypatch.setattr(watch, "sibling_final_metrics", lambda *args: [0.2])
    monkeypatch.setattr(watch, "sibling_metrics_at_resource", lambda *args: [0.2])
    a = SimpleNamespace(workdir=workdir, node_id=0, generation=0,
                        _log_plan=eval_log_plan([]), _log_snapshot=snapshot,
                        _live_questions=[], kill_signal={})
    engine = SimpleNamespace(run_dir=rd, store=store,
                             _eval_spec={"metric": {"kind": "stdout_json", "key": "metric",
                                                    "resource_key": "epoch"}},
                             _asha_cadence=lambda: 0.02, _redact=lambda value: value,
                             _asha_live_min_siblings=1, _asha_live_quantile=0.5,
                             _asha_live_kill=True, _write_lock=anyio.Lock())
    cancel = threading.Event()

    async def scenario():
        async with anyio.create_task_group() as group:
            group.start_soon(observe_external_eval, engine, a, cancel, "asha_live")
            for index in range(3):
                with anyio.fail_after(5):
                    while len(a._live_questions) <= index:
                        await anyio.sleep(0.01)
                q = client.get("/api/runs/demo/harness-checkpoints",
                               params={"expected_generation": generation}).json()["pending"][-1]
                assert q["kill_enabled"] is (index == 2)
                response = client.post("/api/runs/demo/harness-checkpoints", json={
                    "expected_generation": generation, "checkpoint_id": q["checkpoint_id"],
                    "action_id": f"rank-{index}",
                    "verdict": "watch" if index < 2 else "abort",
                    "reason": "below same-resource peers"})
                assert response.status_code == 200, response.text
            with anyio.fail_after(5):
                while not cancel.is_set():
                    await anyio.sleep(0.01)
            group.cancel_scope.cancel()

    anyio.run(scenario)
    assert a.kill_signal["terminal_reason"] == "asha_underperforming"
    assert any(event.type == "asha_rank" and event.data.get("checkpoint_id")
               for event in store.read_all())


def test_all_five_canonical_job_roles_map_without_granting_kill_to_prepare_profile_recovery():
    expected = {"prepare": "work", "profile": "work", "fit": "training",
                "score": "score", "recovery": "work"}
    assert set(expected) == {"prepare", "profile", "fit", "score", "recovery"}
    for role, log_role in expected.items():
        assert eval_log_plan([], job_role=role).roles["eval.log"][1] == log_role


def test_blocked_post_eval_reader_times_out_cleanly_and_fences_late_write(tmp_path, monkeypatch):
    import looplab.engine.external_watch as watch

    rd, store, _client = seeded(tmp_path)
    workdir = rd / "nodes" / "node_0"
    workdir.mkdir(parents=True)
    snapshot = snapshot_training_logs(workdir)
    (workdir / "eval.log").write_text("epoch 1 loss=1.5\n")
    a = SimpleNamespace(workdir=workdir, node_id=0, generation=0,
                        _log_plan=eval_log_plan([]), _log_snapshot=snapshot,
                        _live_questions=[], kill_signal={}, _seen={},
                        _external_observed_phases=set(), res=SimpleNamespace(exit_code=0),
                        node=SimpleNamespace(kind=None),
                        state=SimpleNamespace(objective_key="metric", direction="max"),
                        advisory_review_status="not_required")
    engine = SimpleNamespace(run_dir=rd, _eval_spec={"metric": {"kind": "stdout_json"}},
                             _monitor_cadence=lambda: 600.0, _redact=lambda value: value,
                             _train_monitor=True, _asha_live=False, _train_monitor_kill=False,
                             store=store, _write_lock=anyio.Lock())
    entered, release = threading.Event(), threading.Event()
    real_reader = watch.read_training_tail_raw

    def blocked_reader(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real_reader(*args, **kwargs)

    monkeypatch.setattr(watch, "read_training_tail_raw", blocked_reader)

    async def scenario():
        async with anyio.create_task_group() as group:
            group.start_soon(watch.settle_post_eval_watch, engine, a, False, 0.1)
            await anyio.to_thread.run_sync(lambda: entered.wait(2))
            store.append("node_evaluated", {"node_id": 0, "generation": 0, "attempt": 0,
                                            "metric": 0.5})
            await anyio.sleep(0.2)
            release.set()

    started = time.monotonic()
    anyio.run(scenario)
    assert time.monotonic() - started < 2
    assert a.advisory_review_status == "evidence_unavailable"
    assert not (rd / "harness_checkpoints.jsonl").exists()


def test_checkpoint_write_revalidates_the_lifecycle_under_the_event_lock(tmp_path, monkeypatch):
    import looplab.harness.checkpoints as checkpoints
    from looplab.core.models import Event

    rd, store, _client = seeded(tmp_path)
    initial = store.read_all()
    calls = 0

    def moving_events(path):
        nonlocal calls
        calls += 1
        if calls == 1:
            return initial
        return [*initial, Event(seq=len(initial), ts=1.0, type="node_evaluated",
                                data={"node_id": 0, "generation": 0, "attempt": 0, "metric": 0.5})]

    monkeypatch.setattr(checkpoints, "_events", moving_events)
    with pytest.raises(CheckpointSubjectGone):
        ask(rd, 0, 0, "train_monitor", observation="late observation")
    assert calls == 2 and not (rd / "harness_checkpoints.jsonl").exists()


def test_completed_and_unanswered_closures_cannot_write_after_terminal(tmp_path):
    from looplab.harness.checkpoints import close_completed_observations, close_unanswered

    rd, store, _client = seeded(tmp_path)
    question = ask(rd, 0, 0, "train_monitor", observation="before terminal")
    store.append("node_evaluated", {"node_id": 0, "generation": 0, "attempt": 0, "metric": 0.5})
    assert close_completed_observations(rd, [question["checkpoint_id"]], 0, 0) == []
    assert close_unanswered(rd, [question["checkpoint_id"]], "late") == []
    rows = [json.loads(line) for line in (rd / "harness_checkpoints.jsonl").read_text().splitlines()]
    assert [row["type"] for row in rows] == ["question"]


def test_stalled_advisory_journal_does_not_hold_event_append_lock(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    import looplab.harness.checkpoints as checkpoints

    rd, store, _client = seeded(tmp_path)
    entered, release, cancelled = [threading.Event() for _ in range(3)]
    real = checkpoints._rows

    def stall(path):
        entered.set()
        assert release.wait(5)
        return real(path)

    monkeypatch.setattr(checkpoints, "_rows", stall)
    with ThreadPoolExecutor(max_workers=2) as pool:
        question = pool.submit(ask, rd, 0, 0, "train_monitor", advisory_cancel=cancelled)
        assert entered.wait(2)
        terminal = pool.submit(store.append, "node_evaluated", {"node_id": 0, "metric": 1})
        try:
            assert terminal.result(timeout=1).type == "node_evaluated"
        finally:
            cancelled.set()
            release.set()
        with pytest.raises(CheckpointSubjectGone, match="deadline"):
            question.result(timeout=2)
    assert not (rd / "harness_checkpoints.jsonl").exists()
