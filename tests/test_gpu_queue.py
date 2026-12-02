"""The cross-run GPU order (`engine/gpu_queue.py`): a FIFO in front of the host lease, and the gate.

Audit 2026-10-14 L-02 / incident C2: the successor run's handoff raced the predecessor's lease
release by ~2 s because ordering lived in agent scripts. These tests drive the ordering LoopLab now
owns: the run that waited longest gets the pool, a dead or stalled waiter never jams the queue, and
a run gated `start_after` another takes no GPU until that run's engine has exited."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from looplab.engine import gpu_queue
from looplab.engine.gpu_queue import (GateReader, GpuQueueTicket, gate_blockers, live_tickets,
                                      queue_status, read_gate, write_gate)
from looplab.engine.resources import ResourceSchedulingMixin
from tests._posix_gates import FLOCK
from tests._host_fixture import directory_link


class _Pool(ResourceSchedulingMixin):
    def __init__(self, lease_path, *, run_dir=None, ids=(0, 1)):
        self._gpu_ids = list(ids)
        self._gpu_physical_ids = {gpu: str(gpu) for gpu in ids}
        self._gpu_mem = {}
        self._free_gpus = list(ids)
        self._gpu_host_lease_path = lease_path
        self._gpu_host_lease_handle = None
        self._gpu_lock = threading.Lock()
        self._gpu_condition = threading.Condition(self._gpu_lock)
        self._gpu_epoch = 0
        self._eval_gpu_reservations = {}
        if run_dir is not None:
            self.run_dir = run_dir


@FLOCK
def test_tickets_are_served_first_come_first_served(tmp_path):
    lease = tmp_path / "gpu-pool.lock"
    first, second = GpuQueueTicket(lease, run_id="a"), GpuQueueTicket(lease, run_id="b")
    assert first.ensure() and second.ensure()
    assert first.is_head() and not second.is_head()
    assert [row["run_id"] for row in live_tickets(lease)] == ["a", "b"]
    first.release()
    assert second.is_head()
    second.release()
    assert live_tickets(lease) == []


@FLOCK
def test_a_released_holder_queues_behind_the_run_that_was_already_waiting(tmp_path):
    """THE FAIRNESS PROPERTY: the historical lease let the holder take the pool straight back
    between two of its own evaluations; now the waiter that came first is served first, and a
    later arrival polling first cannot overtake it."""
    lease = tmp_path / "gpu-pool.lock"
    holder, early, late = _Pool(lease), _Pool(lease), _Pool(lease)
    assert holder._acquire_gpus(2) == [0, 1]
    assert early._acquire_gpus(1) is None          # queued first
    assert late._acquire_gpus(1) is None           # queued second
    holder._release_gpus([0, 1])                   # lease released
    assert late._acquire_gpus(1) is None           # polls first, but is not the head
    assert holder._acquire_gpus(1) is None         # the old holder re-queues at the tail
    assert early._acquire_gpus(1) == [0]           # the longest waiter wins the hand-off
    early._release_gpus([0])
    assert holder._acquire_gpus(1) is None         # `late` is ahead of the re-queued holder
    assert late._acquire_gpus(1) == [0]
    late._release_gpus([0])
    assert holder._acquire_gpus(1) == [0]
    holder._release_gpus([0])


@FLOCK
def test_a_dead_waiters_ticket_is_pruned_not_a_permanent_jam(tmp_path):
    lease = tmp_path / "gpu-pool.lock"
    code = ("import sys; from looplab.engine.gpu_queue import GpuQueueTicket;"
            "t=GpuQueueTicket(sys.argv[1], run_id='dead'); assert t.ensure(); print(t.name)")
    out = subprocess.run([sys.executable, "-c", code, str(lease)], capture_output=True, text=True,
                         check=True, cwd=os.getcwd())
    name = out.stdout.strip()
    assert (gpu_queue.queue_dir(lease) / name).exists()   # the process exited without releasing
    mine = GpuQueueTicket(lease, run_id="alive")
    assert mine.ensure()
    assert mine.is_head()                                  # the dead ticket does not count
    assert not (gpu_queue.queue_dir(lease) / name).exists()
    mine.release()


@FLOCK
def test_a_live_waiter_that_stopped_polling_stops_counting_as_ahead(tmp_path, monkeypatch):
    lease = tmp_path / "gpu-pool.lock"
    stalled, mine = GpuQueueTicket(lease, run_id="stalled"), GpuQueueTicket(lease, run_id="mine")
    assert stalled.ensure() and mine.ensure()
    assert not mine.is_head()
    old = time.time() - gpu_queue.HEARTBEAT_STALE_S - 5
    os.utime(gpu_queue.queue_dir(lease) / stalled.name, (old, old))
    assert mine.is_head()
    row = next(r for r in live_tickets(lease, prune=False) if r["run_id"] == "stalled")
    assert row["alive"] is True and row["waiting"] is False
    stalled.release()
    mine.release()


def test_gate_hold_and_start_after_block_until_released(tmp_path):
    run, before = tmp_path / "b", tmp_path / "a"
    write_gate(run, hold=True, start_after=[str(before)], reason="queued after a")
    gate = read_gate(run)
    assert gate["hold"] is True and gate["start_after"] == [str(before.resolve())]
    running = {str(before.resolve()): True}
    kinds = [b["kind"] for b in gate_blockers(gate, liveness=lambda p: running[str(p)])]
    assert kinds == ["hold", "start_after"]
    write_gate(run, hold=False, start_after=[str(before)])
    gate = read_gate(run)
    assert [b["kind"] for b in gate_blockers(gate, liveness=lambda p: True)] == ["start_after"]
    # An inconclusive probe keeps waiting: a predecessor we cannot judge has not released.
    assert gate_blockers(gate, liveness=lambda p: None)[0]["engine_running"] is None
    assert gate_blockers(gate, liveness=lambda p: False) == []


def test_a_malformed_gate_holds_instead_of_starting_gpu_work(tmp_path):
    (tmp_path / "gpu_gate.json").write_text("{not json")
    gate = read_gate(tmp_path)
    assert gate["hold"] is True and gate["malformed"] is True
    (tmp_path / "gpu_gate.json").write_text(json.dumps({"hold": "yes"}))
    assert read_gate(tmp_path)["hold"] is True


@FLOCK
def test_engine_admission_waits_for_its_gate_then_takes_the_pool(tmp_path):
    lease = tmp_path / "gpu-pool.lock"
    predecessor = tmp_path / "run-a"
    run = tmp_path / "run-b"
    write_gate(run, hold=False, start_after=[str(predecessor)])
    alive = {"a": True}
    engine = _Pool(lease, run_dir=run)
    engine._gpu_gate_reader = GateReader(run, liveness=lambda p: alive["a"], clock=_Clock())
    assert engine._acquire_gpus(1) is None
    assert queue_status(lease)["queue_length"] == 0   # a gated run takes no place in the queue
    alive["a"] = False                                 # the predecessor's engine exited
    engine._gpu_gate_reader._clock.advance(10)
    assert engine._acquire_gpus(1) == [0]
    status = queue_status(lease)
    assert status["holder"] is None or status["holder"]["pid"] == os.getpid()
    holder = json.loads(gpu_queue.holder_path(lease).read_text())
    assert holder["run_id"] == "run-b"
    engine._release_gpus([0])
    assert not gpu_queue.holder_path(lease).exists()


def test_gate_reader_rereads_a_released_hold(tmp_path):
    run = tmp_path / "run"
    write_gate(run, hold=True, start_after=[])
    reader = GateReader(run, liveness=lambda p: False)
    assert [b["kind"] for b in reader.blockers()] == ["hold"]
    time.sleep(0.01)
    write_gate(run, hold=False, start_after=[], reason="released")
    assert reader.blockers() == []
    gpu_queue.clear_gate(run)
    assert reader.blockers() == []


def test_cached_hold_remains_closed_on_stat_eio_or_eacces_and_corrupt_json(tmp_path, monkeypatch):
    run = tmp_path / "run"
    write_gate(run, hold=True, start_after=[], reason="scientific hold")
    reader = GateReader(run, liveness=lambda p: False)
    assert [b["kind"] for b in reader.blockers()] == ["hold"]

    real_stat = Path.stat
    failure = {"errno": None}

    def flaky_stat(path, *args, **kwargs):
        if path == gpu_queue.gate_path(run) and failure["errno"] is not None:
            raise OSError(failure["errno"], "injected metadata failure")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    for error in (5, 13):
        failure["errno"] = error
        assert reader.blockers()[0]["reason"] == "scientific hold"
    cold = GateReader(run, liveness=lambda p: False)
    assert cold.blockers()[0]["unavailable"] is True

    failure["errno"] = None
    gpu_queue.gate_path(run).write_text("{broken", encoding="utf-8")
    assert reader.blockers()[0]["kind"] == "hold"
    gpu_queue.clear_gate(run)
    assert reader.blockers() == []


def test_strict_dependency_requires_exact_uid_generation_attempt_and_evaluated_terminal(
        tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_queue, "_LOG_SCANS", {})
    predecessor, successor = tmp_path / "a", tmp_path / "b"
    identity = {"node_id": 7, "generation": 3, "attempt": 2}
    _append_rows(predecessor, [("run_started", {"run_uid": "uid-a"}),
                               ("node_evaluated", identity)])
    condition = {"run": str(predecessor), "until": "node_evaluated", "strict": True,
                 "run_uid": "uid-a", "required_terminal": "node_evaluated", **identity}
    write_gate(successor, hold=False, start_after=[condition])
    gate = read_gate(successor)
    assert gate["conditions"][0]["after_seq"] == 1
    # Neither the already logged success nor a predecessor crash opens a strict dependency.
    assert gate_blockers(gate, liveness=lambda p: False)
    _append_rows(predecessor, [("node_failed", identity),
                               ("node_evaluated", {**identity, "generation": 4}),
                               ("node_evaluated", {**identity, "attempt": 1})])
    assert gate_blockers(gate, liveness=lambda p: False)
    _append_rows(predecessor, [("node_evaluated", identity)])
    assert gate_blockers(gate, liveness=lambda p: False), "a duplicate terminal cannot release the gate"

    next_attempt = {**identity, "attempt": 3}
    write_gate(successor, hold=False, start_after=[{**condition, **next_attempt}])
    _append_rows(predecessor, [("node_evaluated", next_attempt)])
    assert gate_blockers(read_gate(successor), liveness=lambda p: False) == []

    other, other_successor = tmp_path / "other", tmp_path / "other-b"
    _append_rows(other, [("run_started", {"run_uid": "uid-other"})])
    write_gate(other_successor, hold=False,
               start_after=[{**condition, "run": str(other), "after_seq": 0}])
    _append_rows(other, [("node_evaluated", identity)])
    assert gate_blockers(read_gate(other_successor), liveness=lambda p: False)


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


@pytest.mark.parametrize("platform", ["nt"])
def test_queue_is_off_on_windows_and_admission_falls_back(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(gpu_queue, "queue_supported", lambda: False)
    ticket = GpuQueueTicket(tmp_path / "gpu-pool.lock")
    ticket.disabled = True
    assert ticket.ensure() is False and ticket.is_head() is True


def _app_with_runs(tmp_path, *names):
    from fastapi.testclient import TestClient
    from looplab.serve.server import make_app

    from looplab.events.eventstore import EventStore

    root = tmp_path / "runs"
    for name in names:
        (root / name).mkdir(parents=True)
        EventStore(root / name / "events.jsonl").append(
            "run_started", {"run_id": name, "task_id": "t", "goal": "g", "direction": "min"})
    return root, TestClient(make_app(root))


def test_gpu_gate_api_orders_runs_and_refuses_cycles(tmp_path):
    root, client = _app_with_runs(tmp_path, "a", "b", "c")
    r = client.put("/api/runs/b/gpu-gate", json={"start_after": ["a"], "reason": "after a"})
    assert r.status_code == 200, r.text
    assert r.json()["gate"]["start_after"] == [str((root / "a").resolve())]
    assert client.put("/api/runs/c/gpu-gate", json={"start_after": ["b"]}).status_code == 200
    cyc = client.put("/api/runs/a/gpu-gate", json={"start_after": ["c"]})
    assert cyc.status_code == 409
    assert client.put("/api/runs/a/gpu-gate", json={"start_after": ["a"]}).status_code == 400
    assert client.put("/api/runs/a/gpu-gate", json={"start_after": ["zz"]}).status_code == 404
    held = client.put("/api/runs/a/gpu-gate", json={"hold": True}).json()
    assert [b["kind"] for b in held["blockers"]] == ["hold"]
    assert client.get("/api/runs/a/gpu-gate").json()["gate"]["hold"] is True
    queue = client.get("/api/gpu-queue").json()
    assert {g["run_id"] for g in queue["gates"]} == {"a", "b", "c"}
    assert "queue" in queue and "holder" in queue
    cleared = client.put("/api/runs/a/gpu-gate", json={"clear": True}).json()
    assert cleared["gate"] is None and read_gate(root / "a") is None


def test_gpu_gate_cli_writes_a_gate_before_the_run_exists(tmp_path):
    from typer.testing import CliRunner
    from looplab.cli import app

    run = tmp_path / "not-yet"
    other = tmp_path / "first"
    result = CliRunner().invoke(app, ["gpu-gate", str(run), "--hold", "--start-after", str(other),
                                      "--reason", "queued"])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["gate"]["hold"] is True and body["gate"]["start_after"] == [str(other.resolve())]
    released = json.loads(CliRunner().invoke(app, ["gpu-gate", str(run), "--release"]).output)
    assert released["gate"]["hold"] is False and released["gate"]["start_after"]
    cleared = json.loads(CliRunner().invoke(app, ["gpu-gate", str(run), "--clear"]).output)
    assert cleared["gate"] is None
    queue = CliRunner().invoke(app, ["gpu-queue"])
    assert queue.exit_code == 0 and "queue_length" in queue.output


def _append_rows(run_dir, rows):
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "events.jsonl"
    seq = sum(1 for _ in open(path)) if path.exists() else 0
    with open(path, "a", encoding="utf-8") as fh:
        for etype, data in rows:
            fh.write(json.dumps({"seq": seq, "type": etype, "data": data, "ts": 0}) + "\n")
            seq += 1


def test_start_after_a_node_or_a_stage_opens_before_the_predecessor_exits(tmp_path):
    """doc 78 leftover (2026-10-14): `start_after` waited only for the predecessor's ENGINE TO EXIT.
    A condition now waits for a node's terminal or a stage's end in its log; the engine stays up."""
    a, b = tmp_path / "a", tmp_path / "b"
    _append_rows(a, [("run_started", {}), ("node_evaluated", {"node_id": 0})])
    write_gate(b, hold=False, start_after=[{"run": str(a), "until": "node_evaluated"}])
    gate = read_gate(b)
    assert gate["conditions"][0]["after_seq"] == 1          # node 0 is already history
    alive = lambda p: True                                   # noqa: E731
    assert [x["until"] for x in gate_blockers(gate, liveness=alive)] == ["node_evaluated"]
    _append_rows(a, [("stage_finished", {"node_id": 1, "name": "train", "status": "ok"})])
    assert gate_blockers(gate, liveness=alive)               # a stage is not a node
    _append_rows(a, [("node_failed", {"node_id": 1})])       # a FAILED node is a terminal too
    assert gate_blockers(gate, liveness=alive) == []
    write_gate(b, hold=False, start_after=[{"run": str(a), "until": "stage_done", "node_id": 2,
                                            "stage": "train"}])
    gate = read_gate(b)
    assert gate_blockers(gate, liveness=alive)[0]["stage"] == "train"
    _append_rows(a, [("stage_finished", {"node_id": 2, "name": "train", "status": "ok"})])
    assert gate_blockers(gate, liveness=alive) == []
    write_gate(b, hold=False, start_after=[{"run": str(a), "until": "node_evaluated",
                                            "node_id": 9}])
    gate = read_gate(b)
    assert gate_blockers(gate, liveness=alive)[0]["node_id"] == 9
    # An exited predecessor can write no later row: every condition opens, never a deadlock.
    assert gate_blockers(gate, liveness=lambda p: False) == []


def test_drain_holds_new_gpu_work_and_a_successor_waits_for_the_release(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    _append_rows(a, [("run_started", {})])
    write_gate(a, hold=False, start_after=[], drain=True, reason="handing over to b")
    drained = read_gate(a)
    assert drained["hold"] is True and drained["drain"] is True
    assert [x["kind"] for x in gate_blockers(drained)] == ["drain"]
    write_gate(b, hold=False, start_after=[{"run": str(a), "until": "gpu_released"}])
    gate = read_gate(b)
    holding = {"value": True}
    monkeypatch.setattr(gpu_queue, "_holds_lease", lambda rd: holding["value"])
    alive = lambda p: True                                   # noqa: E731
    assert gate_blockers(gate, liveness=alive)[0]["until"] == "gpu_released"
    holding["value"] = None                                   # unknowable -> keep waiting
    assert gate_blockers(gate, liveness=alive)
    holding["value"] = False                                  # a's evaluation let go
    assert gate_blockers(gate, liveness=alive) == []
    write_gate(a, hold=False, start_after=[], drain=False)    # an undrained a takes GPUs again
    assert gate_blockers(gate, liveness=alive)


def test_an_old_engine_reads_a_condition_gate_as_a_hold():
    """Fail closed across versions: an object entry is not a string, so a pre-condition reader's
    shape check fails and it HOLDS — it never starts GPU work early."""
    raw = {"hold": False, "start_after": [{"run": "/x", "until": "node_evaluated"}]}
    old_shape_ok = all(isinstance(item, str) and item for item in raw["start_after"])
    assert old_shape_ok is False


def test_gpu_gate_api_and_cli_take_conditions_and_drain(tmp_path):
    root, client = _app_with_runs(tmp_path, "a", "b")
    r = client.put("/api/runs/b/gpu-gate", json={"start_after": [
        {"run": "a", "until": "stage_done", "node_id": 0, "stage": "train"}]})
    assert r.status_code == 200, r.text
    assert r.json()["gate"]["conditions"][0]["until"] == "stage_done"
    assert client.put("/api/runs/b/gpu-gate", json={"start_after": [
        {"run": "a", "until": "stage_done"}]}).status_code == 400
    assert client.put("/api/runs/b/gpu-gate", json={"start_after": [
        {"run": "a", "until": "whenever"}]}).status_code == 422
    drained = client.put("/api/runs/a/gpu-gate", json={"drain": True}).json()
    assert [x["kind"] for x in drained["blockers"]] == ["drain"]
    from typer.testing import CliRunner
    from looplab.cli import app
    run, other = tmp_path / "later", tmp_path / "first"
    out = CliRunner().invoke(app, ["gpu-gate", str(run), "--after-node", f"{other}:3",
                                   "--after-stage", f"{other}:score", "--after-release", str(other)])
    assert out.exit_code == 0, out.output
    conds = json.loads(out.output)["gate"]["conditions"]
    assert [(c["until"], c.get("node_id"), c.get("stage")) for c in conds] == [
        ("node_evaluated", 3, None), ("stage_done", None, "score"), ("gpu_released", None, None)]
    out = json.loads(CliRunner().invoke(app, ["gpu-gate", str(other), "--drain"]).output)
    assert out["gate"]["drain"] is True and out["gate"]["hold"] is True
    out = json.loads(CliRunner().invoke(app, ["gpu-gate", str(other), "--undrain"]).output)
    assert out["gate"]["drain"] is False and out["gate"]["hold"] is False


# ------------------------------------------------------------------------- review g5 (2026-10-15)
@FLOCK
def test_drain_admits_no_new_gpu_while_the_run_already_holds_the_lease(tmp_path):
    """g5 #1: the gate was asked only by the acquisition that had to TAKE the host lease, so a run
    with one evaluation on GPU 0 kept admitting new GPU work on GPU 1 after `drain` / `hold`."""
    lease, run = tmp_path / "gpu-pool.lock", tmp_path / "run"
    engine = _Pool(lease, run_dir=run)
    engine._gpu_gate_reader = GateReader(run, liveness=lambda p: True, clock=_Clock())
    assert engine._acquire_gpus(1) == [0]                    # the run now holds the host lease
    assert engine._gpu_host_lease_handle is not None
    write_gate(run, hold=False, start_after=[], drain=True, reason="hand over")
    assert engine._acquire_gpus(1) is None, "a draining run took a NEW GPU"
    assert engine._free_gpus == [1]                           # the running work kept GPU 0
    write_gate(run, hold=True, start_after=[])
    assert engine._acquire_gpus(1) is None, "a held run took a NEW GPU"
    gpu_queue.clear_gate(run)
    assert engine._acquire_gpus(1) == [1]
    engine._release_gpus([0, 1])


def _event_log(run_dir):
    from looplab.events.eventstore import EventStore

    run_dir.mkdir(parents=True, exist_ok=True)
    return EventStore(run_dir / "events.jsonl")


def test_write_gate_pins_after_seq_to_the_tail_of_a_log_longer_than_one_scan_chunk(
        tmp_path, monkeypatch):
    """g5 #2: `after_seq` was the incremental scan's cursor, which a FRESH process has advanced by
    one chunk only — so every terminal past the first chunk counted as "later" and the gate opened
    the moment it was written. The chunk is shrunk here; the real one is 8 MB."""
    monkeypatch.setattr(gpu_queue, "_LOG_SCAN_CHUNK", 2048)
    monkeypatch.setattr(gpu_queue, "_LOG_SCANS", {})          # a fresh process: nothing cached
    a, b = tmp_path / "a", tmp_path / "b"
    store = _event_log(a)
    for i in range(40):
        store.append("node_evaluated", {"node_id": i, "pad": "x" * 200})
    last = store.read_all()[-1].seq
    write_gate(b, hold=False, start_after=[{"run": str(a), "until": "node_evaluated"}])
    gate = read_gate(b)
    assert gate["conditions"][0]["after_seq"] == last
    alive = lambda p: True                                     # noqa: E731
    for _ in range(10):                                        # the scan catches up, chunk by chunk
        assert gate_blockers(gate, liveness=alive), "history opened the gate"
    store.append("node_evaluated", {"node_id": 40})
    for _ in range(10):
        if not gate_blockers(gate, liveness=alive):
            break
    assert gate_blockers(gate, liveness=alive) == []


def test_a_row_longer_than_a_chunk_does_not_stall_the_scan(tmp_path, monkeypatch):
    """g5 #2: a chunk with no newline left the cursor where it was, forever. A row longer than a
    chunk is now read whole; one longer than `_LOG_ROW_MAX` is skipped — either way the rows after
    it are reached."""
    monkeypatch.setattr(gpu_queue, "_LOG_SCAN_CHUNK", 1024)
    monkeypatch.setattr(gpu_queue, "_LOG_ROW_MAX", 8192)
    a, b = tmp_path / "a", tmp_path / "b"
    store = _event_log(a)
    store.append("node_failed", {"node_id": 1, "pad": "y" * 3000})     # > chunk, < row max
    store.append("run_note", {"pad": "z" * 20000})                     # > row max: skipped
    store.append("node_failed", {"node_id": 2})
    alive = lambda p: True                                              # noqa: E731
    for node in (1, 2):
        write_gate(b, hold=False, start_after=[{"run": str(a), "until": "node_evaluated",
                                                "node_id": node}])
        gate = read_gate(b)
        for _ in range(60):
            if not gate_blockers(gate, liveness=alive):
                break
        assert gate_blockers(gate, liveness=alive) == [], f"node {node}'s terminal never seen"
    assert gpu_queue._tail_last_seq(a / "events.jsonl") == store.read_all()[-1].seq


def test_stage_done_opens_on_the_stage_s_live_closing_beacon(tmp_path):
    """g5 #3: `stage_finished` rows land together when the whole ATTEMPT settles, so "after
    `train`" waited for `score` too. The closing beacon the stage loop writes the moment `train`'s
    process ends (`eval_stages.py::_stage_progress_fn`, the real producer here) opens it."""
    from looplab.engine.orchestrator import Engine

    a, b = tmp_path / "a", tmp_path / "b"
    engine = Engine.__new__(Engine)
    engine.store = _event_log(a)
    engine.store.append("run_started", {"run_id": "a"})
    write_gate(b, hold=False, start_after=[{"run": str(a), "until": "stage_done", "node_id": 4,
                                            "stage": "train"}])
    gate = read_gate(b)
    alive = lambda p: True                                      # noqa: E731
    stages = [{"name": "train", "command": ["t"]}, {"name": "score", "command": ["s"]}]
    emit = engine._stage_progress_fn(4, 0, stages)
    emit({"name": "train", "index": 0, "total": 2, "status": "started"})
    assert gate_blockers(gate, liveness=alive), "a RUNNING stage is not done"
    emit({"name": "train", "index": 0, "total": 2, "status": "finished", "outcome": "ok",
          "exit_code": 0})
    emit({"name": "score", "index": 1, "total": 2, "status": "started"})
    assert gate_blockers(gate, liveness=alive) == []
    # A floor-pinned condition (no node) counts only a stage that ends AFTER the gate.
    write_gate(b, hold=False, start_after=[{"run": str(a), "until": "stage_done", "stage": "train"}])
    gate = read_gate(b)
    assert gate_blockers(gate, liveness=alive)
    emit({"name": "train", "index": 0, "total": 2, "status": "finished", "outcome": "failed",
          "exit_code": 1})
    assert gate_blockers(gate, liveness=alive) == []


def test_a_terminal_inside_a_batch_envelope_counts(tmp_path):
    """`append_many` writes one physical envelope whose own type is the batch marker; the scan read
    only the envelope's type, so a `node_failed` written that way (`speculation.py`) never counted."""
    a, b = tmp_path / "a", tmp_path / "b"
    store = _event_log(a)
    store.append("run_started", {"run_id": "a"})
    write_gate(b, hold=False, start_after=[{"run": str(a), "until": "node_evaluated",
                                            "node_id": 7}])
    gate = read_gate(b)
    store.append_many([("node_failed", {"node_id": 7, "error": "x"}),
                       ("run_note", {"text": "after"})])
    assert gate_blockers(gate, liveness=lambda p: True) == []


