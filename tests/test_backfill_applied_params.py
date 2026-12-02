"""THE RECORD SAYS 8192 AND THE RUN USED 512 — repairing that, without ever overwriting a fact.

WHY
---
`Idea.params` is a PROPOSAL. Under `params_style: "none"` the engine applies nothing — the Developer
realises the idea by EDITING THE REPO — so a deviation is legitimate and expected. What is not
legitimate is that the durable record keeps only the proposal while every reader downstream presents
it as the parameters that produced the metric.

Measured over every run on disk: **457 comparisons, 41 diverged (9.0%), 18 of them on nodes that
produced a metric.** `runs/e5small-dr-unified-v2` node 1 — the 0.793426 champion — is recorded as
batch 8192 / accum 2 / 15 epochs and RAN 512 / 32 / 3. That record is what put 8192 into the v3 task
goal, and v3 died with three nodes and no metric.

THE TWO PROPERTIES THAT MAKE A RECORD REPAIR SAFE
-------------------------------------------------
1. **A live record always wins.** A backfill is a RECONSTRUCTION — it re-reads a workdir long after
   the eval, on a tree the eval may have rewritten — and a reconstruction may never overwrite a
   measurement made while the run was happening. This is also what makes re-running it idempotent by
   CONSTRUCTION rather than by a check that could drift.
2. **Absence is recorded as absence.** "The workdir is gone, so what ran cannot be recovered" and
   "the proposal is what ran" are opposite statements, and the second is the one every reader
   currently makes by default. A row that cannot recover an answer must SAY so and must never fold
   into an empty record, which is a claim.

The fixtures are the runs on this box, folded through the real `fold`, because what is under test is
a join across `Idea.params`, `Node.files`, the workdir on disk and `bind_applied_params` — four
modules, none of them this one.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from _host_fixture import optional_host_call, optional_host_path_ready
from _windows_emulation import FakeMsvcrt
from looplab.events.eventstore import EventStore, interprocess_lock
from looplab.events.replay import fold
from looplab.events.types import EV_APPLIED_PARAMS_BACKFILLED, EV_NODE_EVALUATED
from looplab.maintenance import backfill_applied_params as bf

_RUNS = Path("/home/jovyan/data/looplab/runs")
_V2 = _RUNS / "e5small-dr-unified-v2"
_V8 = _RUNS / "rubertlite-dr-unified-v8"


def _state(run_dir: Path):
    return fold(_as_shipped(EventStore(str(run_dir / "events.jsonl")).read_all()))


# ---------------------------------------------------------------- the fold rule, driven directly
class _Ev:
    __slots__ = ("type", "data", "ts", "seq")

    def __init__(self, t, d):
        self.type, self.data, self.ts, self.seq = t, d, 0.0, 0


def _fold_with(base_rows, backfill_row):
    return fold(list(base_rows) + [_Ev(EV_APPLIED_PARAMS_BACKFILLED, backfill_row)])


def _as_shipped(rows):
    """The run's rows with every backfill event REMOVED — the record as the engine wrote it.

    THESE TESTS USED TO READ THE LIVE RUN DIRECTORY AND BROKE THE DAY IT WAS REPAIRED, which is
    exactly right of them and exactly wrong of me: `backfill-applied-params --apply` is a supported
    operation, and a suite that goes red because a record was legitimately repaired is measuring the
    directory rather than the code. Stripping the rows this module writes gives every test below a
    stable "before" no matter how many times the repair has run, and keeps the fixtures real — these
    are still v8's own bytes, not an invented shape.
    """
    return [e for e in rows if getattr(e, "type", None) != EV_APPLIED_PARAMS_BACKFILLED]


def _unbackfilled_copy(src: Path, dest: Path) -> Path:
    """A working COPY of a run with the backfill rows stripped, so a test may write to it."""
    dest.mkdir(parents=True, exist_ok=True)
    kept = [ln for ln in (src / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip() and json.loads(ln).get("type") != EV_APPLIED_PARAMS_BACKFILLED]
    (dest / "events.jsonl").write_text("\n".join(kept) + "\n", encoding="utf-8")
    nodes = src / "nodes"
    if nodes.is_dir():
        (dest / "nodes").symlink_to(nodes)     # read-only use; the backfill never writes a workdir
    return dest


@pytest.fixture(scope="module")
def v8_rows():
    if not optional_host_path_ready(_V8 / "events.jsonl"):
        pytest.skip("the v8 run is not on this machine or FUSE mount is unavailable")
    ok, rows = optional_host_call(lambda: _as_shipped(EventStore(str(_V8 / "events.jsonl")).read_all()))
    if not ok:
        pytest.skip("the v8 run FUSE read timed out")
    return rows


def test_a_backfill_lands_on_a_node_that_has_no_record(v8_rows):
    record = {"authority": "committed", "checked": 11, "declared": 15,
              "applied": {"train.training.batch_size": 4096.0}}
    st = _fold_with(v8_rows, {"node_id": 3, "applied_params": record, "read_at": 1.0,
                              "workdir_digest": "d"})
    got = st.nodes[3].metric_provenance["applied_params"]
    assert got["applied"] == {"train.training.batch_size": 4096.0}
    # …and it is FLAGGED. No surface may present a reconstruction as a measurement, and this is how
    # a surface tells them apart.
    assert got["backfilled"] is True and got["backfilled_at"] == 1.0


def _run_with_live_record(tmp_path, applied):
    """A run whose node_evaluated already carries an applied-params record — built from scratch
    rather than spliced onto a real log, because a synthetic terminal appended after a real one does
    not necessarily fold (generation fencing), and a test whose PREMISE silently fails to land is
    the vacuous green this repo has shipped nine times."""
    run = tmp_path / "r"
    (run / "nodes" / "node_0").mkdir(parents=True)
    (run / "nodes" / "node_0" / "cfg.yaml").write_text("train:\n  batch_size: 512\n",
                                                       encoding="utf-8")
    store = EventStore(str(run / "events.jsonl"))
    store.append("run_started", {"goal": "g"})
    store.append("node_created", {"node_id": 0, "operator": "improve", "code": "",
                                  "files": {"cfg.yaml": "train:\n  batch_size: 512\n"},
                                  "idea": {"operator": "improve",
                                           "params": {"train.batch_size": 8192.0},
                                           "rationale": "r"}})
    store.append(EV_NODE_EVALUATED, {"node_id": 0, "generation": 0, "metric": 0.5,
                                     "metric_provenance": {"applied_params": applied}})
    st = fold(EventStore(str(run / "events.jsonl")).read_all())
    assert st.nodes[0].metric_provenance["applied_params"] == applied   # the premise LANDED
    return run


def test_a_live_record_is_never_overwritten(tmp_path):
    """THE safety property. Also the whole of the idempotence: the second pass finds the record the
    first wrote and declines, with no dedup check anywhere."""
    live = {"authority": "resolved", "applied": {"train.batch_size": 8192.0}}
    run = _run_with_live_record(tmp_path, live)
    store = EventStore(str(run / "events.jsonl"))
    store.append(EV_APPLIED_PARAMS_BACKFILLED,
                 {"node_id": 0, "read_at": 2.0,
                  "applied_params": {"authority": "committed", "applied": {"train.batch_size": 1.0}}})
    st = fold(EventStore(str(run / "events.jsonl")).read_all())
    got = st.nodes[0].metric_provenance["applied_params"]
    assert got == live and "backfilled" not in got
    # …and the planner never even proposes a row for a node that already has one.
    assert bf.plan_run(run) == []


def test_the_same_backfill_applied_twice_is_the_same_state(v8_rows):
    """Idempotence stated over the FOLD, not over a counter the writer keeps."""
    row = {"node_id": 3, "read_at": 3.0,
           "applied_params": {"authority": "committed", "applied": {"a": 1.0}}}
    once = _fold_with(v8_rows, row)
    twice = fold(list(v8_rows) + [_Ev(EV_APPLIED_PARAMS_BACKFILLED, row)] * 2)
    assert (once.nodes[3].metric_provenance["applied_params"]
            == twice.nodes[3].metric_provenance["applied_params"])


def test_an_unrecoverable_row_folds_as_absence_and_not_as_an_empty_record(v8_rows):
    """An EMPTY record is a claim — "the configuration said nothing about anything you declared".
    This is the absence of an answer. A reader that could not tell them apart would fall back to the
    proposal and call it fact."""
    st = _fold_with(v8_rows, {"node_id": 3, "applied_params": None, "read_at": 4.0,
                              "unrecoverable": bf.NO_WORKDIR})
    got = st.nodes[3].metric_provenance["applied_params"]
    assert got["unrecoverable"] == bf.NO_WORKDIR and got["backfilled"] is True
    assert "applied" not in got and "checked" not in got


def test_a_row_with_neither_a_record_nor_a_reason_changes_nothing(v8_rows):
    """A malformed/hand-edited row must leave the node exactly as it was, not stamp it 'backfilled'
    with nothing in it — which would read as "we looked and there was nothing"."""
    before = _state(_V8).nodes[3].metric_provenance
    st = _fold_with(v8_rows, {"node_id": 3, "applied_params": None, "unrecoverable": ""})
    assert st.nodes[3].metric_provenance == before


def test_a_row_for_a_node_that_has_no_metric_provenance_is_ignored(v8_rows):
    """This event repairs what a metric SAYS about itself. A node with no metric has nothing to say,
    and inventing a provenance dict for it would create a record where the run made none."""
    missing = max(st_id for st_id in _state(_V8).nodes) + 50
    st = _fold_with(v8_rows, {"node_id": missing, "applied_params": {"authority": "committed"}})
    assert missing not in st.nodes


# ---------------------------------------------------------------- the reading, over the real runs
def test_the_champion_that_put_8192_into_a_task_goal_is_recovered_as_512(tmp_path):
    """The measurement that started all of this, re-derived from the workdir rather than asserted."""
    if not optional_host_path_ready(_V2 / "nodes" / "node_1", is_dir=True):
        pytest.skip("the v2 node-1 workdir is not on this machine")
    ok, rows_list = optional_host_call(lambda: bf.plan_run(_unbackfilled_copy(_V2, tmp_path / "v2")))
    if not ok:
        pytest.skip("the v2 FUSE read timed out")
    rows = {r["node_id"]: r for r in rows_list}
    rec = rows[1]["applied_params"]
    diverged = {d["param"]: (d["declared"], d["applied"]) for d in rec["diverged"]}
    assert diverged["train.training.batch_size"] == (8192.0, 512.0)
    assert diverged["train.training.gradient_accumulation_steps"] == (2.0, 32.0)
    assert diverged["train.training.n_epochs"] == (15.0, 3.0)


def test_two_carriers_that_disagree_are_recorded_as_a_conflict_not_resolved(tmp_path):
    """v8 node 3: the config document says 8192 while the training script assigns 4096, with the
    Developer's reasoning inline — R-Drop's second forward pass OOMs at 8192 even on a 140 GB H200,
    so it halves the batch and doubles accumulation and deliberately leaves the document alone to
    keep the completed `mine` stage reusable. Picking either number would be an invention; the
    record owes the reader BOTH, with file and line."""
    if not optional_host_path_ready(_V8 / "nodes" / "node_3", is_dir=True):
        pytest.skip("the v8 node-3 workdir is not on this machine")
    ok, rows_list = optional_host_call(lambda: bf.plan_run(_unbackfilled_copy(_V8, tmp_path / "v8")))
    if not ok:
        pytest.skip("the v8 FUSE read timed out")
    rows = {r["node_id"]: r for r in rows_list}
    conflicts = {c["param"]: c for c in rows[3]["applied_params"]["conflicts"]}
    readings = {(r["file"], r["line"]): r["applied"]
                for r in conflicts["train.training.batch_size"]["readings"]}
    assert readings[("vectorsearch/configs/config.yaml", 281)] == 8192.0
    assert readings[("vectorsearch/train.py", 31)] == 4096.0
    # …and it is NOT also reported as a settled divergence, which would state one of them as fact.
    assert "train.training.batch_size" not in {d["param"] for d in
                                               (rows[3]["applied_params"].get("diverged") or [])}


def test_a_node_whose_workdir_is_gone_is_reported_as_such(tmp_path):
    """The row that matters most and produces no numbers at all."""
    run = tmp_path / "r"
    (run / "nodes").mkdir(parents=True)
    store = EventStore(str(run / "events.jsonl"))
    store.append("run_started", {"goal": "g"})
    store.append("node_created", {"node_id": 0, "operator": "improve", "code": "",
                                  "files": {"cfg.yaml": "train:\n  batch_size: 1\n"},
                                  "idea": {"operator": "improve",
                                           "params": {"train.batch_size": 8.0},
                                           "rationale": "r"}})
    store.append(EV_NODE_EVALUATED, {"node_id": 0, "generation": 0, "metric": 0.5,
                                     "metric_provenance": {"subject_bound": False}})
    rows = bf.plan_run(run)
    assert [r["unrecoverable"] for r in rows] == [bf.NO_WORKDIR]
    assert rows[0]["applied_params"] is None
    # …and it folds into a record that says so rather than into silence.
    bf.apply_run(run, rows)
    st = fold(EventStore(str(run / "events.jsonl")).read_all())
    assert st.nodes[0].metric_provenance["applied_params"]["unrecoverable"] == bf.NO_WORKDIR


def test_applying_twice_writes_nothing_the_second_time(tmp_path):
    """Idempotence end to end: the second `plan_run` sees the record the first one folded and has
    nothing to propose."""
    run = tmp_path / "r"
    (run / "nodes" / "node_0").mkdir(parents=True)
    # A REAL carrier shape: `declared_numeric_params` requires at least two dotted parts ("a bare
    # `lr` is a word, not a path"), so a fixture keyed `batch` would exercise the rejection path and
    # look like a passing backfill test while backfilling nothing.
    (run / "nodes" / "node_0" / "cfg.yaml").write_text("train:\n  batch_size: 512\n",
                                                       encoding="utf-8")
    store = EventStore(str(run / "events.jsonl"))
    store.append("run_started", {"goal": "g"})
    store.append("node_created", {"node_id": 0, "operator": "improve", "code": "",
                                  "files": {"cfg.yaml": "train:\n  batch_size: 512\n"},
                                  "idea": {"operator": "improve",
                                           "params": {"train.batch_size": 8192.0},
                                           "rationale": "r"}})
    store.append(EV_NODE_EVALUATED, {"node_id": 0, "generation": 0, "metric": 0.5,
                                     "metric_provenance": {"subject_bound": False}})
    first = bf.plan_run(run)
    assert len(first) == 1 and first[0]["applied_params"]["diverged"]
    assert bf.apply_run(run, first) == 1
    assert bf.plan_run(run) == []
    lines = (run / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert sum(1 for ln in lines if json.loads(ln)["type"] == EV_APPLIED_PARAMS_BACKFILLED) == 1


# ---------------------------------------------------------------- the refusal
def test_a_run_a_live_engine_holds_is_refused(tmp_path):
    """A workdir being written to cannot be read as what ran. Asked by CONTENDING for the lock,
    because `engine.lock` is an EMPTY file holding an flock — a first version parsed it for a pid,
    failed on every run, and (failing closed) reported all eight runs as live, including seven
    finished for days.

    The verdict is the ENGINE's own rule since review 2026-09-22 (EVT-14), not this module's copy,
    so the probe below is `engine_liveness` itself; both a dry run and `--apply` refuse. Held through
    `interprocess_lock`, the primitive that takes the same byte the engine takes on THIS platform
    (flock on POSIX, msvcrt on Windows) — a raw `fcntl.flock` holder made the test itself POSIX-only."""
    from looplab.engine.run_lifecycle import engine_liveness

    run = tmp_path / "r"
    run.mkdir()
    (run / "events.jsonl").write_text("", encoding="utf-8")
    lock = run / "engine.lock"
    lock.touch()
    assert engine_liveness(run) is False            # exists, unheld
    with interprocess_lock(lock, required=True):
        assert engine_liveness(run) is True
        for dry_run in (True, False):
            out = bf.backfill(tmp_path, dry_run=dry_run)
            assert "SKIPPED" in out and "live engine" in out
    assert engine_liveness(run) is False            # released again


def _backfillable_run(root: Path) -> Path:
    """One evaluated node whose carrier says 512 where the proposal said 8192 — one row to write."""
    run = root / "r"
    (run / "nodes" / "node_0").mkdir(parents=True)
    (run / "nodes" / "node_0" / "cfg.yaml").write_text("train:\n  batch_size: 512\n",
                                                       encoding="utf-8")
    store = EventStore(str(run / "events.jsonl"))
    store.append("run_started", {"goal": "g"})
    store.append("node_created", {"node_id": 0, "operator": "improve", "code": "",
                                  "files": {"cfg.yaml": "train:\n  batch_size: 512\n"},
                                  "idea": {"operator": "improve",
                                           "params": {"train.batch_size": 8192.0},
                                           "rationale": "r"}})
    store.append(EV_NODE_EVALUATED, {"node_id": 0, "generation": 0, "metric": 0.5,
                                     "metric_provenance": {"subject_bound": False}})
    return run


def _an_engine_tries_to_start(seen: list):
    """Wrap a pass step so that, while it runs, an engine contends for `engine.lock` — exactly the
    non-blocking take `cli/__init__.py::_engine_singleton` makes before an engine appends anything.
    Records whether that engine would have got the run."""
    from looplab.events.eventstore import InterprocessLockContended, interprocess_lock

    def wrap(step):
        def during(run_dir, *args):
            try:
                with interprocess_lock(run_dir / "engine.lock", required=True, blocking=False):
                    seen.append(f"{step.__name__}: an engine STARTED")
            except InterprocessLockContended:
                seen.append(f"{step.__name__}: fenced")
            return step(run_dir, *args)
        return during
    return wrap


def test_no_engine_can_start_between_the_liveness_verdict_and_the_write(tmp_path, monkeypatch):
    """Review 2026-09-22, EVT-14. The pass asked "is an engine live?" ONCE, released its probe, and
    only then planned and appended — so an engine that started in the gap (a `resume`, the UI's
    auto-reopen of a finished run) became a second writer of FOLDED events into the log it owns
    (invariant #1). `engine.lock` is now held from the verdict through the last append, the way
    `repair-log` holds it for its rewrite."""
    _backfillable_run(tmp_path)
    seen: list = []
    wrap = _an_engine_tries_to_start(seen)
    monkeypatch.setattr(bf, "plan_run", wrap(bf.plan_run))
    monkeypatch.setattr(bf, "apply_run", wrap(bf.apply_run))
    out = bf.backfill(tmp_path, dry_run=False)
    assert seen == ["plan_run: fenced", "apply_run: fenced"], seen
    assert "WROTE 1 backfill event(s)." in out


def test_liveness_is_the_engines_own_rule_not_a_copy(tmp_path):
    """`_lock_is_live` re-derived `engine/run_lifecycle.py::engine_liveness` and drifted from it
    (EVT-14): `Path.exists` follows links, so a DANGLING `engine.lock` symlink read as "no engine"
    and the pass wrote. The shared rule treats any link/special inode as untrusted ownership
    evidence — inconclusive — and an append-only writer must refuse on inconclusive."""
    run = _backfillable_run(tmp_path)
    try:
        (run / "engine.lock").symlink_to(tmp_path / "elsewhere.lock")
    except (OSError, NotImplementedError):
        pytest.skip("this filesystem cannot hold a symlink")
    before = (run / "events.jsonl").read_bytes()
    out = bf.backfill(tmp_path, dry_run=False)
    assert "SKIPPED" in out, out
    assert (run / "events.jsonl").read_bytes() == before
    assert not (tmp_path / "elsewhere.lock").exists(), "nothing may be created through the link"


def test_the_liveness_probe_contends_the_way_the_engine_locks_on_windows(tmp_path, monkeypatch):
    """On Windows the engine takes `engine.lock` with `msvcrt.locking` and there is no `fcntl` at all.
    Driven on this box with exactly that platform — `fcntl` unimportable, a byte-lock `msvcrt`,
    `os.name == "nt"` for the probe's calls only: an unheld lock must read IDLE and a held one LIVE.
    The probe that asked `fcntl` alone answered "live" for both, i.e. every run was skipped
    (review 2026-09-22, WIN-BACKFILL; measured on the Windows CI leg as a ModuleNotFoundError).
    Since EVT-14 the backfill's verdict is the engine's own `engine_liveness`, asked through
    `offline_run`, so this holds THAT rule to the Windows primitive."""
    def skipped() -> bool:
        with bf.offline_run(run, hold=False) as refusal:
            return refusal is not None

    run = tmp_path / "r"
    run.mkdir()
    lock = run / "engine.lock"
    lock.touch()
    msvcrt = FakeMsvcrt()
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "fcntl", None)
        m.setitem(sys.modules, "msvcrt", msvcrt)
        m.setattr(os, "name", "nt")
        idle = skipped()
        with open(lock, "a+") as engine:             # the engine's own hold: byte 0, one byte
            engine.seek(0)
            msvcrt.locking(engine.fileno(), msvcrt.LK_NBLCK, 1)
            live = skipped()
            msvcrt.locking(engine.fileno(), msvcrt.LK_UNLCK, 1)
        released = skipped()
    assert (idle, live, released) == (False, True, False)
    assert msvcrt.held == {}, "the probe must release the byte it took"


def test_a_dry_run_writes_nothing(tmp_path):
    run = tmp_path / "r"
    (run / "nodes" / "node_0").mkdir(parents=True)
    # A REAL carrier shape: `declared_numeric_params` requires at least two dotted parts ("a bare
    # `lr` is a word, not a path"), so a fixture keyed `batch` would exercise the rejection path and
    # look like a passing backfill test while backfilling nothing.
    (run / "nodes" / "node_0" / "cfg.yaml").write_text("train:\n  batch_size: 512\n",
                                                       encoding="utf-8")
    store = EventStore(str(run / "events.jsonl"))
    store.append("run_started", {"goal": "g"})
    store.append("node_created", {"node_id": 0, "operator": "improve", "code": "",
                                  "files": {"cfg.yaml": "train:\n  batch_size: 512\n"},
                                  "idea": {"operator": "improve",
                                           "params": {"train.batch_size": 8192.0},
                                           "rationale": "r"}})
    store.append(EV_NODE_EVALUATED, {"node_id": 0, "generation": 0, "metric": 0.5,
                                     "metric_provenance": {"subject_bound": False}})
    before = (run / "events.jsonl").read_bytes()
    out = bf.backfill(tmp_path, dry_run=True)
    assert "DRY RUN — nothing was written." in out
    assert (run / "events.jsonl").read_bytes() == before
    # …and the dry run shows the REAL rows, not a summary of them.
    assert "DIVERGED train.batch_size: declared 8192.0, applied 512.0" in out