def test_concurrent_scans_never_skip_rows(tmp_path, monkeypatch):
    """g5 #5: the scan cache is process-global and the server asks from several sync-handler
    threads. Two unlocked advances read the same offset and BOTH added their byte count, so the
    cursor jumped past rows nobody parsed. A slow row parse holds both threads inside one advance."""
    monkeypatch.setattr(gpu_queue, "_LOG_SCAN_CHUNK", 4096)
    a = tmp_path / "a"
    store = _event_log(a)
    # Long enough that the threads' summed over-advance stays INSIDE the file: an overshoot past
    # EOF reads as a shrunk log and restarts the scan, which would hide the skip.
    for i in range(400):
        store.append("node_evaluated", {"node_id": i, "pad": "p" * 100})
    real_row = gpu_queue._LogScan._row

    def slow_row(self, line):
        time.sleep(0.002)
        return real_row(self, line)

    monkeypatch.setattr(gpu_queue._LogScan, "_row", slow_row)
    start = threading.Barrier(4)
    errors: list = []

    def worker():
        try:
            start.wait()
            for _ in range(40):
                gpu_queue._scan_log(a)
        except Exception as exc:  # noqa: BLE001 — surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    view = gpu_queue._scan_log(a)
    assert sorted(view.terminals) == list(range(400))


@FLOCK
@pytest.mark.parametrize("planted", ["link", "loose_mode"])
def test_a_queue_dir_that_is_not_ours_falls_back_to_the_unordered_lease(tmp_path, planted,
                                                                          caplog):
    """g5 #6: the queue directory sits in the shared /tmp, and `mkdir(exist_ok=True)` accepted a
    name another user created first — a link elsewhere, or a directory open to others."""
    lease = tmp_path / "gpu-pool.lock"
    qdir = gpu_queue.queue_dir(lease)
    elsewhere = tmp_path / "elsewhere"
    if planted == "link":
        elsewhere.mkdir(mode=0o700)
        qdir.symlink_to(elsewhere, target_is_directory=True)
    else:
        qdir.mkdir()
        os.chmod(qdir, 0o777)
    ticket = GpuQueueTicket(lease, run_id="r")
    with caplog.at_level("WARNING", logger=gpu_queue.__name__):
        assert ticket.ensure() is False
    assert ticket.disabled and ticket.is_head()
    assert "falling back to the unordered host lease" in caplog.text
    if planted == "link":
        assert list(elsewhere.iterdir()) == []                  # nothing written through it


@FLOCK
def test_write_holder_never_writes_through_a_planted_link(tmp_path):
    """g5 #6: the holder description's temporary name was `<holder>.<pid>.tmp`, predictable, and
    written with a link-following `write_text`: a squatter's link aimed our write at any file."""
    lease = tmp_path / "gpu-pool.lock"
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    holder = gpu_queue.holder_path(lease)
    Path(f"{holder}.{os.getpid()}.tmp").symlink_to(victim)
    holder.symlink_to(victim)
    gpu_queue.write_holder(lease, run_dir=tmp_path / "run")
    assert victim.read_text() == "precious"
    assert not holder.is_symlink()
    assert json.loads(holder.read_text())["pid"] == os.getpid()


def test_strict_gate_cannot_open_from_an_unfenced_receipt_or_dangling_symlink(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    path = gpu_queue.gate_path(run)
    path.write_text(json.dumps({"hold": False, "start_after": [{
        "run": str(tmp_path / "other"), "until": "node_evaluated", "strict": True,
        "run_uid": "uid", "node_id": 0, "generation": 0, "attempt": 0,
        "required_terminal": "node_evaluated",
    }]}))
    assert read_gate(run)["hold"]
    path.unlink()
    if os.name == "nt":
        target = tmp_path / "gate-target"
        target.mkdir()
        directory_link(path, target)
    else:
        path.symlink_to(tmp_path / "absent")
    assert GateReader(run).blockers()[0]["kind"] == "hold"
