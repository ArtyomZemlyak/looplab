"""Run-lifecycle commands: `run` / `resume` / `stop` / `finalize` / `approve` / `init`.

Split verbatim out of the flat `looplab/cli.py` (docs/15 §P5.2). The shared builders
(`_engine_singleton`, `_load_task`, `_print_result`, …) live in the package `__init__`; the two
names tests monkeypatch on `looplab.cli` are late-bound below so the patch seam survives the split.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import signal
import threading
import time
from typing import Optional

import anyio
import typer
from pydantic import ValidationError

from looplab.core.atomicio import atomic_write_text
from looplab.core.errors import EnvironmentRefusal
from looplab.core.latebind import late_bound
from looplab.events.eval_occupancy import withheld_lifecycles
from looplab.events.eventstore import EventStore, EventStoreConcurrencyError, retry_tail_cas
from looplab.events.types import (EV_APPROVAL_GRANTED, EV_INJECT_NODE, EV_PAUSE, EV_RESUME,
                                  EV_RESUME_SERVED, EV_RUN_ABORT, EV_RUN_FINISHED, EV_RUN_REOPENED,
                                  EV_SPEC_APPROVED, DIAGNOSTIC_EVENTS)
from looplab.engine.orchestrator import (
    Engine,
    SPECULATION_CALIBRATION_PROFILE_DIGEST,
    RunStartPinError,
)
# The prior-run ladder and the drain rules live in `engine/run_boundary.py` since doc 68 68.3b — the
# server's command worker asks the same drain question before it spawns `resume --drain-only`. Every
# name keeps its old spelling here (`_awaiting_rebuild`/`_requeued_by_epoch` included).
from looplab.engine.run_boundary import (  # noqa: F401 - re-exported under the CLI's spellings
    WRAP_UP_KINDS,
    awaiting_rebuild as _awaiting_rebuild,
    classify_prior_run,
    drain_only_refusal,
    drain_owed,
    is_wrap_up,
    requeued_by_epoch as _requeued_by_epoch,
    terminal_projection_incomplete,
)
from looplab.engine.finalize import finalize_run, incomplete_finalize_scope
from looplab.engine.seed_from_run import (check_seed_direction, check_seed_surface,
                                          frozen_seed_payload,
                                          recorded_seed_spec, resolve_seed, seed_ignored_note,
                                          seed_intent, seed_row_spec, seed_summary)
from looplab.events.replay import fold
from looplab.adapters.repo_task import eval_reader_path_errors, eval_workspace_conflicts
from looplab.adapters.tasks import kinds_for, submit_warnings, validate_task
from looplab.core.run_proposal import proposal_for_run_dir
from looplab.adapters.toytask import ToyTask
from looplab.search.speculation_calibration import canonical_speculation_toy_task
from looplab.core import appconfig
from looplab.core.models import RUN_STOP_ERROR, NodeStatus
from looplab.serve.run_files import run_config_write_lock
from looplab.cli import (_BACKENDS, _DEV_BACKENDS, _TASK_KINDS, CliRefusal, _choice,
                         _engine_singleton, task_refusal_text,
                         _apply_speculation_calibration_profile,
                         _assert_run_deletion_namespace_available,
                         _exit_nonzero_if_the_run_produced_nothing, _load_task, _print_result,
                         _require_healthy_log, _require_run_dir, app, load_run_settings,
                         offline_baseline_note)


# How long `resume` waits for a stopped run's previous owner to release engine.lock, and how often
# it says so while waiting. Generous: a legitimate finalization tail (report + cross-run lessons +
# cost roll-up) can take minutes. The point is that a WEDGED owner ends in an actionable message
# instead of a terminal that hangs with no output at all.
_HANDOFF_WAIT_S = 600.0
_HANDOFF_ECHO_EVERY_S = 15.0


# Late-bound through the package module: tests patch `looplab.cli._engine`
# (test_cli.py::_capture_backend) and `cli.make_llm_client` (×5, to stub the Genesis path offline),
# and the command bodies here must see those patches at call time. `looplab.core.latebind` explains
# the freeze-at-import hazard these shims exist to avoid.
_engine = late_bound("looplab.cli", "_engine")
make_llm_client = late_bound("looplab.cli", "make_llm_client")


def _refuse_wrap_up_engine_that_could_propose(eng) -> None:
    """A `wrap_up_only` engine must not drive a loop on a boundary that can start new work.

    The backstop for the whole refuse-vs-warn split, placed at the ONE point all three commands
    enter the loop. `wrap_up_only` is a promise made when the engine is built — "this entry point
    can only complete the terminal already on disk" — and it is what turns the endpoint/credential
    REFUSAL into a warning. Every command decides it from a folded log, and a fold is a snapshot: if
    anything lifts the run between that fold and this line, the engine the operator was told is only
    wrapping up starts proposing instead, against a model it has already been told is unavailable.
    That produced N identical `x=0,y=0` fallback nodes, a flat metric and exit 0 (`resume`, whose
    decision sat on the far side of the handoff wait — fixed at the source below, since a backstop
    that only catches the outcome would still have let a `finalize` become a search epoch).

    Costs one fold on every entry, and answers with the classifier the decision was made with, so
    the check and the promise cannot drift apart. Engines built outside `_engine` (test stubs) carry
    no promise and are not checked.
    """
    if not getattr(eng, "wrap_up_only", False):
        return
    events = eng.store.read_all()
    kind = classify_prior_run(fold(events), events)
    if is_wrap_up(kind):
        return
    from looplab.agents.preflight import wrap_up_lift_refusal
    raise wrap_up_lift_refusal(kind, getattr(eng, "wrap_up_degradation_warning", None))


def _budget_leaf(exc: BaseException, _depth: int = 0):
    """The `BudgetExceeded` inside `exc`, however deeply a task group wrapped it — or None.

    The definition moved to `core/errors.py::budget_stop_leaf` when the engine acquired a second
    caller for it (`Engine._drain_inflight_evaluation`, which has to recognise the SAME wrapped
    leaf one frame inside `Engine.run` in order to let a paid-for evaluation land its terminal).
    This name stays as the local spelling every call site here already uses.
    """
    from looplab.core.errors import budget_stop_leaf

    return budget_stop_leaf(exc, _depth)


def _run_engine_guarded(eng: Engine, *, mlflow_uri: str = ""):
    """Drive the engine loop to completion, funneling any fatal abort into a terminal event.

    `mlflow_uri` (`Settings.mlflow_tracking_uri`, "" = off and the shipped default) starts the
    MLflow MIRROR around the drive: a follower thread tails the run's event log and publishes each
    node as it lands, so a tracking server sees the run WHILE IT RUNS instead of only when a human
    remembers `looplab export-mlflow` (docs/BACKLOG.md §16). Here rather than inside the Engine
    because the mirror is a reader of the durable log and owes the loop nothing — the same reason it
    can fail without costing the run — and because this function already owns the run's drive for
    both `run` and `resume`.

    THIS FUNCTION OWNS THE RUN'S TRACE LIFETIME, because it owns the run's TERMINAL. Its outer
    handler writes `run_finished` and buys the finish report several frames above `Engine.run`'s own
    `finally`, so leaving the exporter to be retired there put the report span outside the tracer's
    life: measured on the campaign corpus, fifteen `report_generated` rows name a `span_id` that is
    in no artifact and in no loss receipt, and every one of them is a ceiling-terminated run
    (docs/53 §2c, `Engine.defer_trace_retirement`). The retirement is the same terminal barrier at
    the same lock scope -- only later than the frame that used to run it.

    Shared by `run` and `resume` (previously duplicated verbatim in both).
    """
    from looplab.events.mlflow_export import autolog

    _defer = getattr(eng, "defer_trace_retirement", None)
    if callable(_defer):
        _defer()
    try:
        with autolog(eng.run_dir, tracking_uri=mlflow_uri):
            return _drive_engine_to_terminal(eng)
    finally:
        # Unconditional: a refusal that never entered the loop must not leave a live exporter behind
        # the lifecycle lock either. `retire_tracer` is idempotent and a no-op on a stub engine.
        _retire = getattr(eng, "retire_tracer", None)
        if callable(_retire):
            _retire()


# The `pause` reason an operator's Ctrl-C records (`_record_interrupt_pause`). Free text, like
# `looplab stop`'s: `RunState.pause_reason` carries it and nothing decides on it.
INTERRUPT_PAUSE_REASON = "operator interrupt (Ctrl-C in `looplab run`/`looplab resume`)"


def _record_interrupt_pause(eng) -> bool:
    """Record an operator's Ctrl-C as the durable pause `looplab stop` writes. True when appended.

    WHY. A run whose engine died is resumed by `LOOPLAB_UI_AUTO_RESUME=1` on the next server start
    (`serve/engine_proc.py::_request_auto_resume`), and before this a Ctrl-C in `looplab run` /
    `looplab resume` left a log indistinguishable from a crash: the run the operator stopped was
    restarted — and spent — by the next server start. Auto-resume already leaves every HALTED run
    alone, so the interrupt now says what it was in the one vocabulary every reader shares: the same
    `pause` control intent `looplab stop` appends (invariant 1: the CLI appends control intents), with
    its own `reason`. `looplab resume` lifts it exactly as it lifts a stop.

    SIGINT ONLY, by construction: this runs on `KeyboardInterrupt`, and no LoopLab process installs a
    SIGTERM handler, so the SIGTERM a container restart (or the server's engine reaper) sends kills
    the process with no Python frame run — and that is the crash auto-resume exists for. Called AFTER
    `anyio.run` has returned, i.e. once the engine loop has stopped. BEST EFFORT: the CAS is on the
    rows the halted check read, so a run that is already paused, finished or finalizing gets nothing
    and two calls never write two rows; any failure answers False and the caller re-raises the
    interrupt unchanged — a run left unpaused is only the behaviour before this existed."""
    store = getattr(eng, "store", None)
    if store is None:
        return False
    # A build thread the cancelled loop abandoned may still be appending its own node's rows, and on
    # a loaded runner it won all four of the old fixed CAS attempts (master CI run 2213, `pytest
    # (4)`): the interrupt then left no pause at all, the crash-shaped log this exists to prevent. So
    # the append goes through the house CAS loop (`retry_tail_cas`, its 64 re-read-and-re-decide
    # attempts), and exhausting it answers False like every other failure here.
    folded = {"seq": None, "halted": False}
    again = threading.Event()

    def plan(events, tail):
        if again.is_set() or not events:
            return False
        # Re-fold only when a FOLDED row landed since the last decision: the abandoned thread's rows
        # are mostly diagnostic, and those cannot change `halted` (invariant 5: the fold skips them).
        if folded["seq"] is None or any(e.type not in DIAGNOSTIC_EVENTS
                                        for e in events if e.seq > folded["seq"]):
            folded["halted"] = fold(events).halted
        folded["seq"] = tail
        if folded["halted"]:
            return False
        store.append(EV_PAUSE, {"reason": INTERRUPT_PAUSE_REASON}, expected_last_seq=tail)
        return True

    # A SECOND Ctrl-C while the pause is being written is the operator saying "stop now". Raised as
    # a KeyboardInterrupt it would tear the write mid-append and print a traceback over the first
    # interrupt; ignored (SIG_IGN) it left 64 attempts — each re-reading, often re-folding, the log —
    # with no way out short of SIGKILL, the crash-shaped log this exists to prevent (code review of
    # 3fc05ba). So it is RECORDED: the loop stops at its next attempt boundary, between appends,
    # and answers False. Installing or restoring the handler can itself raise (only the main thread
    # may, and an embedding may refuse); both are contained, so the contract below holds.
    def _second_interrupt(_signum, _frame):
        again.set()

    previous, installed = None, False
    if threading.current_thread() is threading.main_thread():
        try:
            previous = signal.signal(signal.SIGINT, _second_interrupt)
            installed = True
        except Exception:  # noqa: BLE001 — no handler only means a second Ctrl-C raises as before
            pass
    try:
        paused = retry_tail_cas(store, plan, on_exhaust=lambda: False)
    except Exception:  # noqa: BLE001 — best effort: the Ctrl-C surfaces unchanged; unpaused is the pre-fix state
        paused = False
    finally:
        if installed:   # `None` (a handler not installed from Python) is not restorable: default it
            try:
                signal.signal(signal.SIGINT,
                              signal.default_int_handler if previous is None else previous)
            except Exception:  # noqa: BLE001 — a restore that fails must not replace the operator's interrupt
                pass
    if paused:
        typer.echo(f"interrupted: {getattr(eng, 'run_dir', 'the run')} is paused (not finalized) "
                   "— `looplab resume` to continue, `looplab finalize` to wrap it up", err=True)
    return paused


def _drive_engine_to_terminal(eng: Engine):
    """The guarded drive itself. Split out only so `_run_engine_guarded` can wrap it in the
    trace-lifetime `finally` above without re-indenting the terminal-recovery body."""
    _refuse_wrap_up_engine_that_could_propose(eng)
    started = time.time()
    try:
        return anyio.run(eng.run)
    except KeyboardInterrupt:
        # An operator's Ctrl-C is a STOP, not a crash: recorded as the durable pause so
        # `LOOPLAB_UI_AUTO_RESUME` does not restart it (`_record_interrupt_pause`). The engine loop
        # has stopped by now (`anyio.run` returned); the interrupt itself is re-raised untouched.
        _record_interrupt_pause(eng)
        raise
    except RunStartPinError:
        # A refused re-entry (stale speculation evidence, or a resume spelling a width other than the
        # one run_started pinned) deliberately leaves the untrusted/stale run prefix untouched.  The
        # generic fatal-error path below writes run_finished + finalization receipts, which would turn
        # a refused re-entry into a mutation by the very engine that refused to trust it.
        raise
    except Exception as e:  # noqa: BLE001 - any fatal abort (e.g. an unreachable LLM endpoint
        # during implement/repair, a missing dep) must surface as a TERMINAL event, not a silent
        # stalled run the UI shows "thinking" forever. Mark finished-with-error, then re-raise so
        # the failure still lands in engine.stderr.log — as a traceback for a genuine bug, and as
        # the one-line refusal for the `core/errors.py::OperatorRefusal` family, which the CLI
        # boundary (`cli/__init__.py::_RefusalBoundaryGroup`) renders as a message instead
        # (`LOOPLAB_TRACEBACK=1` puts the frames back). That boundary is where an operator now
        # reads WHY, and it matters here: `error_text` below is `str(e)` of whatever escaped
        # `anyio.run`, which for anything raised inside the eval task group is the group's own
        # "unhandled errors in a TaskGroup (1 sub-exception)" — the leaf message never reaches this
        # event. (A user Ctrl-C / cancel is BaseException, not Exception, so an intentional stop
        # stays resumable.)
        try:
            error_text = str(e)[:500]
        except BaseException:  # noqa: BLE001 — an adversarial __str__ must not replace the root exception
            error_text = type(e).__name__

        # REACHING THE CEILING IS THE DESIGNED END OF A BUDGETED RUN, NOT A CRASH.
        #
        # Measured on the 2026-08-24 campaign: ALL ELEVEN `run_finished` rows in `runs-B` carry
        # `reason: "error"`, and every one of them is the spend ceiling -- zero genuine failures.
        # A reader keying on the class cannot tell a healthy budgeted finish from a crash, and the
        # campaign driver had to learn the difference from an exit code instead. `stop_account.py`
        # already repairs this at READ time by printing the sentence; this repairs it at write time
        # so a programmatic reader does not have to grep prose.
        #
        # THE SEARCH IS RECURSIVE because of the very wrapping this function's docstring describes:
        # anything raised inside the eval task group escapes as the GROUP's "unhandled errors in a
        # TaskGroup (1 sub-exception)", and the leaf message never reaches this event. Walking the
        # group recovers both the class AND the sentence, so a ceiling hit inside a concurrent eval
        # is recorded the same way as one on the serial path -- previously it would not have been.
        budget = _budget_leaf(e)
        if budget is not None:
            try:
                error_text = str(budget)[:500]
            except BaseException:                       # noqa: BLE001 - keep the class at minimum
                error_text = type(budget).__name__
            error = {"reason": "budget_exhausted", "error": error_text}
        else:
            error = {"reason": RUN_STOP_ERROR, "error": error_text}
        try:
            events = eng.store.read_all()
            current = fold(events)
            # A fatal serial Developer/plugin exception may escape after card_added+node_building but
            # before node_created. Close those reservations (Card drop first, then node failure) BEFORE
            # run_finished clears the transient projection; otherwise reopening can resurrect a native
            # Card as selectable work with no authoritative owner.
            if getattr(current, "buildings", None):
                eng._recover_interrupted_builds(current)
                events = eng.store.read_all()
                current = fold(events)
            # A fatal policy/scorer exception can escape while Layer 5 owns a durable request head.
            # Finalization is not quiescent until every exact head has a done receipt; commits are
            # forbidden on this error path, so an already-created prefix is linked and every other
            # request is closed stale. Bounded by the durable queue length, with one spare CAS retry.
            head_request = getattr(eng, "_head_request", None)
            serve_card_builds = getattr(eng, "_serve_card_builds", None)
            if callable(head_request) and callable(serve_card_builds):
                pending = max(
                    0,
                    len(getattr(current, "card_build_requests", []) or [])
                    - int(getattr(current, "card_builds_done", 0) or 0),
                )
                for _request in range(pending + 1):
                    if head_request(current) is None:
                        break
                    if not serve_card_builds(allow_commit=False):
                        break
                    events = eng.store.read_all()
                    current = fold(events)
                queue_quiescent = head_request(current) is None
            else:
                queue_quiescent = True
            if not current.finished and queue_quiescent:
                after_seq = events[-1].seq if events else -1
                try:
                    eng._finish_with_report_if_quiescent(
                        current, error, after_seq=after_seq)
                except Exception:  # noqa: BLE001 - fall through to the minimal CAS finish
                    pass
                # Report generation itself may have appended before failing. Re-read and bind the
                # fallback finish to the new tail so it is still the ordinary replay-checked CAS.
                # A UI control can win one of these tail CAS attempts; bounded refold/retry prevents
                # that benign race from leaving a fatal engine as a permanent zombie.
                for _attempt in range(8):
                    events = eng.store.read_all()
                    current = fold(events)
                    if current.finished:
                        break
                    after_seq = events[-1].seq if events else -1
                    try:
                        eng.store.append(
                            EV_RUN_FINISHED,
                            {**error, "after_seq": after_seq, "finalization_required": True},
                            expected_last_seq=after_seq)
                    except EventStoreConcurrencyError:
                        continue
                    except Exception:  # noqa: BLE001 - preserve the original failure
                        break
                    break
            # `run_finished` and wrap-up are distinct durable boundaries. Even when the exception
            # happened after the terminal append (or in an optional side effect), repair the exact
            # pending finish before re-raising the ORIGINAL exception.
            if queue_quiescent:
                finalize_run(eng, entry_finished=current.finished, start_time=started)
        except Exception:  # noqa: BLE001 - terminal recovery must never replace the root traceback
            pass
        raise


def _preflight_speculation_authority(eng: Engine, events=None) -> None:
    """Authorize an existing durable prefix before the CLI performs lifecycle/snapshot writes.

    ``Engine.run`` repeats this check at every semantic decision boundary.  CLI ``run``/``resume``
    also own writes before that coroutine starts, so they need the same read-only boundary first.
    The callable guard keeps lightweight compatibility stubs used by command-level tests working.
    """
    guard = getattr(eng, "_require_pinned_speculation_receipt", None)
    if not callable(guard):
        return
    source = eng.store.read_all() if events is None else events
    guard(fold(source))


def _preflight_settled_widths(eng: Engine, events=None, *, surface: str) -> None:
    """Adopt or refuse this run's pinned concurrency widths BEFORE the CLI writes anything.

    The exact twin of `_preflight_speculation_authority`, and it exists for the exact same reason.
    `SettledWidthPinError` was given `RunStartPinError` as its base so that a refused re-entry gets
    the receipt's "do not mutate the log you refused to trust" handling — but the receipt has this
    command-level boundary and the width check had only the one inside `Engine.run`, which the CLI
    reaches AFTER it has already written. Both entry points therefore mutated the run they went on to
    refuse, measured on a real run dir:

    * `looplab run <existing dir>` with a disagreeing width overwrote `config.snapshot.json` (2 -> 3)
      and appended `run_reopened` (38 -> 39 events), THEN raised. The refusal's own remedy pointed at
      the snapshot it had just clobbered — and at a file `run` never reads back;
    * `looplab resume <finished|paused run>` appended `resume` first (38 -> 39). The byte-unchanged
      property held only on the SECOND identical attempt, i.e. once the run was no longer in a state
      worth lifting — not in the case an operator actually hits.

    `_repin_settled_widths` is left as the sole owner of the adopt/refuse rule; this only moves WHERE
    it is first asked. It is idempotent, so `Engine.run`'s own call still runs and still guards a
    concurrent tail edit: on the adopt path it has already set the width and re-reads its own value.
    ``surface`` tells the refusal which knob this command actually reads (`engine/widths.py`).
    The callable guard keeps lightweight compatibility stubs used by command-level tests working.

    DELIBERATELY NOT WIRED INTO the two WRAP-UP boundaries — `finalize`, and `run`'s
    `finalization_pending` branch — unlike the receipt preflight. The width pin protects an execution
    TREATMENT, and both of those are `wrap_up_only`: they can only complete the terminal already on
    disk, at no width. Neither publishes a snapshot or appends a lifecycle event, so there is nothing
    for an early refusal to protect; both also take their settings from the run's OWN snapshot rather
    than the launch flags, so `surface="run"` would name the wrong knob. Refusing there would buy
    nothing and could strand a run that can no longer be wrapped up — the same reason `finalize`
    warns about a dead endpoint instead of refusing. (`Engine.run` still refuses if a wrap-up ends up
    driving the loop; that is its backstop's business, not a boundary to move earlier.)
    """
    guard = getattr(eng, "_repin_settled_widths", None)
    if not callable(guard):
        return
    source = eng.store.read_all() if events is None else events
    guard(fold(source), source=surface)


# The two notices that were byte-identical in `run` and `resume`. Both mean the same thing — respect
# the wrap-up already on disk, do NOT lift the run — so the mapping is owned here.
WRAP_UP_NOTICE = {
    "finalization_pending":
        "run has an incomplete terminal projection — completing its existing wrap-up",
    "pending_finalize":
        "run has a pending finalize — wrapping it up (report / cross-run lessons / cost)",
}
# One notice per wrap-up kind, and no other: the kinds are the engine's (`is_wrap_up` reads them).
assert set(WRAP_UP_NOTICE) == WRAP_UP_KINDS, "a wrap-up kind with no notice, or a notice for none"


def announce_wrap_up(kind: str) -> bool:
    """Echo the shared notice for a wrap-up state. True means "the caller must not lift this run"."""
    if not is_wrap_up(kind):
        return False
    typer.echo(WRAP_UP_NOTICE[kind])
    return True


def _eval_activity_needs_owner_boundary(state) -> bool:
    """Whether a pending node still carries the previous process's live-admission receipt."""

    return any(
        getattr(node.status, "value", node.status) == "pending"
        and getattr(node, "eval_activity_started", False) is True
        for node in state.nodes.values()
    )


def _is_same_file(a: Path, b: Path) -> bool:
    """`a` and `b` name one existing file (a link or another spelling of the path included)."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _record_engine_owner_boundary(eng) -> bool:
    """Acknowledge resume intent and retire stale live-eval ownership in one exact lock owner."""

    current = fold(eng.store.read_all())
    resume_pending = current.resume_pending()
    activity_recovery = _eval_activity_needs_owner_boundary(current)
    if not (resume_pending or activity_recovery):
        return False
    eng.store.append(EV_RESUME_SERVED, {
        "engine_owner_boundary": True,
        **({"activity_recovery": True} if activity_recovery and not resume_pending else {}),
    })
    return True


def wrap_up_degradation_note(eng) -> str | None:
    """The closing half of a wrap-up that ran without a model, or None when it had one.

    `_engine` runs both LLM gates on a wrap-up entry — is the credential usable, is the endpoint
    there — and warns instead of refusing; the artifacts it then produces are real but partly
    model-free. A bare "finalized <dir>" after that would be the silent half of the degradation —
    the operator would have to scroll back past a whole wrap-up to learn that the report is a
    placeholder and that no lessons were distilled.
    """
    if not getattr(eng, "wrap_up_degradation_warning", None):
        return None
    return ("wrapped up WITHOUT the model: the end-of-run report is the \"(report unavailable)\" "
            "placeholder and nothing model-authored reached cross-run memory. Those steps are "
            "marked complete and will not be retried on a later finalize.")


def _pending_finalize(state) -> bool:
    """A stop/finalize request is newer than the terminal finish that last served one."""
    last_stop = state.last_stop_request_seq
    if last_stop >= 0:
        return last_stop > state.last_finish_seq
    # Compatibility while folding logs written before the sequence field existed.
    return bool(state.stop_requested and not state.finished)


def _pending_finalization_inputs(run_dir: Path, task_id: str | None):
    """Load the immutable inputs of an already-terminal run before repairing its wrap-up.

    A new ``looplab run`` invocation may carry different flags even when its task id is unchanged.
    Those inputs belong to a possible next search epoch, not to the exact terminal boundary already
    on disk. Recovery therefore uses the snapshots that produced that boundary and never replaces a
    missing or corrupt snapshot with the new invocation's values.
    """
    task_snap = run_dir / "task.snapshot.json"
    config_snap = run_dir / "config.snapshot.json"
    missing = [path.name for path in (task_snap, config_snap) if not path.exists()]
    if missing:
        raise CliRefusal(
            "cannot complete pending finalization without the original run snapshot(s): "
            + ", ".join(missing))

    recovery_task = _load_task(task_snap, existing_run=True)
    if task_id and recovery_task.id != task_id:
        raise CliRefusal(
            f"task.snapshot.json belongs to task {recovery_task.id!r}, but the event log belongs "
            f"to {task_id!r}; refusing to finalize with mismatched inputs")
    return recovery_task, load_run_settings(run_dir, strict=True)


def _pin_offline_speculation_profile(settings, *, calibration: bool, genesis: bool, goal,
                                     task_kind) -> None:
    """Force the immutable offline speculation profile when this run is a calibration/receipt run.

    Runs BEFORE Genesis client construction or any role wiring — the bootstrap must be provably
    offline, and merely resolving to a ToyTask AFTER a model-authored Genesis call is insufficient.
    Lifted out of `run` (doc 25 CT-02): it is a maintainer-only lane that most readers of `run`
    never need, and it was ~20 of the lines between "merge settings" and "author the task".

    `task_kind` is the pre-Genesis `task_dict["kind"]`, and the RECEIPT branch is narrowed on it.
    That branch used to apply the profile for ANY task: 63 of 193 Settings fields were overwritten
    on a real Dataset/Repo/Command workload — `backend` llm->toy, so `agents/factory.py` returned
    the adapter's offline baseline and the model was never called; `trust_mode` untrusted->
    trusted_local, so a deliberate `--network none` Docker sandbox silently became a host
    subprocess. The run then evaluated, produced metrics and reported success. Durable, not
    per-invocation: `_publish_run_snapshots` writes the rewritten profile into
    `config.snapshot.json`, and by engine invariant #6 every later `resume` adopts it. Reachable
    with no `--set` and no banner via `LOOPLAB_SPECULATION_GATE_RECEIPT`, and receipt VALIDITY was
    irrelevant — the profile landed before anything read the file, and `Engine` then declined the
    invalid receipt into the product lane, so nothing refused the run.

    `cli/__init__.py::_engine` was narrowed for exactly this in 15b7822f (`type(task) is ToyTask`)
    and this half was missed, which is why it still has to happen HERE and not only there: the
    rewrite lands ~60 lines before `validate_task`, and `_engine` sees the already-mutated object.
    Leaving a non-toy run's settings alone loses nothing — for a genuine ToyTask `_engine` applies
    the same profile itself.
    """
    if calibration:
        if genesis:
            raise typer.BadParameter(
                "--speculation-gate-calibration requires --no-genesis")
        if settings.speculation_gate_receipt is not None:
            raise typer.BadParameter(
                "--speculation-gate-calibration is restricted: "
                "speculation_gate_receipt must be unset")
        _apply_speculation_calibration_profile(settings)
        typer.echo(
            "Speculation calibration profile "
            f"{SPECULATION_CALIBRATION_PROFILE_DIGEST} (offline toy/greedy/GPU)"
        )
    elif settings.speculation_gate_receipt is not None:
        # A receipt is not a general product rollout. Force the exact offline profile before Genesis
        # or any role/client construction, preserving only max_nodes/depth/receipt. An explicit
        # model-authored task would cross that boundary before Engine admission, so reject it here.
        if genesis and goal is not None:
            raise typer.BadParameter(
                "receipt-backed Card speculation requires --no-genesis")
        # ...and ONLY for the offline toy benchmark the calibrated lane is measured on. Every other
        # kind keeps the operator's settings verbatim (see the docstring). The refusal above is what
        # makes the kind string trustworthy this early: with `--goal` + Genesis refused, nothing can
        # author a task after this point, so `task_kind` is what the operator actually wrote.
        if task_kind in kinds_for(ToyTask):
            _apply_speculation_calibration_profile(settings)


def _calibration_envelope_task_dict(task, settings) -> dict:
    """Prove the calibration envelope, then return the canonical task dict its evidence needs.

    A receipt cannot bootstrap itself after an implementation digest changes.  Keep the only
    no-receipt path narrow and non-production: an explicit CLI-only flag, a deterministic toy
    adapter/backend, a real-GPU requirement, Card authority and a small budget. Both the serial
    depth=0 baseline and a positive-depth treatment use this same immutable envelope.
    It is deliberately absent from Settings/snapshots/env/UI and resume has no corresponding
    option, so it cannot silently authorize an application workload or survive re-entry.

    Every clause is collected before raising so an operator sees the whole envelope at once rather
    than fixing it one rejection per invocation.
    """
    from looplab.adapters.toytask import ToyTask
    calibration_errors: list[str] = []
    if type(task) is not ToyTask:
        calibration_errors.append("task must be the exact offline quadratic ToyTask")
    else:
        try:
            canonical_speculation_toy_task(task, require_seed_set=True)
        except ValueError as exc:
            calibration_errors.append(str(exc))
    if settings.backend != "toy":
        calibration_errors.append("backend must be toy")
    if settings.policy != "greedy" or settings.strategist_backend != "off":
        calibration_errors.append("policy must be greedy and strategist must be off")
    if settings.card_driven_selection is not True:
        calibration_errors.append("card_driven_selection must be true")
    if not 1 <= settings.max_nodes <= 64:
        calibration_errors.append("max_nodes must be in 1..64")
    if settings.speculation_gate_receipt is not None:
        calibration_errors.append("speculation_gate_receipt must be unset")
    try:
        from looplab.core.hardware import effective_gpu_inventory
        if not effective_gpu_inventory():
            calibration_errors.append("an effective visible GPU must be detected")
    except Exception:  # noqa: BLE001 — an undetectable inventory is a stated calibration error, not a crash
        calibration_errors.append("GPU inventory could not be detected")
    if calibration_errors:
        raise typer.BadParameter(
            "--speculation-gate-calibration is restricted: "
            + "; ".join(calibration_errors)
        )
    # Unlike an ordinary authoring snapshot, calibration evidence must contain every defaulted
    # task identity/provenance field (id/direction/noise/seed included), not just the flags the
    # command happened to spell.
    return task.model_dump(mode="json", exclude_none=False)


def _assert_calibration_dir_is_fresh(out: Path, prior_events) -> None:
    """Calibration evidence is only meaningful from a directory with exactly zero prior anything.

    Checked under the singleton lock, against the events this command actually read — a prior log,
    a non-empty events file, or any leftover material means the run dir already carries history the
    receipt would silently inherit.
    """
    stale_material = sorted(
        path.name for path in out.iterdir()
        if path.name not in {"engine.lock", "events.jsonl"}
    )
    events_path = out / "events.jsonl"
    if prior_events != [] or (events_path.exists() and events_path.stat().st_size) \
            or stale_material:
        detail = (f"; stale material: {', '.join(stale_material)}"
                  if stale_material else "")
        raise CliRefusal(
            "--speculation-gate-calibration requires a fresh empty run directory "
            "with exactly zero prior events" + detail
        )


def _log_has_events(run_dir: Path) -> bool:
    """Whether `run_dir` already holds a run: a non-empty `events.jsonl`. The cheap question asked
    before the singleton lock, for what a seed resolves; `_open_and_drive` asks the exact one under
    it, from the log it folds."""
    try:
        return (Path(run_dir) / "events.jsonl").stat().st_size > 0
    except OSError:
        return False


def _publish_run_snapshots(out: Path, task_dict: dict, settings) -> None:
    """Publish this epoch's input snapshots, both inside ONE reset-aware config transaction.

    Called only after the new Engine is viable, so a construction failure leaves the PRIOR run's
    provenance intact. Self-describing run: the RESOLVED task dict (after file + flags) goes to
    disk as canonical JSON so `resume` (CLI or UI) can re-enter without the original file. The task
    snapshot shares the config lock deliberately — a direct `looplab run` must not refresh either
    snapshot while Replay has archived generation A but not proven generation B.
    """
    config_snapshot = out / "config.snapshot.json"
    with run_config_write_lock(config_snapshot):
        atomic_write_text(
            config_snapshot, json.dumps(settings.masked_snapshot(), indent=2))
        try:
            atomic_write_text(out / "task.snapshot.json", json.dumps(task_dict, indent=2))
        except OSError:
            pass


def _missing_task_paths(task_dict: dict) -> list[tuple[str, str]]:
    """Return (field, expanded_path) for every input path the task names that does NOT exist on disk.
    CLI Genesis is a single LLM call (not an agent) — it can author a path the user mis-stated or that
    the model invented, and the run then dies deep inside the first eval with a cryptic
    'No such file or directory'. Surfacing it up front (a warning, since some paths are created by a
    repo's setup step) lets the user fix the path before spending a run. ~ and $VARS are expanded."""
    if not isinstance(task_dict, dict):
        return []
    candidates: list[tuple[str, object]] = []
    # `repo` is the composable alias of editable_path — the preflight runs on the RAW task dict
    # (normalize_task only renames it inside validate_task's copy), so a typo'd composable repo
    # path used to skip this warning entirely and die deep in workspace seeding instead.
    for key in ("data_path", "editable_path", "repo"):
        if task_dict.get(key):
            candidates.append((key, task_dict[key]))
    for ed in (task_dict.get("editables") or []):
        if isinstance(ed, dict) and ed.get("path"):
            candidates.append((f"editables[{ed.get('name', '?')}]", ed["path"]))
    # `data`/`dataset` values may be a bare path or a DataSpec {path, mount, …}; check the path either way.
    for dkey in ("data", "dataset"):
        dv = task_dict.get(dkey)
        if isinstance(dv, dict):
            for k, v in dv.items():
                p = v.get("path") if isinstance(v, dict) else v
                if p:
                    candidates.append((f"{dkey}.{k}", p))
        elif isinstance(dv, str) and dv:
            candidates.append((dkey, dv))
    for ref in (task_dict.get("references") or []):
        if isinstance(ref, dict) and ref.get("path"):
            candidates.append((f"references[{ref.get('name', '?')}]", ref["path"]))
    missing = []
    for field, raw in candidates:
        if not isinstance(raw, str):
            continue
        p = os.path.expandvars(os.path.expanduser(raw))
        if not Path(p).exists():
            missing.append((field, p))
    return missing



def _report_task_warnings(task, task_dict: dict) -> None:
    """Everything the operator should be told about the task at submit that must NOT stop the run.

    The counterpart of `_assert_run_startable` (the refusals) and its natural neighbour: both are
    "say it while the operator can still edit the spec", and both are one call in `run()` rather
    than a loop-per-diagnosis, which is what `test_cli_lifecycle_triage.py`'s length guard exists to
    push back on.

      * a task input path that isn't on disk (esp. Genesis-authored): a mistyped/invented data/repo
        path caught HERE, not as a cryptic mid-run 'No such file or directory'. A warning, not a
        stop, because a repo's setup step may create some paths and the user may know better. This
        one is the CLI's alone, and deliberately: the launch API FAILS CLOSED on a path it cannot
        stat, so the same condition is a refusal there, not a warning.
      * everything a validated task earns at submit, from the ONE rule the launch API prints on
        `LaunchPreflight.warnings` — `adapters/tasks.py::submit_warnings`. The CLI used to spell
        those two calls itself, copied by hand from the server's, which is how a third warning gets
        added on one surface only (doc 27, `three-new-run-planners-no-shared-schema`).
    """
    for field, p in _missing_task_paths(task_dict):
        typer.echo(f"⚠ task {field} does not exist on disk: {p}", err=True)
    for warning in submit_warnings(task):
        typer.echo(f"⚠ {warning}", err=True)


def _report_submit_notes(task, task_dict: dict, out: Path, settings, *, planned: bool) -> None:
    """Everything the operator is TOLD at submit, in one call: the plan, then the warnings.

    The plan half is new with doc 27's `three-new-run-planners-no-shared-schema` row (closed
    2026-09-08). `looplab run --goal` is a planner in the same sense the TUI's `/api/genesis` card
    and the Web Assistant's `propose_run` card are, so it now states what it is about to spend
    tokens on in the same words: `core/run_proposal.py::RunProposal.lines`, the exact renderer
    `serve/tui_format.py::spec_lines` draws the TUI's proposal panel with. `planned` is the Genesis
    path and nothing else — a complete task file is not a proposal, it is the operator's own
    document, and narrating it back at them would be noise. The rationale is deliberately NOT
    carried in: the `Genesis -> kind=…` line printed just above already says it, and `lines()` omits
    the `why` row when there is none. The run DIRECTORY is the run's name here, because the CLI
    resolves `--out` rather than a run id.

    Both halves are one call in `run()` rather than a line each, which is what
    `test_cli_lifecycle_triage.py`'s length guard exists to push back on — and they belong together:
    both are "say it while the operator can still edit the spec", and the plan reads first because a
    warning about a task is easier to act on after seeing the task.
    """
    if planned:
        for line in proposal_for_run_dir(out, task_dict, settings).lines():
            typer.echo(line)
    _report_task_warnings(task, task_dict)


def _assert_run_startable(task, out) -> None:
    """Every refusal that must happen once the run DIRECTORY is known and before any of it exists.

    The two are here together because they share that one window and nothing else: after this line
    `out.mkdir()` runs, and both refusals become things the operator can no longer act on cheaply.
    Keeping them as two calls at the call site was a line of `run()` spent on sequencing, which is
    what `test_cli_lifecycle_triage.py`'s length guard exists to push back on.
    """
    _assert_run_deletion_namespace_available(out)
    _refuse_held_out_labels_inside_the_workspace(task, out)


def _refuse_held_out_labels_inside_the_workspace(task, out) -> None:
    """The half of the reader check that needs a RUN DIRECTORY, asked at the first moment one is
    known and before any of it is created.

    `host_score` labels that resolve inside the workspace are readable — and, under the untrusted
    tier that bind-mounts the whole run root, writable — by the candidate, so held-out grading is not
    held out at all. At score time the reader now refuses the spec and the node scores nothing (it
    used to RAISE there and take the run down with no terminal event), which makes this the last
    place an operator can be told while they can still move the file.

    A REFUSAL, not a warning: unlike a missing input path, no later step can create a correctly
    placed answer key, and every node of the run would fail `no_metric`.
    """
    errors = eval_workspace_conflicts(task, out)
    if not errors:
        return
    for error in errors:
        typer.echo(f"refusing to start: {error}", err=True)
    raise typer.Exit(2)


def _frozen_seed() -> Optional[dict]:
    """The seed row a Replay froze for this child (`core/run_reset.py::RUN_RESET_SEED_ENV`), or None
    outside a Replay. Read only beside the Replay's own operation id, so a stray variable in an
    operator's shell cannot seed an ordinary `looplab run`.

    CONSUMED: the variable is removed from this process's environment as it is read (critic
    2026-09-26, driven). Every eval this engine launches inherits `os.environ`
    (`runtime/sandbox.py::run_argv`), and it carries the operation id too — which the reset fence
    reads for this child's whole life, so it stays — so a `looplab run` a candidate started from its
    eval was seeded with the Replay's row."""
    from looplab.core.errors import ConfigRefusal
    from looplab.core.run_reset import RUN_RESET_OPERATION_ENV, RUN_RESET_SEED_ENV
    path = os.environ.pop(RUN_RESET_SEED_ENV, None)
    if not path or not os.environ.get(RUN_RESET_OPERATION_ENV):
        return None
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ConfigRefusal(f"the Replay's frozen seed is unreadable: {exc}") from exc
    return frozen_seed_payload(raw)


def _prior_snapshot_cleared_seed(out: Path) -> bool:
    """Whether this run's `config.snapshot.json` holds a DELIBERATELY blank `seed_from_run` — a
    per-run config edit that cleared the seed so a Replay starts unseeded (critic 2026-09-26: the
    next `looplab run` of the directory wrote the born-with spec back over it)."""
    try:
        snapshot = json.loads((out / "config.snapshot.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(snapshot, dict) and "seed_from_run" in snapshot
            and not str(snapshot.get("seed_from_run") or "").strip())


def _open_and_drive(task, task_dict: dict, settings, out: Path, *, crash_after=None,
                    speculation_gate_calibration: bool = False, explicit_settings=(), seed=None,
                    frozen_seed: Optional[dict] = None):
    """THE RUN LIFECYCLE, from a resolved task + settings + run dir to a driven terminal: the startable
    checks, the healthy-log gate, the `engine.lock` singleton, the prior-run classification (refuse a
    different task, reopen a finished run, lift a stopped one), the engine build, the published
    `config.snapshot.json`/`task.snapshot.json` (the task in its adapter's canonical form), and the
    guarded drive that turns a fatal abort into a terminal event.

    Returns `(state, eng, prior_kind)`, or None when another engine already holds `out` (the notice
    is printed here). Everything that is `run`'s ALONE stays in `run`: resolving the task and the
    settings from a file and flags, Genesis, the submit notes, and what is printed or exited with
    after the drive.

    A FUNCTION because it has a second caller (review 2026-09-22, SCJ-05). `looplab/bench.py`
    called `_engine(...).run` directly, skipping all of the above: a bench task dir had no
    snapshots (so `resume` refused it), no lock, no terminal on a fatal abort, and nothing to stop
    two suites driving one log. Spelled once, `run` and the bench cannot drift apart again.
    """
    # the task adapters own comparison-contract validation and identity.  Persist their
    # canonical value (including contract_id), never the pre-validation authoring dict, so CLI and
    # Web/TUI/API launches produce the same scientific provenance in task.snapshot.json.
    comparison_contract = getattr(task, "comparison_contract", None)
    if comparison_contract is not None:
        task_dict["comparison_contract"] = comparison_contract.model_dump(
            mode="json", by_alias=True, exclude_none=True)
    else:
        task_dict.pop("comparison_contract", None)
    _assert_run_startable(task, out)
    created_here = not out.exists()
    out.mkdir(parents=True, exist_ok=True)
    try:
        return _open_and_drive_in(
            task, settings, out, task_dict=task_dict, crash_after=crash_after,
            speculation_gate_calibration=speculation_gate_calibration,
            explicit_settings=explicit_settings, seed=seed, frozen_seed=frozen_seed)
    except BaseException:
        # A run REFUSED before its first event (an unreachable model, a refused setting) left
        # `runs/<name>/engine.lock` behind, and the next `run` saw a used `--out` (doc 75 UX-33).
        # Removed only when THIS invocation created the directory and it still holds nothing but
        # the lock files — a log, a snapshot or anything else keeps it.
        if created_here:
            _remove_if_only_locks(out)
        raise


def _remove_if_only_locks(out: Path) -> None:
    """Remove a refused run's directory when it holds nothing but lock files.

    Only while NO other engine holds `engine.lock`: this runs after our own singleton was released,
    and a concurrent `run` on the same new `--out` may have taken it and still be in setup with no
    other file yet. Unlinking its lock then let a third process create a fresh one — two engines on
    one event log (code review of doc 75 UX-33). So the singleton is taken AGAIN, non-blocking; held
    elsewhere, nothing is touched. The other lock files go while we hold it, then the now-empty
    directory.

    `engine.lock` ITSELF IS UNLINKED WHILE HELD on POSIX (review 2026-10-15). Unlinking it after the
    release reopened the very race above: between our release and our unlink a concurrent `run`
    could take the lock on that inode, and our unlink then orphaned it — a third process creates a
    fresh `engine.lock` and two engines own one log. Held, no other process can hold it, and an
    unlinked flocked inode is legal. Windows cannot unlink an open file, so there it still goes
    after the release, with that window — the cost of leaving it instead is the used-`--out` defect
    UX-33 fixed."""
    try:
        with _engine_singleton(out) as ours:
            if not ours:
                return
            entries = list(out.iterdir())
            if not all(entry.is_file() and entry.name.endswith(".lock") for entry in entries):
                return
            for entry in entries:
                if entry.name != "engine.lock" or os.name != "nt":
                    entry.unlink()
        if os.name == "nt":
            (out / "engine.lock").unlink()
        out.rmdir()
    except (OSError, EnvironmentRefusal):
        pass   # a leftover lock file is the old, harmless outcome; never mask the refusal itself


def _open_and_drive_in(task, settings, out, *, task_dict, crash_after,
                       speculation_gate_calibration, explicit_settings, seed, frozen_seed):
    """`_open_and_drive`'s body from the existing run directory on (split for the cleanup above)."""
    store = EventStore(out / "events.jsonl")
    _require_healthy_log(store, out)   # fail closed on a mid-file corruption before appending (P0-4)
    with _engine_singleton(out) as ok:
        if not ok:
            typer.echo(f"engine already running on {out} — not starting a second loop")
            return None
        # Fold the EXISTING log FIRST (before writing any snapshot): a `run` on a dir that already
        # belongs to a DIFFERENT task must REFUSE rather than overwrite its task/config snapshot and
        # then reopen the old event log — that silently mixed two experiments (a reproduced
        # task.snapshot=poly_regression while run_started.task_id=toy_quadratic — arch-review §3 P0-5).
        # Continuing the SAME task is fine; an empty/fresh dir has no prior run_started.
        prior_events = store.read_all()
        prior = fold(prior_events)
        if speculation_gate_calibration:
            _assert_calibration_dir_is_fresh(out, prior_events)
        prior_kind = classify_prior_run(prior, prior_events)
        finalization_pending = prior_kind == "finalization_pending"
        if prior.run_id and prior.task_id and prior.task_id != task.id:
            typer.echo(
                f"run dir {out} already holds task {prior.task_id!r}, not {task.id!r} — refusing to "
                f"mix experiments in one event log. Use a new --out for a fresh run, or "
                f"`looplab resume {out}` to continue the existing one.", err=True)
            raise typer.Exit(2)
        # Write the run snapshots only AFTER winning the singleton lock AND passing the identity check —
        # a second `run` on a dir a live engine already owns must NOT clobber config.snapshot.json /
        # task.snapshot.json. A later `resume` reads them, so a stale overwrite would re-enter the run
        # with the wrong settings/task.
        # A finished run with no node left to mint or evaluate under THESE settings is not reopened:
        # reopening re-ran the whole finalization (paid on a model run) for no new experiment
        # (doc 75 UX-05). Nothing is written — not even the snapshots below.
        if prior_kind == "finished" and not speculation_gate_calibration:
            from looplab.engine.run_capacity import nothing_left_sentence
            sentence = nothing_left_sentence(prior, prior_events, settings.max_nodes,
                                             run_dir=out, verb="run")
            if sentence:
                typer.echo(sentence)
                return None
        if finalization_pending:
            # The exact/scoped terminal boundary belongs to the ORIGINAL task/settings. Loading the
            # old snapshots before Engine construction prevents same-id changed flags from altering a
            # paid report/cost wrap-up. Missing or corrupt snapshots fail closed without rewriting them.
            engine_task, engine_settings = _pending_finalization_inputs(out, prior.task_id)
            eng = _engine(out, engine_task, engine_settings, crash_after=None, wrap_up_only=True)
            # No WIDTH preflight on this wrap-up branch — see `_preflight_settled_widths`.
            _preflight_speculation_authority(eng, prior_events)
        else:
            # Construction initializes roles/clients and can fail. Preserve the prior run's provenance
            # until the new Engine is viable; only then publish the new epoch's input snapshots.
            eng = _engine(
                out,
                task,
                settings,
                crash_after,
                # A `run` on a dir whose log already carries a wrap-up (a pending finalize) only
                # completes that boundary — `announce_wrap_up` below refuses to lift it — so the
                # endpoint preflight warns there instead of refusing, exactly as on the branch above.
                wrap_up_only=is_wrap_up(prior_kind),
                **({"speculation_gate_calibration": True}
                   if speculation_gate_calibration else {}),
                # Only a FIRST start records these (`run_started` is written once); on a dir that
                # already has one, the log's own record stands (invariant #6). Never on the
                # calibration lane, whose receipt pins the `run_started` key set.
                **({"explicit_settings": tuple(explicit_settings)}
                   if explicit_settings and not speculation_gate_calibration else {}),
            )
            # This existing prefix is still the authority until the new snapshots are published:
            # refuse a stale receipt, or a width this log never pinned, BEFORE the publish below.
            _preflight_speculation_authority(eng, prior_events)
            _preflight_settled_widths(eng, prior_events, surface="run")
            if prior_events:
                # A SEED IS A FACT OF BIRTH (`engine/seed_from_run.py::recorded_seed_spec`): the
                # snapshot records what this log's first row was seeded from, never this
                # invocation's value — ignored for an existing run, it used to overwrite the record
                # (critic 2026-09-26: dropping the seed, or inventing one). A seed the operator
                # CLEARED in the snapshot stays cleared: that is how a Replay starts unseeded.
                settings.seed_from_run = ("" if _prior_snapshot_cleared_seed(out)
                                          else recorded_seed_spec(prior_events))
            elif frozen_seed is not None:
                settings.seed_from_run = seed_row_spec(frozen_seed)
            _publish_run_snapshots(out, task_dict, settings)
            # `Settings.seed_from_run` (doc 67 67.2): a FRESH run's first experiment is the prior
            # run's node, as an operator inject the engine serves before its first creation turn —
            # appended only now, after the snapshots that record the task it is judged against.
            if seed is not None:
                if prior_events:
                    typer.echo(seed_ignored_note(seed.canonical_spec), err=True)
                else:
                    payload, verdict, note = seed_intent(
                        seed, out, task_dict, direction=getattr(task, "direction", None),
                        eval_env=getattr(settings, "eval_env", None),
                        holdout_fraction=getattr(settings, "holdout_fraction", None))
                    # Spelled key by key so the payload-writer scan can read which keys this row
                    # carries (`tests/test_event_payload_contract.py`); an opaque dict is a row
                    # whose declared contract nothing checks.
                    eng.store.append(EV_INJECT_NODE, {
                        "idea": payload["idea"], "code": payload["code"],
                        "files": payload["files"], "deleted": payload["deleted"],
                        "origin": payload["origin"], "parent_id": payload["parent_id"]})
                    typer.echo(seed_summary(seed, verdict, note))
            elif frozen_seed is not None and not prior_events:
                # A Replay: the row this run was born with, verbatim — receipt and verdict included,
                # which are facts of that birth (`serve/reset_route.py::_freeze_birth_seed`).
                eng.store.append(EV_INJECT_NODE, {
                    "idea": frozen_seed["idea"], "code": frozen_seed["code"],
                    "files": frozen_seed["files"], "deleted": frozen_seed["deleted"],
                    "origin": frozen_seed["origin"], "parent_id": frozen_seed["parent_id"]})
                typer.echo(f"re-seeded (Replay) from the row this run was born with: "
                           f"{seed_row_spec(frozen_seed)}")
        # Continue a run dir that ALREADY FINISHED. Without this, re-entering the loop folds the log,
        # sees finished=True and breaks at once — printing the OLD best and doing no work. That silently
        # no-ops a re-run with a bigger --max-nodes, and (worse) makes a run that finished with
        # reason=error un-retryable: fixing the cause and re-running the same command does nothing.
        # Reopen it (the same event the Web UI/TUI append to continue a finished run) so the loop
        # processes the new budget / retries the failure, and SAY so — never silently no-op.
        # Both wrap-up states are RESPECTED, never lifted: let the loop finish the existing
        # boundary rather than reopening or resuming behind it.
        if announce_wrap_up(prior_kind):
            pass
        elif prior_kind == "finished":
            typer.echo(
                f"run dir {out} already finished"
                + (f" (reason={prior.stop_reason})" if prior.stop_reason else "")
                + " — reopening to continue with the current task/settings "
                  "(use a new --out for a fresh run).")
            eng.store.append(EV_RUN_REOPENED, {})
        elif prior_kind == "paused":
            # a STOPped (paused) run: the loop would fold paused=True and break at once, printing the
            # STALE best and doing no work — the exact silent no-op the finished branch guards against.
            # Lift the pause and continue, mirroring `resume` (whose paused branch appends EV_RESUME).
            typer.echo(f"run dir {out} is stopped — resuming to continue with the current task/settings.")
            eng.store.append(EV_RESUME, {})
        # ``run`` can recover an incomplete process with no resume intent; the helper still records
        # this exact lock-owner change when an old eval admission needs retiring.
        _record_engine_owner_boundary(eng)
        state = _run_engine_guarded(eng, mlflow_uri=settings.mlflow_tracking_uri)
    return state, eng, prior_kind


def _explicit_setting_names(typed: dict, sets: dict, launcher_names) -> tuple[str, ...]:
    """The setting NAMES this launch spelled explicitly: the typed flags, every `-s/--set` key, and
    the names a launcher (the Web/API start route) passes by `--explicit-setting` — the settings its
    operator set, whose values travel inside the materialized task file.

    `run_started` records them (names only), and an explicitly launched width axis becomes an operator
    pin the Strategist cannot override (`engine/widths.py::operator_width_axes`). A config file's
    `settings:` block (and a `-s key=null`) is deliberately NOT counted: the start route materializes
    EVERY resolved setting into that block, so on this side it cannot be told from a default —
    counting it would pin every width of every Web launch.
    """
    # A `-s key=null` is NOT a choice: null means "no explicit override" here exactly as it does in
    # the launch form (`serve/launch.py::_validate_settings_keys`) — and UI Replay spells every
    # nullable frozen setting that way (`serve/reset_route.py::_frozen_launch`), which would otherwise
    # pin every legacy-null width of every replayed run.
    names = set(typed) | {k for k, v in sets.items() if v is not None}
    for raw in launcher_names or ():
        name = str(raw).strip()
        try:
            appconfig.refuse_unknown_settings_keys({name: None}, layer="--explicit-setting")
        except ValueError as e:
            raise CliRefusal(str(e))
        from looplab.core.run_proposal import LAUNCH_SECRET_FIELDS
        if name in LAUNCH_SECRET_FIELDS:
            raise CliRefusal(f"{name} is runtime-only and cannot be a launch setting")
        names.add(name)
    return tuple(sorted(names))


@app.command()
def run(
    task_file: Optional[Path] = typer.Argument(
        None, help="Config file (task:/settings:/out:) or a bare task file, YAML or JSON."),
    goal: Optional[str] = typer.Option(None, help="Task goal in plain words.", rich_help_panel="Task"),
    kind: Optional[str] = typer.Option(None, help=f"Task kind: {', '.join(_TASK_KINDS)}.",
                                       rich_help_panel="Task"),
    direction: Optional[str] = typer.Option(None, help="Optimize: min | max.", rich_help_panel="Task"),
    data: Optional[str] = typer.Option(None, help="Path to your data or repo.", rich_help_panel="Task"),
    genesis: Optional[bool] = typer.Option(
        None, "--genesis/--no-genesis",
        help="Genesis: a model writes the task from your --goal. On with a model backend, off with "
             "--backend toy; --no-genesis builds it from the flags.",
        rich_help_panel="Genesis"),
    set_: list[str] = typer.Option(
        [], "--set", "-s", metavar="KEY=VALUE",
        help="Any engine setting, repeatable (-s max_nodes=20 -s policy=asha); not credentials.",
        rich_help_panel="Budget and output"),
    out: Optional[Path] = typer.Option(None, help="Run directory (default: the file's out: or runs/run_local).", rich_help_panel="Budget and output"),
    max_nodes: Optional[int] = typer.Option(None, help="Override node budget.", rich_help_panel="Budget and output"),
    backend: Optional[str] = typer.Option(None, help="Role backend: toy | llm.", rich_help_panel="Model"),
    developer_backend: Optional[str] = typer.Option(
        None, help="Developer: default | codex | claude | opencode | aider | goose | continue.", rich_help_panel="External coding agent"),
    agent_cmd: Optional[str] = typer.Option(
        None, help="Path/launcher override for the external coding agent.", rich_help_panel="External coding agent"),
    validate_agent: Optional[bool] = typer.Option(
        None, help="Validate external-agent output; retry, then use the task's original in-process "
                   "Developer fallback. Default on.", rich_help_panel="External coding agent", hidden=True),
    agent_patch_gate: Optional[bool] = typer.Option(
        None, help="Run the agent in a git worktree and surface-gate its diff. Default on.", rich_help_panel="External coding agent", hidden=True),
    agent_surface: Optional[str] = typer.Option(
        None, help="Comma-separated edit-surface globs for the agent (default '*.py').", rich_help_panel="External coding agent"),
    model: Optional[str] = typer.Option(None, help="LLM model id (when backend=llm).", rich_help_panel="Model"),
    knowledge_dir: Optional[str] = typer.Option(None, help="Notes dir for agentic retrieval.", rich_help_panel="Model"),
    memory_dir: Optional[str] = typer.Option(None, help="Cross-run case memory dir.", rich_help_panel="Model"),
    max_seconds: Optional[float] = typer.Option(None, help="Wall-clock budget; abort when exceeded.", rich_help_panel="Budget and output"),
    ablate_every: Optional[int] = typer.Option(None, help="Ablation refinement every N improves (0=off).", rich_help_panel="Confirmation"),
    require_approval: Optional[bool] = typer.Option(
        None, help="HITL: pause for `approve` before finishing.", rich_help_panel="Confirmation", hidden=True),
    confirm_top_k: Optional[int] = typer.Option(None, help="Confirm top-k under multiple seeds.", rich_help_panel="Confirmation"),
    confirm_seeds: Optional[int] = typer.Option(None, help="Seeds for the confirmation pass.", rich_help_panel="Confirmation"),
    crash_after: Optional[int] = typer.Option(None, hidden=True,
                                              help="Test hook: hard-exit after N evals."),
    speculation_gate_calibration: bool = typer.Option(
        False,
        "--speculation-gate-calibration",
        hidden=True,
        help="Maintainer hook: bootstrap bounded offline GPU speculation evidence."),
    explicit_setting: list[str] = typer.Option(
        [], "--explicit-setting", hidden=True, metavar="KEY",
        help="Launcher hook (the Web/API start route): a setting NAME the operator set explicitly "
             "in a launch whose values arrive through the task file. Repeatable; names only."),
):
    """Start a new run (or continue if the run dir already has events).

    Say what to solve with a config file (task + settings + out), a bare task file plus flags, or
    flags alone (--kind/--goal/--data). `looplab init` writes a documented config file.
    Offline demo, no model needed: `looplab run examples/demo.yaml`."""
    # Maintainer note: the typed `--flag` surface above is FROZEN. `-s/--set` already reaches every
    # non-credential `Settings` field, so a NEW ordinary engine knob needs only a `Settings` field — do
    # NOT add a new typer.Option here (each one also has to be threaded into the settings dict at the
    # `# 3. Merge engine settings` block below, doubling the edit and the drift risk). Credentials keep
    # their dedicated environment/UI boundary. The existing flags stay for back-compat and ergonomics.
    # (It lived in the docstring until doc 74 EB-09, where every `looplab run --help` printed it.)
    if backend is not None:
        _choice(backend, _BACKENDS, "--backend")
    if developer_backend is not None:
        _choice(developer_backend, _DEV_BACKENDS, "--developer-backend")
    # 1. Read the file (if any): a unified doc yields task + settings + out; a bare file is the task.
    file_task, file_settings, file_out = {}, {}, None
    if task_file is not None:
        try:
            file_task, file_settings, file_out = appconfig.load_document(task_file)
            # The file's relative paths are read against ITS directory (doc 75 UX-04).
            file_task = appconfig.resolve_task_paths(file_task, task_file.parent)
        except FileNotFoundError:
            raise CliRefusal(f"config file not found: {task_file}") from None
        except (OSError, ValueError) as e:
            raise CliRefusal(f"could not read {task_file}: {e}")
    # 2. Overlay the task-building flags onto the (possibly empty) file task.
    try:
        task_dict = appconfig.apply_task_flags(
            file_task, kind=kind, goal=goal, direction=direction, data=data)
    except ValueError as e:
        raise CliRefusal(str(e))
    # 3. Merge engine settings (file < typed flags < --set). Typed bool flags only override when set,
    # so a settings: file can still enable them.
    typed: dict = {}
    for name, value in (("max_nodes", max_nodes), ("backend", backend),
                        ("developer_backend", developer_backend), ("agent_cmd", agent_cmd),
                        ("validate_agent", validate_agent), ("agent_patch_gate", agent_patch_gate),
                        ("llm_model", model), ("knowledge_dir", knowledge_dir),
                        ("memory_dir", memory_dir), ("max_seconds", max_seconds),
                        ("ablate_every", ablate_every), ("confirm_top_k", confirm_top_k),
                        ("confirm_seeds", confirm_seeds),
                        # TRI-STATE here like every other typed bool on this command, and for the
                        # same reason: `Optional[bool]` defaulting to None makes
                        # `--no-require-approval` forward FALSE instead of being indistinguishable
                        # from "flag absent". Declared `bool` + a separate `if require_approval:`, it
                        # could only ever forward the TRUE case, so the documented "CLI over file
                        # over environment" precedence (docs/guide/cli-reference.md) held in ONE
                        # direction: a `require_approval: true` config plus `--no-require-approval`
                        # still paused for an `approve` the operator had explicitly opted out of, and
                        # the run ended finished=False, blocked forever.
                        ("require_approval", require_approval)):
        if value is not None:
            typed[name] = value
    if agent_surface is not None:
        typed["agent_surface"] = [g.strip() for g in agent_surface.split(",") if g.strip()]
    # A `-s KEY=VALUE` or a typed flag value is a CALLING mistake (doc 75 UX-01's table): the usage
    # block stays (`tests/test_cli_refusals.py::test_input_errors_click_already_owned_are_unchanged`).
    try:
        sets = appconfig.parse_sets(set_)
    except ValueError as e:
        raise typer.BadParameter(str(e))
    try:
        # A fresh external run takes `backend=toy` + `profile=agent-minimal` when its layers left them
        # unset (doc 82 П2); a run directory that already holds events is never re-filled.
        settings = appconfig.build_settings(
            file_settings, typed, sets, fresh_run=not _log_has_events(
                out or (Path(file_out) if file_out else Path("runs/run_local"))))
    except ValidationError as e:
        raise typer.BadParameter(f"invalid settings: {e}")
    explicit_settings = _explicit_setting_names(typed, sets, explicit_setting)
    # `parse_sets` returns a DICT, so intersect its keys — `set & dict` is a TypeError, and this line
    # runs on every `looplab run`, before any of the work the command exists to do.
    set_profile_replaced = bool({"llm_profile", "llm_profiles"} & sets.keys())
    effective_model_override = (sets["llm_model"] if "llm_model" in sets else
                                model if not set_profile_replaced else None)
    if effective_model_override is not None:
        # --set is the final precedence layer. An explicit profile replacement there wins over the
        # typed --model flag; otherwise make the highest-precedence model spelling effective inside
        # the active profile while retaining that profile's endpoint and credential binding.
        from looplab.core.llm import apply_llm_model_override
        apply_llm_model_override(settings, str(effective_model_override))
    # Genesis asks a MODEL to write the task, so with no explicit choice it follows the backend
    # (doc 75 UX-25): `--backend toy --goal …` meant "stay offline" and was refused for an
    # unreachable model instead. An explicit `--genesis` still asks for one.
    genesis_implied_off = genesis is None and settings.backend == "toy"
    genesis = (not genesis_implied_off) if genesis is None else genesis
    _pin_offline_speculation_profile(settings, calibration=speculation_gate_calibration,
                                     genesis=genesis, goal=goal, task_kind=task_dict.get("kind"))
    # 3b. CLI Genesis: the historical CLI task author, separate from Web New run's owner Assistant
    # and the TUI's /api/genesis planner — three AUTHORS, one plan SHAPE since doc 27's
    # `core/run_proposal.py::RunProposal`. An explicit --goal fires it; --kind pins the kind while
    # Genesis fills the rest. Opt out with --no-genesis, or use a complete file.
    backend_chosen = (backend is not None or "backend" in file_settings or "backend" in sets
                      or "LOOPLAB_BACKEND" in os.environ
                      # also covers a backend set via the .env file (env vars alone miss it), so
                      # Genesis doesn't clobber an explicit user choice.
                      or "backend" in getattr(settings, "model_fields_set", set()))
    # 3a. `Settings.seed_from_run` (doc 67 67.2), resolved BEFORE Genesis — a paid call — so a
    # mistyped seed costs nothing, and only for a run directory whose log is still empty: an existing
    # run is never seeded, so nothing is resolved for it (critic 2026-09-26, driven: re-running a
    # seeded run whose source had since been removed was refused instead of continued).
    run_out = out or (Path(file_out) if file_out else Path("runs/run_local"))
    from looplab.core.volatile_fs import volatile_warning
    warning = volatile_warning(Path(run_out).parent)   # doc 82 П6: a tmpfs run root, said out loud
    if warning:
        typer.echo(warning, err=True)
    seed = None
    frozen_seed = _frozen_seed()
    if frozen_seed is None and getattr(settings, "seed_from_run", ""):
        if _log_has_events(run_out):
            typer.echo(seed_ignored_note(settings.seed_from_run), err=True)
        else:
            # The champion pick is refused across the scale HERE when the direction is already
            # settled — an explicit `--direction`, or a task no Genesis will re-author — so that
            # refusal costs no paid call either (critic 2026-09-26); the check after Genesis stays.
            settled = direction if (genesis and goal is not None) else task_dict.get("direction")
            # Only a DIRECTION is settled: mlebench_real's `auto` is resolved by the adapter later
            # (critic 2026-09-26: `auto` was refused as "this run auto it").
            seed = resolve_seed(settings.seed_from_run, run_out,
                                direction=settled if settled in ("max", "min") else None)
    if genesis and goal is not None:
        from looplab.engine import genesis as _genesis
        # The SAME probe a run takes before its first proposal (doc 75 UX-01): an unreachable model
        # is refused here with the preflight's classified cause and its remedies (`--backend toy`,
        # `looplab smoke`), instead of Genesis's own usage-framed sentence whose `--no-genesis`
        # advice led straight into that preflight's refusal one command later.
        from looplab.agents.preflight import preflight_role_endpoints
        preflight_role_endpoints(settings, consumer_roles={"strategist"})
        try:
            from looplab.core.llm import make_llm_client_for
            client = make_llm_client_for(
                settings, role="strategist", factory=make_llm_client)
        except Exception as e:  # noqa: BLE001 - no endpoint configured/reachable
            raise CliRefusal(
                f"Genesis needs an LLM to author the task ({e}). Point LOOPLAB_LLM_BASE_URL/--model "
                "at a reachable model, or use --no-genesis to build the task from the explicit "
                "--kind/--goal/--direction/--data flags.") from None
        # Pass the file's task: block (if any) as a draft so --goal refines it instead of discarding it.
        # `evidence_envelope`: the scout's file reads and the cross-run rows arrive fenced when the
        # run's envelope is on (review 2026-09-22, TAT-02) — through the ONE Settings reader.
        from looplab.core.config import claim_decisions_enabled
        from looplab.core.evidence import envelope_enabled
        result = _genesis.author_task(goal, client=client, kinds=_TASK_KINDS, kind=kind, data=data,
                                      direction=direction, draft=(file_task or None),
                                      parser=settings.llm_parser,
                                      memory_dir=getattr(settings, "memory_dir", None),          # PART V §22
                                      cross_run_read_tools=getattr(settings, "cross_run_read_tools", False),
                                      evidence_envelope=envelope_enabled(settings),
                                      claim_decisions=claim_decisions_enabled(settings))
        if result.error:    # transport/endpoint failure -> NOT a vague goal; say so plainly
            raise CliRefusal(
                f"Genesis couldn't reach the model to author the task ({result.error}). Check "
                "LOOPLAB_LLM_BASE_URL/--model, or use --no-genesis to build it from the explicit "
                "--kind/--goal/--direction/--data flags.")
        if not result.kind:
            typer.echo("Genesis couldn't author a task from that goal. "
                       + (result.reply or "Add detail (e.g. where the data is), or pass --kind."))
            raise typer.Exit(2)
        task_dict = result.task
        # A generative kind (the agent writes/edits code) implies an LLM-driven run; default the
        # backend to llm when the user didn't pick one. Offline-optimizable kinds keep their default.
        # The kind→backend rule lives in `engine/genesis.py::default_backend` (shared with the web
        # UI's /api/start funnel, `serve/launch.py::_resolve_settings`, and the genesis card's
        # display-only `launch.py::_defaults_backend_llm`) — only the CLI-surface `backend_chosen`
        # detection above stays here.
        genesis_backend = _genesis.default_backend(result.kind, chosen=backend_chosen)
        if genesis_backend is not None:
            settings.backend = genesis_backend
        typer.echo(f"Genesis -> kind={result.kind}: {result.rationale or result.reply}".rstrip())
    # A goal described in words but no kind, with Genesis off: do NOT silently fall back to the
    # quadratic toy optimizer (validate_task's default) — that would run nonsense on a real goal and
    # drop --data. Make the user pin a kind or let Genesis infer it.
    if (goal is not None or data is not None) and not task_dict.get("kind"):
        raise typer.BadParameter(
            ("no task kind: pass --kind (with --backend toy there is no model for Genesis to infer "
             "it; one of: " + ", ".join(_TASK_KINDS) + ")") if genesis_implied_off else
            "no task kind: pass --kind, or drop --no-genesis to let Genesis infer it "
            "(a bare --data would otherwise run the quadratic toy and drop your data path).")
    # 4. Validate the resolved task, then resolve the run dir: explicit --out > file out: > default.
    if not task_dict:
        raise typer.BadParameter(
            "no task: pass a config/task file, or build one with --goal/--kind "
            "(scaffold one with `looplab init`).")
    # Every remaining relative path (a flag, a Genesis-authored task) is the current directory's, made
    # absolute HERE so `task.snapshot.json` records what was used and re-entry needs no cwd.
    task_dict = appconfig.resolve_task_paths(task_dict, None)
    try:
        task = validate_task(task_dict)
    except (ValueError, KeyError, TypeError) as e:
        raise CliRefusal(f"invalid task: {task_refusal_text(e)}") from None
    if speculation_gate_calibration:
        task_dict = _calibration_envelope_task_dict(task, settings)
    out = run_out
    if seed is not None:
        # The champion pick against the direction Genesis (or the file) settled, then the setting
        # recorded as what it resolved to — `config.snapshot.json` then names the exact node, which
        # is what an operator reads (and clears, to Replay the run unseeded). A Replay does not
        # resolve it again: it re-seeds from the log's own first row (`_frozen_seed`).
        check_seed_direction(seed, getattr(task, "direction", None))
        check_seed_surface(seed, task, external_harness=bool(settings.external_harness))
        settings.seed_from_run = seed.canonical_spec
    _report_submit_notes(task, task_dict, out, settings, planned=genesis and goal is not None)
    if settings.external_harness:
        # The run waits for candidates it does not write; without this line it printed nothing for
        # as long as nobody connected, and an operator could not tell waiting from hung (doc 75 UX-26).
        typer.echo(f"waiting for an external agent to submit candidates to {out}: start `looplab ui`, "
                   "then connect `looplab harness-mcp`; `looplab harness` describes the contract.")
    driven = _open_and_drive(task, task_dict, settings, out, crash_after=crash_after,
                             speculation_gate_calibration=speculation_gate_calibration,
                             explicit_settings=explicit_settings, seed=seed,
                             frozen_seed=frozen_seed)
    if driven is None:
        return
    state, eng, prior_kind = driven
    _print_result(state, run_dir=out)
    _offline = offline_baseline_note(state, settings.backend,
                                     external_harness=bool(settings.external_harness),
                                     events=eng.store.read_all(), run_dir=out)
    if _offline:
        typer.echo(_offline)
    _note = wrap_up_degradation_note(eng)
    if _note:
        typer.echo(_note, err=True)
    # WHERE TO LOOK NEXT (doc 75 UX-27): it was only in the demo file's YAML comment.
    if state.finished and state.best() is not None:
        typer.echo("next: looplab ui" + (f"   (or open {out / 'tree.html'})"
                                          if (out / "tree.html").is_file() else ""))
    _exit_nonzero_if_the_run_produced_nothing(state, out, wrap_up_only=is_wrap_up(prior_kind))


# THE FULL CONTRACT this command's `--help` printed until doc 75 UX-11, verbatim; the help
# now speaks to the user and the provenance lives here, beside the code it describes:
#
#   Resume a crashed/incomplete run by re-entering the loop (replay-based).
#
#   `--drain-only` (doc 68 68.3a) finishes the OWED evaluations (`engine/run_boundary.py::
#   drain_owed`) and pauses, so a `node_reset {from_stage: "score"}` can be rescored without resuming
#   the search — re-running its whole pipeline while stage reuse after a reset is off (doc 68
#   68.3e); a later plain `resume` continues it. `drain_only_refusal` decides, before anything
#   is appended, which runs it will not drive — and the server's command worker asks it too before
#   it spawns a drain for a `node_reset` command (doc 68 68.3b).
@app.command()
def resume(
    run_dir: Path = typer.Argument(..., help="Existing run directory to resume."),
    task_file: Optional[Path] = typer.Option(
        None, help="The task file used to start the run. Defaults to the run's task.snapshot.json."),
    max_nodes: Optional[int] = typer.Option(None),
    drain_only: bool = typer.Option(
        False, "--drain-only",
        help="Evaluate only what a reset or an interruption left owed — a reset node's rescore, an "
             "evaluation that never finished — then pause. Creates no node, dispatches no build the "
             "search made, serves no queued request, runs no cadence."),
):
    """Continue a stopped, crashed or finished run from its event log.

    `--drain-only` evaluates only what a reset or an interruption left owed, then pauses again — for
    example to rescore an experiment after `node_reset`; a later plain `resume` continues the search.
    A finished run with no node budget left is not reopened: raise it with --max-nodes."""
    # Called as a plain function too (see the `max_nodes` note below): an omitted option is Typer's
    # `OptionInfo` sentinel there, which must read as "off", never as a truthy object.
    drain_only = drain_only is True
    # …and an omitted `--task-file` is "use the snapshot", never a path-shaped sentinel object.
    if not isinstance(task_file, (str, os.PathLike)):
        task_file = None
    # `healthy=True` fails closed on a MID-FILE log corruption before re-entering the loop: iter_jsonl
    # stops at the first bad line, so a byte flipped mid-log (FUSE/NFS/S3 only) would replay just the
    # prefix, drop a valid tail, and — worse — resume would append MORE records behind the boundary (an
    # invisible tail). Refuse and direct to `repair-log` (P0-4); a torn TAIL (normal crash-mid-append)
    # is fine.
    entry_store = _require_run_dir(
        run_dir, healthy=True,
        hint="`resume` continues a run started by `looplab run`; use `run` to start one.")
    # Fall back to the verbatim task snapshot `run` wrote into the run dir, so a run can be resumed
    # from the dir alone (the UI relies on this to continue a finished run without ui_meta.json).
    snap = run_dir / "task.snapshot.json"
    if task_file is None:
        if not snap.exists():
            raise CliRefusal(
                "no --task-file given and no task.snapshot.json in the run dir")
        task_file = snap
    # `existing_run=True`: this run already has an event log, so a validation rule added since it
    # started must not be able to refuse it. The rules that CAN be waived this way report themselves
    # as warnings below instead — the diagnosis survives, only the refusal is dropped (invariant #6:
    # what the run recorded at `run_started` wins on resume).
    # An operator's OWN task file is read as `run` reads it — relative paths against the file's
    # directory — and the run's snapshot (which the server also passes as `--task-file`) as a
    # snapshot, never re-resolved (`adapters/tasks.py::load_task` says why).
    task = _load_task(task_file, existing_run=True,
                      user_file_for=None if _is_same_file(task_file, snap) else run_dir)
    for _warn in eval_reader_path_errors(task):
        typer.echo(f"warning: {_warn}", err=True)
    # Restore the ORIGINAL run's settings from the snapshot `run` wrote — a fresh Settings()
    # would silently drop run-only flags (require_approval, trust_mode, confirm_*, eval_trust_mode,
    # backend, …), e.g. finishing a paused not-yet-approved run without any approval.
    # `require_snapshot`: THIS caller is the one that continues the search, so it is the one whose
    # missing snapshot can silently bypass the approval gate. `finalize` and the finalization
    # recovery below deliberately do not ask — a run predating `config.snapshot.json` must stay
    # finishable, and they cannot reach the gate anyway.
    settings = load_run_settings(run_dir, strict=True, require_snapshot=True)
    # Settings.max_nodes carries ge=1, but assignment validation is disabled (flat-settings/snapshot
    # design), so a direct override would silently accept 0/negative and then append resume/reopen work
    # that can only finish immediately. Enforce the field's own floor here, before `_engine` and before
    # any lifecycle event (`run` validates the same 1<= bound on the fresh path).
    # `resume` is ALSO called directly as a plain function (tests/test_finalization_recovery.py,
    # tests/test_stop_finalize_resume.py), where an omitted `max_nodes` is Typer's `OptionInfo` sentinel
    # rather than None — so gate on "is a real int", not on "is not None". That keeps the sentinel from
    # being assigned as a bogus budget the way the previous `is not None` check did.
    if isinstance(max_nodes, int) and not isinstance(max_nodes, bool):
        if max_nodes < 1:
            raise typer.BadParameter("--max-nodes must be >= 1")
        settings.max_nodes = max_nodes
    # Continuing a STOPPED run: a `stop` (paused) or natural finish re-breaks on the first iteration
    # and does no work unless we LIFT it — so append the universal `resume` event (fold clears
    # paused + finished). BUT a pending FINALIZE (stop_requested set, not yet finished — e.g. the UI
    # appended run_abort then spawned us) must be RESPECTED: don't lift it, let the loop fold
    # stop_requested -> run_finished -> the wrap-up. This is why the UI's finalize path can spawn the
    # same `resume` command and still finalize.
    # A direct CLI can arrive while the old owner is in the post-run finalization tail: replay already
    # says finished/stopped, but engine.lock is still held. Returning there loses the user's continue
    # intent. Only that stopped-state handoff waits; a second CLI against an actively working run still
    # returns immediately. Re-fold between attempts so another owner that already lifted the gate wins.
    # Read through the store `_require_run_dir` already scanned for divergence (its consumed prefix is
    # cached); the engine does not exist yet, deliberately — see the block below.
    initial_events = entry_store.read_all()
    initial = fold(initial_events)
    wait_for_handoff = bool(
        initial.halted
        or incomplete_finalize_scope(initial_events) is not None
        or initial.finalization_pending())
    # The handoff wait is DIAGNOSABLE, not silent. The old owner can be wedged — crashed while
    # holding engine.lock on a filesystem that doesn't release it, or stuck in a hung finalization
    # tail — and this loop would then spin forever with no output at all, so `resume` just looks
    # hung. Echo periodically while waiting, and give up with an actionable message rather than
    # blocking the operator's terminal indefinitely.
    _handoff_deadline = time.time() + _HANDOFF_WAIT_S
    _handoff_next_echo = time.time() + _HANDOFF_ECHO_EVERY_S
    while True:
        with _engine_singleton(run_dir) as ok:
            if ok:
                # Lifecycle mutation belongs under singleton ownership. A losing CLI in an old
                # engine's post-finish lock tail must not reopen the run without an owner.
                prior_events = entry_store.read_all()
                prior = fold(prior_events)
                prior_kind = classify_prior_run(prior, prior_events)
                # Nothing to continue: no node left to mint or evaluate under the settings this
                # command carries (doc 75 UX-05) — said, and nothing appended, before any engine is
                # built. A raised `--max-nodes` or an Assistant `budget_extend` is capacity.
                if prior_kind == "finished" and not drain_only:
                    from looplab.engine.run_capacity import nothing_left_sentence
                    sentence = nothing_left_sentence(prior, prior_events, settings.max_nodes,
                                                     run_dir=run_dir, verb="resume")
                    if sentence:
                        typer.echo(sentence)
                        return
                if drain_only:
                    # Refused or a no-op BEFORE the engine is built, and before `resume` could lift
                    # anything (`drain_only_refusal`).
                    refusal = drain_only_refusal(prior, prior_kind, prior_events)
                    if refusal is not None:
                        code, message = refusal
                        typer.echo(message, err=code != 0)
                        if code:
                            raise typer.Exit(code=code)
                        return
                    owed_ids = sorted(node.id for node in prior.nodes.values()
                                      if drain_owed(prior, node))
                    rebuild_ids = sorted(node.id for node in prior.nodes.values()
                                         if _awaiting_rebuild(prior, node))
                    typer.echo(f"drain-only: {len(owed_ids)} evaluation(s) owed"
                               + (f" (node(s) {', '.join(map(str, owed_ids))})" if owed_ids else "")
                               + (f" and {len(rebuild_ids)} reset(s) to rebuild first (node(s) "
                                  f"{', '.join(map(str, rebuild_ids))})" if rebuild_ids else "")
                               + " — evaluating them, then pausing")
                # …and so does the REFUSE-VS-WARN decision that depends on it. `resume` is the one
                # entry point that is wrap-up-only SOMETIMES: it LIFTS a finished/paused run back
                # into the loop (new work — a dead endpoint must refuse), but on a wrap-up boundary
                # it may only complete the terminal already on disk (`announce_wrap_up` below
                # refuses to lift it). Both answers come from `prior_kind`, so they are read from
                # ONE fold, under the lock, and the engine is built here rather than before the
                # wait.
                #
                # Classifying earlier — before the singleton, before the handoff loop — is what the
                # split shipped with, and it was wrong in the one way that matters: the handoff wait
                # exists to let the PREVIOUS OWNER finish its wrap-up, which is precisely the
                # transition from a wrap-up boundary to a liftable one. Measured with two real
                # processes (a `finalize` holding the singleton, this command arriving ~1s later,
                # endpoint at a closed port): the entry fold said `pending_finalize`, so the probe
                # only WARNED; by the time the lock was free the run was plainly `finished`, so the
                # same command LIFTED it and ran the remaining budget as four identical `x=0,y=0`
                # fallback nodes with a flat metric and exit 0 — verbatim the fake success
                # `preflight_role_endpoints` exists to refuse. Nothing conflicting happened: the
                # previous owner simply did what this command waited for.
                #
                # Cost of building here: the endpoint probe (bounded by PREFLIGHT_TIMEOUT_S) now
                # runs while this process owns the singleton. That is the same window the run
                # itself owns it for, and a losing CLI already no-ops with a message.
                eng = _engine(run_dir, task, settings, crash_after=None,
                              wrap_up_only=is_wrap_up(prior_kind), drain_only=drain_only)
                # A control may have landed while this command waited for singleton ownership.
                # Re-authorize the exact prefix immediately before resume/resume_served can append.
                _preflight_speculation_authority(eng, prior_events)
                # …and settle the widths on the same terms, BEFORE the `resume` append below. A
                # refused width used to land that append first, so the "byte-unchanged" property held
                # only on a second, identical attempt — after the state worth lifting was gone.
                _preflight_settled_widths(eng, prior_events, surface="resume")
                # `resume` LIFTS both liftable states the same way; `run` reopens a finished dir
                # instead. That difference is real, so it stays here rather than in the classifier.
                if not announce_wrap_up(prior_kind) and prior_kind in ("finished", "paused"):
                    typer.echo(
                        f"run was {'finished' if prior_kind == 'finished' else 'stopped'} — "
                        + ("lifting it for the drain; it pauses again when the drain ends"
                           if drain_only else "resuming to continue with the current settings"))
                    eng.store.append(EV_RESUME, {})
                # P1-1: we hold the singleton lock and are about to drive the loop, so FULFILL any
                # outstanding durable resume intent. A direct CLI recovery has no such intent, but
                # if a pending node retains the former process's live eval receipt it needs the same
                # exact new-owner boundary. Seq-gated in the fold, so one serve satisfies all piled
                # requests and clears every stale live admission together.
                _record_engine_owner_boundary(eng)
                state = _run_engine_guarded(eng, mlflow_uri=settings.mlflow_tracking_uri)
                break
        if not wait_for_handoff:
            typer.echo(f"engine already running on {run_dir} — not resuming a second loop")
            return
        current = fold(entry_store.read_all())
        if not current.halted:
            typer.echo(f"run {run_dir} was already resumed by the active engine")
            return
        now = time.time()
        if now >= _handoff_deadline:
            typer.echo(
                f"gave up after {_HANDOFF_WAIT_S:g}s waiting for the engine lock on {run_dir}; the "
                "previous owner still holds it (a wedged finalization tail, or a stale lock left by "
                "a crash). Check for a live engine process, then retry `looplab resume`.")
            raise typer.Exit(code=1)
        if now >= _handoff_next_echo:
            _handoff_next_echo = now + _HANDOFF_ECHO_EVERY_S
            typer.echo(f"waiting for the engine lock on {run_dir} "
                       f"({_handoff_deadline - now:.0f}s left) — the previous owner is finishing up")
        time.sleep(0.05)
    # The base this command's engine ran with — `--max-nodes` included, which the snapshot the
    # stop line would otherwise read does not record (`cli/__init__.py::_engine_node_budget`).
    _print_result(state, run_dir=run_dir, max_nodes=settings.max_nodes)
    _offline = offline_baseline_note(state, settings.backend,
                                     external_harness=bool(settings.external_harness),
                                     events=eng.store.read_all(), run_dir=run_dir)
    if _offline:
        typer.echo(_offline)
    _note = wrap_up_degradation_note(eng)
    if _note:
        typer.echo(_note, err=True)
    _exit_nonzero_if_the_run_produced_nothing(state, run_dir, wrap_up_only=is_wrap_up(prior_kind))


# How often `stop --wait` looks at `engine.lock`, how often it says it is still waiting, and how
# many CONSECUTIVE unreadable probes it tolerates before calling the lock unobservable (one transient
# `None` — a probe racing the lock file's creation — must not abort an hours-long wait).
_STOP_WAIT_POLL_S = 0.5
_STOP_WAIT_ECHO_EVERY_S = 30.0
_STOP_WAIT_UNOBSERVABLE_POLLS = 5
# How long a FREE lock must stay free before the wait believes the engine is gone. A `looplab
# resume` already waiting on this lock (its hand-off wait polls every 50 ms) takes it within
# moments of the release and then lifts the stop, and nothing it does before that is in the log.
_STOP_WAIT_SETTLE_S = 1.0
# The largest server command record `stop --wait` reads. NOT "a few hundred bytes", which this
# said and which a real `inject_node` exceeds (critic 2026-09-26, driven: 2,401,601 bytes): the
# server caps a command's data at 1 MiB of compact UTF-8 and then writes the record with `indent=2`
# and every non-ASCII character escaped — up to three times the data. Well above that worst case;
# a bigger file is not a record any server wrote, and it is named rather than guessed at.
_COMMAND_RECORD_MAX_BYTES = 32 << 20


def _in_flight_node_ids(state, withheld=frozenset()) -> list[int]:
    """The nodes an engine owner admitted to the sandbox and has not closed — what a stop WAITS for,
    and meaningful only while an engine is alive: `eval_activity_started` is cleared by the NEXT
    owner (`events/replay.py::_on_node_eval_started`), so a crashed engine's receipts outlive it.

    Less the lifecycles a pause WITHHELD (`withheld`, `events/eval_occupancy.py::
    withheld_lifecycles`, doc 69 69.12b): admitted, then returned with no terminal, so nothing is
    running for them — "waiting for 1 evaluation already running (node 0)" was false of one."""
    return sorted(n.id for n in state.nodes.values()
                  if n.status is NodeStatus.pending and n.eval_activity_started
                  and not getattr(n, "tombstoned", False)
                  and (n.id, n.attempt) not in withheld)


def _what_the_engine_is_finishing(state, events, withheld=None) -> str:
    """What a stopped engine that still holds its lock is finishing, named from the log alone.

    WP-STOP (MiniOneRec inf13, 2026-09-29): `stop --wait` gave up saying the engine "exits once its
    running evaluation(s) finish" while no evaluation was running — the engine was inside a paid
    proposal, which a stop lets finish (and then refuses the result of) rather than interrupts. The
    sentence now names the running nodes when there are any, else the newest OPEN phase beacon of the
    current engine (a proposal, a novelty check, a build — `events/stop_account.py::open_phase_line`,
    which ignores the steps a dead or exited engine left open), else says that the log shows none.

    The running nodes are counted less the lifecycles a pause WITHHELD, off the same `events`
    (`events/eval_occupancy.py::withheld_lifecycles`, doc 69 69.12b), as on every other line of the
    stop path: their start receipt outlives the withhold, so the fold alone calls them running."""
    from looplab.events.stop_account import open_phase_line

    running = _in_flight_node_ids(
        state, withheld_lifecycles(events) if withheld is None else withheld)
    if running:
        return (f"the engine exits once its running evaluation(s) finish "
                f"(node {', '.join(map(str, running))})")
    # Worded as what the LOG shows, not as a fact about the process: `open_phase_line` scopes to
    # the current engine's rows, and a kill that left no boundary row can still leak a dead step.
    phase = open_phase_line(events)
    if phase is not None:
        return (f"no evaluation is running — the newest step the log shows open is {phase}, a "
                "step a stop lets finish (its result is then refused); the engine exits once it "
                "returns")
    return ("no evaluation is running and the log shows no build or proposal step open — the "
            "engine exits once it finishes its current turn")


def _open_build_card_ids(state) -> list[str]:
    """The Cards whose durable build request is still open — what `--drain-builds` waits to commit.
    Read off the same queue the engine serves (`card_build_requests` past the cursor, less the
    positions a producer already closed ahead of it), so the CLI and the engine agree on "in flight"."""
    requests = list(getattr(state, "card_build_requests", None) or [])
    done = max(0, min(int(getattr(state, "card_builds_done", 0) or 0), len(requests)))
    ahead = set(getattr(state, "card_builds_done_ahead", None) or ())
    return [str(r.get("card_id")) for i, r in enumerate(requests)
            if i >= done and i not in ahead and isinstance(r, dict)]


def _halted_as(state) -> str:
    """How a halted run reads to the operator refused a `--drain-builds` on it."""
    if state.finished:
        return "finished"
    if state.stop_requested:
        return "being finalized"
    return "paused" + (f" ({state.pause_reason})" if state.pause_reason else "")


def _drain_not_standing(events, seq: int) -> str:
    """Why the drain `looplab stop --drain-builds` appended at `seq` does not stand, or `""` while it
    does — read by the same predicate the engine drains by (`speculation.py::_pause_drains_builds`)."""
    from looplab.engine.speculation import SpeculationMixin

    state = fold(events)
    if SpeculationMixin._pause_drains_builds(state):
        return ""
    if state.finished or state.stop_requested:
        return f"the run is {_halted_as(state)}"
    # The pause that took effect says which: an EARLIER one means this row never did.
    if isinstance(state.pause_event_seq, int) and state.pause_event_seq < seq:
        return ("the run was already halted when this stop landed, so the pause that took effect "
                "is an earlier one")
    later = next((e for e in events if e.type == EV_PAUSE and e.seq > seq), None)
    if later is not None:
        reason = later.data.get("reason") if isinstance(later.data, dict) else None
        return ("a later pause cancelled it"
                + (f" ({reason})" if isinstance(reason, str) and reason.strip() else ""))
    return "the stop no longer stands"


def stop_lifted(state) -> str:
    """Why the stop no longer stands, or `""` while it does — as far as the LOG can say. A pause that a
    later `resume` lifted, or a resume request no engine has served yet (the server's post-exit waiter
    spawns `looplab resume` for one, and that child LIFTS a pause), means the engine exiting is not
    the run stopping. The server's OTHER family of engine starter is not in the log at all — see
    `server_commands_restarting`.

    WHO SERVES A PENDING REQUEST, stated with its conditions (critic 2026-09-26, driven): a LoopLab
    server whose root is this run's parent directory, and only when it can read the run's task
    snapshot — at its startup, when it lists the runs, or once the current engine exits; a FINALIZE
    request is served by `looplab finalize`, which wraps the run up rather than lifting the stop."""
    if not state.paused:
        return "the stop was lifted — a later resume/restart un-paused the run"
    if state.resume_pending():
        if state.last_resume_request_mode == "finalize":
            return ("a finalize request is pending and unserved — a LoopLab server serves it by "
                    "starting an engine that wraps the run up (one whose root is this run's parent "
                    "directory, when it can read the run's task snapshot); so does `looplab finalize`")
        return ("a resume request is pending and unserved — a LoopLab server serves it by starting "
                "an engine, which lifts the stop (one whose root is this run's parent directory, when "
                "it can read the run's task snapshot: at its startup, when it lists the runs, or once "
                "this engine exits); so does `looplab resume`")
    return ""


# How recently a command worker must have shown life for `stop --wait` to count its command as an
# engine start that is COMING. A live worker refreshes its `.commands/.<id>.executing` claim on every
# poll of its monitor (`run_commands.py::RunCommandService._heartbeat_execution`, every 50 ms), and a
# record's own `updated_at` moves with each write; the fresher of the two is the pulse. ADVISORY on
# purpose: the server itself never reclaims on age ("a suspended worker can miss every heartbeat and
# later resume"), and neither does this — it only decides whether the wait says "will start"
# (exit 1) or notes what could still start one (exit 0). Two limits, both measured by the third
# critic pass: a server killed in the last 30 s still reads as coming, and a worker inside a step
# that does not heartbeat (its admission fold over a very large log) reads as stale once that step
# outlasts 30 s — MEASURED at 8-11 s for 300k events; the size at which it passes 30 s is an
# extrapolation, not a measurement.
_COMMAND_WORKER_FRESH_S = 30.0


def _pulse_of(value) -> float:
    """A record's `updated_at` as a finite float, or 0.0. A hand-edited 400-digit integer raised
    `OverflowError` here AFTER the pause was appended, and `1e999` read as a worker alive forever
    (critic 2026-09-26, driven)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        pulse = float(value)
    except OverflowError:
        return 0.0
    return pulse if math.isfinite(pulse) else 0.0


def server_commands_restarting(run_dir: Path, *, now: Optional[float] = None,
                               acked: Optional[dict] = None, stopped: bool = False,
                               pause_reason: Optional[str] = None) -> dict:
    """`{"coming", "stale", "uncertain", "unreadable"}` — the server commands that will start an
    engine into `run_dir` now that the current one has exited, those no worker is driving any more,
    those that could not tell whether they started one, and the records no server can read — each as
    printable names. `acked` is the log's acknowledgement index
    (`serve/protocol.py::command_ack_index`); `stopped` is whether the run sits on a stop only the
    operator's resume lifts (`serve/protocol.py::stop_holds_queued_intents`), and `pause_reason`
    that pause's own reason. On such a stop a QUEUED intent — a fork, an inject, a forced confirm or
    ablation, a deep-research request, a strategy pin, a budget extension, an approval — starts
    nothing: a re-drive settles it `deferred_until_resume` (doc 69 69.30); a budget extension on an
    external run's obligations pause still starts one (`serve/protocol.py::waits_for_resume`).

    THE PRECLAIM FAMILY of engine starter (`engine/run_lifecycle.py`, "the launch-in-flight
    handshake"). A command whose policy is `ENSURE_RUNNING` (`node_reset`, `budget_extend`, …; a
    queued intent only off such a stop) or `RESTART_AFTER_EXIT` that the engine did not acknowledge
    before exiting — because its loop head had already left for the drain when the command landed —
    is waited out by its worker, which then starts `looplab resume`, and that LIFTS the stop, as
    long as the exit comes inside the command's own observation deadline (`max_observation_timeout`,
    20 min by default). The plan lives only in the durable record under `.commands/`, never in the
    log `stop_lifted` reads (critic 2026-09-26, driven). `ENSURE_DRIVER_PRESERVE_STOP` (a finalize)
    is left out on purpose: its driver finishes the run and never lifts the pause.

    WHAT A RE-DRIVE OF AN UNSETTLED RECORD WOULD DO decides the rest, each by the server's own rule,
    imported from `serve/protocol.py` rather than copied (critic 2026-09-26, driven: the copy of the
    ack rule read a `3.0` ack as absent, and fell back to the file name for a marker). A record whose
    `engine_ack` postcondition is already in the log (`engine_ack_observed` over `acked`) starts
    nothing: the engine served it before it exited, and a GET settles it `succeeded`. One past its
    `absolute_deadline_at` (`deadline_passed`) starts nothing either — the server settles it
    (`run_commands.py::RunCommandService._settle_if_expired`) — UNLESS it already spawned a child it
    has not seen take the lock (`spawned_by_command` set, `spawn_claim_released` not, the service's
    own fields): unless the server can prove that child took the lock or died, which this check
    cannot, it settles the record `ENGINE_START_UNCERTAIN` ("the detached engine has not exposed
    engine.lock"), so it is counted exactly as that settled record is. Skipping it, as this once did,
    reported the stop as standing until the first GET and "coming" after it.

    COMING vs STALE is the worker's pulse (`_COMMAND_WORKER_FRESH_S`): a server killed mid-command
    leaves its record `executing` for good, and reading that as an imminent restart failed every
    later `stop --wait`. A stale one is not harmless — nothing cancels it, and a server that reads it
    again before its deadline re-drives it — so the wait names it. A record that SETTLED
    `ENGINE_START_UNCERTAIN` is terminal and never re-driven, so neither an ack nor its deadline
    (which every such record the deadline settle writes has passed —
    `run_commands.py::RunCommandService._settle_expired`) says anything about it: the uncertainty is
    its CHILD's, which may still be importing. A RECENT one counts as coming, an older one is named
    for the child it may have left. A record the server's own reader rejects (not JSON,
    not an object, not UTF-8, a symlink) is driven by nothing — it blocks later commands until
    quarantined — so it is a note; one this check cannot read for its own reasons (a directory it
    cannot list, a file past its bound) is counted as coming, because the wait cannot tell what it
    would start."""
    from looplab.serve.protocol import (COMMAND_ACTIVE_STATUSES, ENGINE_START_UNCERTAIN,
                                        EnginePolicy, deadline_passed, engine_ack_observed,
                                        waits_for_resume)

    now = time.time() if now is None else now
    acked = acked or {}
    starting = {EnginePolicy.ENSURE_RUNNING.value, EnginePolicy.RESTART_AFTER_EXIT.value}
    directory = run_dir / ".commands"
    found: dict = {"coming": [], "stale": [], "uncertain": [], "unreadable": []}
    try:
        paths = sorted(directory.glob("cmd_*.json")) if directory.is_dir() else []
    except OSError:
        found["coming"].append(f"{directory} (cannot be listed)")
        return found
    for path in paths:
        try:
            if path.is_symlink():
                raise ValueError("a symlinked command record")
            if path.stat().st_size > _COMMAND_RECORD_MAX_BYTES:
                found["coming"].append(f"{path.stem} (too large for this check to read)")
                continue
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError, RecursionError):
            found["unreadable"].append(path.stem)
            continue
        if record.get("engine_policy") not in starting:
            continue
        status = record.get("status")
        settled_uncertain = (isinstance(record.get("error"), dict)
                             and record["error"].get("code") == ENGINE_START_UNCERTAIN)
        if status not in COMMAND_ACTIVE_STATUSES and not settled_uncertain:
            continue
        uncertain = settled_uncertain
        if not settled_uncertain:
            if (record.get("postcondition") == "engine_ack"
                    and engine_ack_observed(record, acked)):
                continue                    # a GET settles it `succeeded`
            if waits_for_resume(record, stopped, pause_reason=pause_reason):
                continue                    # …or `deferred_until_resume`, starting nothing
            if deadline_passed(record.get("absolute_deadline_at"), now):
                if not (record.get("spawned_by_command")
                        and not record.get("spawn_claim_released")):
                    continue                # a GET settles it `timed_out`, starting nothing
                uncertain = True            # ...or `ENGINE_START_UNCERTAIN`: its child may start
        pulse = _pulse_of(record.get("updated_at"))
        try:
            pulse = max(pulse, (directory / f".{path.stem}.executing").stat().st_mtime)
        except OSError:
            pass
        label = (f"`{record.get('event_type')}` ({path.stem}, "
                 + ("engine start uncertain — its child may still be starting" if uncertain
                    else str(status)) + ")")
        if now - pulse < _COMMAND_WORKER_FRESH_S:
            found["coming"].append(label)
        else:
            found["uncertain" if uncertain else "stale"].append(label)
    return found


def await_engine_exit(run_dir: Path, *, timeout_s: float = 0.0, liveness=None, standing=None,
                      clock=time.monotonic, sleep=time.sleep, echo=typer.echo, describe=None,
                      poll_s: float = _STOP_WAIT_POLL_S,
                      echo_every_s: float = _STOP_WAIT_ECHO_EVERY_S,
                      unobservable_polls: int = _STOP_WAIT_UNOBSERVABLE_POLLS,
                      settle_s: float = _STOP_WAIT_SETTLE_S) -> tuple[str, str]:
    """Block until no engine holds `run_dir/engine.lock`, and say how the wait ended:
    `("exited", "")`, `("timeout", "")`, `("unobservable", "")` or `("lifted", why)`.

    THE LOCK, NOT THE LOG, is what says the engine is gone. A pause is honoured at the loop's next
    iteration, but the loop then DRAINS every evaluation already running (`_drain_adopted_evals`)
    and only then exits and lets the OS release the lock — so "the pause row is folded" is minutes or
    hours earlier than "nothing is running any more", and the second is what an operator stopping
    "after the current node" is waiting for (doc 68 §0 f: an external watcher over the log plus a kill
    by PID, which itself hung on a D-state `ps`). `engine_liveness` probes with a NON-BLOCKING lock
    attempt it releases at once. Its `None` (an unlockable filesystem) is not guessed at: after
    `unobservable_polls` consecutive ones the wait gives up rather than report an exit it never saw.

    A FREE LOCK MUST STAY FREE for `settle_s` before it counts: an engine that takes it straight
    back (a `looplab resume` in its hand-off wait, a server spawn) is waited on in turn, and the stop
    check below then says whether that engine lifted the stop or is finishing the run.

    AND THE STOP MUST STILL STAND (`standing()`, re-asked every poll): a free lock beside a lifted
    pause, or beside a pending resume request, is an engine between two lives, not a stopped run.

    `liveness`, `standing`, `clock`, `sleep` and `describe` are seams so the wait is testable without
    a real engine or a real clock; `describe()` returns the line printed every `echo_every_s`.
    """
    if liveness is None:
        from looplab.engine.run_lifecycle import engine_liveness as liveness
    start = clock()
    next_echo = start + echo_every_s
    unreadable = 0
    free_since = None
    while True:
        alive = liveness(run_dir)
        why = standing() if standing is not None else ""
        if why:
            return "lifted", why
        if alive is None:
            unreadable += 1
            free_since = None
            if unreadable >= unobservable_polls:
                return "unobservable", ""
        else:
            unreadable = 0
            if alive is False:
                if free_since is None:
                    free_since = clock()
                if clock() - free_since >= settle_s:
                    return "exited", ""
            else:
                free_since = None
        now = clock()
        # Never while a free lock is settling: "the engine still holds its lock" would be false, and
        # the settle is bounded, so the timeout is overrun by at most `settle_s`.
        if timeout_s and free_since is None and now - start >= timeout_s:
            return "timeout", ""
        if now >= next_echo:
            next_echo = now + echo_every_s
            echo(describe() if describe is not None
                 else f"still waiting for the engine on {run_dir} to exit")
        sleep(poll_s if free_since is None else min(poll_s, settle_s))


class _TailFold:
    """The log's fold, re-folded only when the log moved — `stop --wait` asks every half second, and
    a whole-log fold per poll measured 0.13-0.15 s on a 30k-event log (critic 2026-09-26): a third
    of a core for an hours-long wait. `EventStore.read_all` is itself incremental (an unchanged log
    costs a stat) and keeps its `Event` objects across ordinary appends, rebuilding them when the
    file is REPLACED — so the key is the length AND the identity of the first and last event, the
    rule the engine's own `_ack_commands` cursor uses: a same-length replacement (a reset in place,
    whose last row is a `resume`) served the stale fold under a `(length, last seq)` key, seqs
    being dense (second critic pass, driven)."""

    def __init__(self, store):
        self._store, self._key, self._state = store, None, None
        self.withheld: frozenset = frozenset()
        # The rows of the latest call, so a caller that needs the log as well as the fold reads the
        # SAME prefix both describe rather than a second `read_all` (the critic, 2026-09-30).
        self.events: list = []

    def __call__(self):
        events = self._store.read_all()
        self.events = events
        key = (len(events), events[0] if events else None, events[-1] if events else None)
        if (self._state is None or self._key is None or key[0] != self._key[0]
                or key[1] is not self._key[1] or key[2] is not self._key[2]):
            self._key, self._state = key, fold(events)
            # …and the lifecycles a pause withheld, off the SAME events under the same key: their
            # rows are diagnostic, so the fold alone calls each of them running (doc 69 69.12b).
            self.withheld = withheld_lifecycles(events)
        return self._state


@app.command()
def stop(run_dir: Path = typer.Argument(..., help="Run directory to STOP (freeze, no finalize)."),
         wait: bool = typer.Option(
             False, "--wait",
             help="block until the engine has exited: every evaluation already running is left to "
                  "finish (a stop never kills one), and then the process releases engine.lock"),
         timeout: float = typer.Option(
             0.0, "--timeout", help="with --wait: give up after this many seconds (0 = no limit)"),
         drain_builds: bool = typer.Option(
             False, "--drain-builds",
             help="let every build already running finish and COMMIT its node (evaluated after "
                  "`looplab resume`) instead of discarding it; nothing new is started. Refused on a "
                  "run that is already halted; a later pause (a plain stop, an engine auto-pause) "
                  "cancels it")):
    """STOP a run: freeze it WITHOUT finalizing — no end-of-run report/lessons/cost roll-up. A running
    engine stops STARTING work on its next iteration, lets every evaluation already running finish,
    then exits; an attempt that FAILS while the stop is pending buys no repair or triage and stays
    pending — `looplab resume` re-runs it — unless the engine closes it before its repair decision
    (a watchdog kill the repair loop does not take, a refused reader, a salvaged metric). An eval
    CANARY that passes while the stop is pending does not start its full evaluation, and a repaired
    attempt that would re-run its whole pipeline does not launch: both stay pending, and `looplab
    resume` runs them — the passed canary is not paid again.
    `--wait` blocks until the engine has exited — "stop after the current node". `--drain-builds`
    also keeps every Card build already running: it finishes and commits its node before the engine
    exits, instead of being closed `run_is_stopping` and discarded (measured on MiniOneRec inf13:
    each restart threw away up to an hour of Developer work per build in flight). A drain rides only
    the stop that halts the run, so the flag is refused on a run already paused, finished or being
    finalized; any later pause — a plain `looplab stop`, an engine auto-pause such as a provider
    outage — cancels it, and the builds still running are then closed as a plain stop closes them.
    The run is resumable (`looplab resume`) or you can `finalize` it later."""
    # A DIRECT PYTHON CALL (`looplab.cli.stop(rd)`, the compatibility surface `finalize` documents)
    # leaves Typer's OptionInfo defaults in place, and an OptionInfo is truthy: only a real `True`
    # waits, so an old caller keeps the old non-blocking behaviour.
    waiting = wait is True
    draining = drain_builds is True
    limit = float(timeout) if isinstance(timeout, (int, float)) else 0.0
    # REFUSED BEFORE ANYTHING IS APPENDED: a flag the command would silently ignore, or read as its
    # opposite (a negative "limit" is no limit, and so is `nan`, which no elapsed time ever reaches),
    # is a refusal, the way `--max-nodes` refuses one.
    if not math.isfinite(limit) or limit < 0:
        raise typer.BadParameter("--timeout must be a finite number >= 0 (0 = no limit)")
    if limit and not waiting:
        raise typer.BadParameter("--timeout only applies with --wait")
    # `healthy=True`: fail closed on a mid-file corruption before appending (P0-4).
    store = _require_run_dir(run_dir, healthy=True)
    if draining:
        # REFUSED BEFORE ANYTHING IS APPENDED too (critic review 2026-09-27). A drain rides only the
        # pause that TAKES EFFECT (`replay.py::_on_pause`), so on a run that is already halted the
        # flag was silently dropped while this command went on to promise "builds already running
        # will finish and commit first". Whatever halted the run decides what its builds become.
        already = fold(store.read_all())
        if already.halted:
            raise CliRefusal(
                f"--drain-builds: {run_dir} is already {_halted_as(already)}. A drain can only ride "
                "the stop that halts a running run; the pause that already stands decides what "
                "happens to the builds in flight. Nothing was appended — `looplab stop` without the "
                "flag records a plain stop.")
    # NOTHING TO STOP (doc 75 UX-05): a finished run used to get a `pause` appended to its finalized
    # log and the line "stopped … (frozen, not finalized)", while `inspect` said `finished=True`.
    # Not under `--wait`: that asks whether the stop STANDS against what the server would still
    # drive (an unacked inject reopens a finished run), and answers it below.
    if not draining and not waiting:
        already = fold(store.read_all())
        # Finished only: a plain stop on a PAUSED run is not a no-op — it cancels a standing
        # `--drain-builds` (`tests/test_a_stop_can_drain_its_builds.py`).
        if already.finished:
            typer.echo(f"{run_dir} already finished; nothing to stop (nothing appended).")
            return
    # NAMED, like `finalize`'s `run_abort {reason: "finalized"}` below. The E2E sweep of 2026-09-23
    # stopped a live run with this command and the run's own exit summary then said "the `pause` row
    # names no reason — nobody can say why" (`events/stop_account.py`) — about a stop an operator
    # typed. `reason` is an optional key of the `pause` contract and the fold already carries it to
    # `RunState.pause_reason`; nothing decides on it (`classify_prior_run` is pinned not to read it).
    # `drain_builds` rides the pause row only when asked for, so a plain stop writes the exact row it
    # always did; the fold reads it only while this pause stands (`RunState.pause_drain_builds`).
    # Read BEFORE the row lands: under `--wait` a finished run still gets its stop (it must stand
    # against a queued server action), but it is not "frozen, not finalized" and has nothing to
    # `resume` or `finalize` — the line said both about the finalized demo (doc 75 UX-05 follow-up).
    was_finished = fold(store.read_all()).finished
    stop_row = store.append(EV_PAUSE, ({"reason": "operator stop (`looplab stop --drain-builds`)",
                                        "drain_builds": True} if draining
                                       else {"reason": "operator stop (`looplab stop`)"}))
    if draining:
        # …AND VERIFIED AFTER IT, because the refusal above reads the log one append earlier: an
        # engine auto-pause landing in between halts the run first, and this row then changes
        # nothing. The stop is recorded either way; the promise is only made when it holds.
        why = _drain_not_standing(store.read_all(), stop_row.seq)
        if why:
            typer.echo(f"stopped {run_dir} (frozen, not finalized), but --drain-builds did NOT take "
                       f"effect: {why}. Builds already running are closed as a plain stop closes "
                       "them.", err=True)
            raise typer.Exit(code=1)
    if was_finished:
        typer.echo(f"{run_dir} is already finished; the stop is recorded so a queued server action "
                   "does not reopen it")
    else:
        typer.echo(f"stopped {run_dir} (frozen, not finalized) — `looplab resume` to continue, "
                   "`looplab finalize` to wrap it up"
                   + ("; builds already running will finish and commit first" if draining else ""))
    if not waiting:
        return
    from looplab.engine.run_lifecycle import engine_liveness
    # RESOLVED: `engine_liveness` refuses (None) a run dir reached through a symlink, and `stop`
    # itself accepts one, so an unresolved path read as "this filesystem cannot lock".
    target = run_dir.resolve()
    current = _TailFold(store)
    # Whether an engine was EVER seen holding the lock, not only at the first probe: one
    # inconclusive first probe must not turn an hours-long wait into "no engine was running".
    seen = {"alive": False}

    def _probe(rd: Path):
        alive = engine_liveness(rd)
        if alive is True:
            seen["alive"] = True
        return alive

    first = _probe(target)
    # `eval_activity_started` outlives a crashed owner, so a node is "running" only while an engine
    # may hold the lock; with a definite "no engine" there is nothing to wait for or report on. The
    # same holds for the Card builds a drain waits to commit (`_open_build_card_ids`): an open request
    # outlives the engine that elected it.
    at_stop = current() if first is not False else None
    running = _in_flight_node_ids(at_stop, current.withheld) if at_stop is not None else []
    building = _open_build_card_ids(at_stop) if at_stop is not None and draining else []
    node_floor = max(at_stop.nodes, default=-1) if at_stop is not None else -1
    if running and first is True:
        typer.echo(f"waiting for the engine to finish {len(running)} evaluation(s) already "
                   f"running (node {', '.join(map(str, running))}) and exit — a stop never "
                   "kills one")
    if building and first is True:
        typer.echo(f"and for {len(building)} build(s) to finish and commit "
                   f"({', '.join(building)})")

    def _describe() -> str:
        now = current()
        still = _in_flight_node_ids(now, current.withheld)
        builds = _open_build_card_ids(now) if draining else []
        parts = ([f"node {', '.join(map(str, still))} evaluating"] if still else []) + (
            [f"build(s) {', '.join(builds)} still running"] if builds else [])
        if parts:
            return "still waiting: " + "; ".join(parts)
        # The step it is finishing, when the log names one (WP-STOP: a paid proposal the stop lets
        # finish can run for hours, and "finishing its turn" alone reads as a hang).
        from looplab.events.stop_account import open_phase_line
        phase = open_phase_line(store.read_all())
        return ("still waiting: no evaluation running, the engine is finishing its turn"
                + (f" (the newest step the log shows open: {phase})" if phase else ""))

    outcome, why = await_engine_exit(target, timeout_s=limit, liveness=_probe,
                                     standing=lambda: stop_lifted(current()),
                                     describe=_describe)
    commands: dict = {"coming": [], "stale": [], "uncertain": [], "unreadable": []}
    if outcome == "exited":
        # ONE MORE LOOK once the lock has stayed free: the log's own starters (`stop_lifted`), and
        # the server's command workers, which record a planned engine start only in `.commands/`.
        why = stop_lifted(current())
        from looplab.serve.protocol import (command_ack_index, standing_pause_reason,
                                            stop_holds_queued_intents)
        state = current()
        rows = store.read_all()
        commands = server_commands_restarting(
            target, acked=command_ack_index(rows),
            stopped=stop_holds_queued_intents(state, events=rows),
            pause_reason=standing_pause_reason(rows))
        if not why and commands["coming"]:
            why = (f"server command(s) {', '.join(commands['coming'])} will start an engine now "
                   "that " + ("this one has exited" if seen["alive"] else "no engine holds the lock")
                   + ", and that lifts the stop")
        if why:
            outcome = "lifted"
    if outcome == "lifted":
        typer.echo(f"the stop on {run_dir} does not stand: {why}")
        raise typer.Exit(code=1)
    if outcome == "unobservable":
        typer.echo(f"cannot observe {target}/engine.lock (a filesystem without working file "
                   "locks), so the engine's exit cannot be waited for; the stop is recorded and "
                   "will be honoured")
        raise typer.Exit(code=1)
    if outcome == "timeout":
        # THE BUILDS TOO (critic review 2026-09-27): under a drain they are what the engine is most
        # likely still waiting on, and a line naming only evaluations sent the operator looking for a
        # node that was not running.
        # …AND WHAT IS REALLY IN FLIGHT (WP-STOP): the line said "its running evaluation(s)" with
        # none running — see `_what_the_engine_is_finishing`.
        now = current()
        open_builds = _open_build_card_ids(now) if draining else []
        typer.echo(f"gave up after {limit:g}s: the engine on {run_dir} still holds its lock. The stop "
                   "is recorded; " + _what_the_engine_is_finishing(now, current.events,
                                                                     current.withheld)
                   + (" and the Card build(s) it is draining commit or close"
                      + (f" (still open: {', '.join(open_builds)})" if open_builds else "")
                      if draining else ""))
        raise typer.Exit(code=1)
    after = current()
    if draining:
        cancelled = _drain_not_standing(store.read_all(), stop_row.seq)
        if cancelled:
            # A drain a later pause ended (a plain stop, an engine auto-pause): the builds still
            # running then were closed the plain stop's way, and the per-Card lines say so.
            typer.echo(f"the drain did not hold to the end: {cancelled} — builds still running "
                       "then were closed as a plain stop closes them")
    if building and seen["alive"]:
        # Only a node minted AFTER the stop was recorded is this drain's commit; an older node of
        # the same Card is an earlier build.
        committed = {n.idea.card_id: n.id for n in after.nodes.values()
                     if n.id > node_floor and getattr(n.idea, "card_id", None) in building}
        for card_id in building:
            typer.echo(f"  {card_id}: " + (f"committed as node {committed[card_id]} — pending, "
                                           "`looplab resume` evaluates it"
                                           if card_id in committed else "closed without a node"))
    for node_id in (running if seen["alive"] else []):
        node = after.nodes.get(node_id)
        if node is None:
            continue
        if node.status is NodeStatus.pending:
            typer.echo(f"  node {node_id}: stopped before it settled — pending; `looplab resume` "
                       "re-runs it")
        else:
            typer.echo(f"  node {node_id}: {node.status.value}"
                       + (f" (metric {node.metric})" if node.metric is not None else ""))
    typer.echo(f"the engine on {run_dir} has exited" if seen["alive"]
               else f"no engine was running on {run_dir}; the stop is recorded")
    if commands["stale"]:
        # A record no worker has driven for 30 s: nothing starts it NOW — so the exit is 0 — but
        # nothing cancels it either, and the NOTE names exactly what brings it back. NOT "an open
        # tab", which this said (third critic pass, driven: the UI polls a submitted command for
        # 8 s and stops) — a GET, a re-submission the UI attaches to, and for a `restart` the next
        # server's startup (`serve/run_commands.py::RunCommandService.recover_pending_restarts`).
        typer.echo(f"note: server command(s) {', '.join(commands['stale'])} ask for an engine and "
                   "no worker has shown life for 30 s. Nothing cancels them before their own "
                   "deadline (20 min from submission by default): a LoopLab server that reads one "
                   "again re-drives it, starts an engine and lifts the stop — a GET of the command "
                   "(the UI makes one when the same action is submitted again), and, for a "
                   "`restart`, the next server started on this run's parent directory")
    if commands["uncertain"]:
        typer.echo(f"note: server command(s) {', '.join(commands['uncertain'])} could not tell "
                   "whether they started an engine; a detached child that did start lifts the stop "
                   "when it takes the lock")
    if commands["unreadable"]:
        typer.echo(f"note: command record(s) {', '.join(commands['unreadable'])} cannot be read by "
                   "any LoopLab server, so none can start an engine — but each blocks every later "
                   "command on this run until the operator quarantines it through `POST /api/runs/"
                   "<run>/resolve-activity-claims` (the owner's token; a harness token is refused)")


@app.command()
def finalize(
    run_dir: Path = typer.Argument(..., help="Run directory to FINALIZE (stop + wrap up)."),
    task_file: Optional[Path] = typer.Option(
        None,
        help="Task file for wrap-up recovery. Defaults to the run's task.snapshot.json."),
):
    """FINALIZE a run: stop it AND run the end-of-run wrap-up (report, cross-run lessons/case, cost
    roll-up, tree.html). Works whether the run is live or already `stop`ped. Idempotent."""
    # `healthy=True`: fail closed on a mid-file corruption before appending (P0-4).
    store = _require_run_dir(run_dir, healthy=True)
    # Command functions are also part of the Python compatibility surface (`looplab.cli.finalize(rd)`
    # in integrations/tests). In a direct call Typer leaves its OptionInfo default object in place;
    # only an actual Path is an explicit override.
    snap = task_file if isinstance(task_file, Path) else (run_dir / "task.snapshot.json")
    # READ WHAT THE WRAP-UP SPENDS UNDER BEFORE WRITING ANYTHING (review 2026-09-22, the W2-2 tail).
    # The strict read — which REFUSES a snapshot this build cannot read, an unknown key included
    # (`core/config.py::CONFIG_SNAPSHOT_SCHEMA`) — ran AFTER the stop intent below was durably
    # appended, so a refused `finalize` had still stopped the run. Read it before either exit of
    # the loop even when the task snapshot is missing: the external run may owe a report/review
    # and the live engine would otherwise honor an unchecked abort. A valid config without a task
    # snapshot can still record intent for the engine's wrap-up. To stop a run whose snapshot this
    # build refuses, `looplab stop` reads no settings at all.
    settings = None
    # Record exactly one stop intent. The server may already have appended it before spawning this
    # command; two direct CLIs can also race. A tail CAS makes both cases idempotent. A terminal run
    # whose current finish is only partially finalized repairs that finish first instead of creating
    # a spurious new stop/finish pair.
    while True:
        events = store.read_all()
        before = fold(events)
        wrap_up_incomplete = terminal_projection_incomplete(before, events)
        if (before.finished and not wrap_up_incomplete
                and not _pending_finalize(before) and not before.resume_pending()):
            # Already complete is a pure read/no-op. Appending a fresh run_abort here would leave a
            # misleading last_stop_request_seq newer than last_finish_seq and make a later raw resume
            # look like an unserved FINALIZE request.
            #
            # SAY THAT IT WAS A NO-OP. This branch used to print the exact bytes the working path
            # prints at the end of this function — `finalized <dir>` — so the one output the operator
            # gets could not distinguish "I ran the wrap-up for you" from "I looked, and did
            # nothing". They are not interchangeable: the reason to type `looplab finalize` at all is
            # usually the suspicion that a run's wrap-up did NOT happen, and answering that suspicion
            # with the same sentence either way is the least useful thing the command can do. It also
            # defeats scripting, since both paths also exit 0. The distinction is free — this branch
            # already knows it took none of the four actions its condition rules out.
            typer.echo(f"already finalized {run_dir} — nothing to do "
                       f"(finished, wrap-up complete, no pending finalize, no pending resume)")
            return
        if settings is None and (snap.exists() or (run_dir / "config.snapshot.json").exists()):
            settings = load_run_settings(run_dir, strict=True)
            if snap.exists():
                task = _load_task(snap, existing_run=True)
        if wrap_up_incomplete or _pending_finalize(before):
            break
        if settings is not None and settings.external_harness:
            from looplab.harness.obligations import external_finish_due
            due = external_finish_due(run_dir, settings, before, events)
            if "source_error" in due:
                raise CliRefusal(f"external finish source unavailable: {due['source_error']}")
            if due["report"] or due["reviews"] or due["pending_nodes"]:
                raise CliRefusal(
                    "external finish obligations remain: "
                    f"report={due['report']}, reviews={due['reviews']}, "
                    f"pending_nodes={due['pending_nodes']}; settle nodes and publish "
                    "the due report/reviews before finalizing")
        tail = events[-1].seq if events else -1
        try:
            store.append(
                EV_RUN_ABORT, {"reason": "finalized"}, expected_last_seq=tail)
            break
        except EventStoreConcurrencyError:
            continue
    if not snap.exists():
        typer.echo(f"marked {run_dir} for finalize; a running engine will wrap it up "
                   f"(task file not found: {snap})")
        return
    # `wrap_up_only` unconditionally: this command's whole contract is "stop it AND wrap it up". It
    # has already appended the stop intent above, so the only move the loop below has left is to
    # emit the final report and finish — it cannot propose, so an unreachable endpoint is a warning
    # about which artifacts the wrap-up loses, not a reason to refuse the wrap-up. Before this, a run
    # whose endpoint had since died could not be finalized AT ALL, and the refusal blamed "empty
    # fallback proposals" on a run that will never propose again.
    eng = _engine(run_dir, task, settings, crash_after=None, wrap_up_only=True)
    _preflight_speculation_authority(eng)
    with _engine_singleton(run_dir) as ok:
        if not ok:
            typer.echo(f"engine already running on {run_dir} — it will finalize on its next iteration")
            return
        started = time.time()
        current_events = eng.store.read_all()
        _preflight_speculation_authority(eng, current_events)
        current = fold(current_events)

        # Once singleton ownership is ours, acknowledge a durable wake even on a terminal run and
        # retire any mid-eval admission left by the former process.
        if _record_engine_owner_boundary(eng):
            current = fold(eng.store.read_all())

        # Crash-boundary repair: an accepted run_finished or any richer incomplete terminal scope
        # must be wrapped up even though Engine.run() would immediately hit the terminal gate. This
        # emits no resume event, so it cannot advance the search epoch or launch candidate work.
        current_events = eng.store.read_all()
        if terminal_projection_incomplete(current, current_events):
            finalize_run(eng, entry_finished=current.finished, start_time=started)
            current = fold(eng.store.read_all())

        if not current.finished:
            # Normal live/stopped path: the loop sees stop_requested at its first decision boundary,
            # emits the common final report + run_finished, and performs the durable wrap-up.
            # No MLflow mirror here on purpose: this wrap-up creates no node, so there is nothing to
            # mirror LIVE, and the finished run is exportable with `looplab export-mlflow`.
            _run_engine_guarded(eng)
    _note = wrap_up_degradation_note(eng)
    typer.echo(f"finalized {run_dir}" + (f" — {_note}" if _note else ""))


@app.command()
def approve(run_dir: Path = typer.Argument(..., help="Run dir awaiting approval."),
            node_id: Optional[int] = typer.Option(
                None, help="Node to approve (default: exact pending subject).")):
    """Approve a paused run (human-in-the-loop): ratify whatever it's waiting on — an agent-proposed
    eval spec, or the final-best node — by appending the matching event so `resume` can finish."""
    # `healthy=True`: fail closed on a mid-file corruption before appending (P0-4).
    store = _require_run_dir(run_dir, healthy=True)
    events = store.read_all()
    state = fold(events)
    expected_seq = events[-1].seq if events else -1

    def append_exact(event_type: str, data: dict) -> None:
        try:
            store.append(event_type, data, expected_last_seq=expected_seq)
        except EventStoreConcurrencyError:
            typer.echo(f"run {run_dir.name} changed while approval was being prepared; refresh and retry")
            raise typer.Exit(2)

    if (state.proposed_spec is not None and state.spec_approval_requested
            and not state.spec_confirmed):
        append_exact(EV_SPEC_APPROVED, {})       # ratify the agent-proposed eval/adapter
        typer.echo(f"approved eval spec for run {run_dir.name}")
        return
    if not state.awaiting_approval:
        typer.echo(f"run {run_dir.name} is not currently awaiting result approval")
        raise typer.Exit(2)
    nid = node_id if node_id is not None else state.approval_subject
    # Validate the target before appending: the fold honors a grant only for a REAL candidate node
    # (subject-bound approval, P0-2), so an explicit `--node-id` typo would append a grant the fold
    # silently ignores while this command printed "approved" — a confusing no-op. Fail loudly instead.
    if nid is not None and nid not in state.nodes:
        typer.echo(f"no node #{nid} in run {run_dir.name} — nothing approved "
                   f"(pass a real node id, or omit --node-id to approve the pending subject)")
        raise typer.Exit(2)
    # A malformed legacy request may be awaiting without a verifiable subject. Never guess best.
    if nid is None:
        typer.echo(f"run {run_dir.name} has no verifiable pending approval subject "
                   "(inspect its events, or pass an explicit --node-id).")
        raise typer.Exit(2)
    node = state.nodes[nid]
    if nid in state.aborted_nodes or node.tombstoned:
        typer.echo(f"node #{nid} in run {run_dir.name} is aborted — reset it before approval")
        raise typer.Exit(2)
    if node_id is None and (state.approval_generation is None
                            or state.approval_generation != node.attempt):
        typer.echo(f"run {run_dir.name} has a stale pending approval lifecycle; inspect events and retry")
        raise typer.Exit(2)
    append_exact(EV_APPROVAL_GRANTED, {"node_id": nid, "generation": node.attempt})
    typer.echo(f"approved node {nid} for run {run_dir.name}")


# THE FULL CONTRACT this command's `--help` printed until doc 75 UX-11, verbatim; the help
# now speaks to the user and the provenance lives here, beside the code it describes:
#
#   The upstream automation's KILL SWITCH from a terminal (doc 73 §4.2 G2, doc 73 §4.3).
#
#   `off` stops the live engine's automatic author (fixes from repairs, the champion's capability) and
#   its automatic check and advance; operations an operator queues are still served. `on` resumes
#   them. The SAME control event `/commands` appends (`upstream_auto_set {enabled, reason}`), through
#   the same payload rule (`engine/upstream_switch.py::normalize_upstream_auto_set`); a running engine
#   reads it at its next turn, a stopped run keeps it for its next engine. A switch already in the
#   requested position appends nothing and says so; a write that lands between this command's read
#   and its append refuses it (exit 2, nothing appended — re-run). `looplab inspect` shows the
#   switch, the queue, the held steps, the author's spend and outcomes, and the advances of the last
#   hour.
@app.command(name="upstream-auto")
def upstream_auto_cmd(
        run_dir: Path = typer.Argument(..., help="The run whose upstream automation to switch."),
        state: str = typer.Argument(..., help="'off' stops every AUTOMATIC upstream step; 'on' resumes them."),
        reason: Optional[str] = typer.Option(None, "--reason", help="Why (kept in the upstream history).")):
    """Switch a run's upstream automation off or on — its kill switch from a terminal.

    `off` stops the automatic author (fixes from repairs, the champion's capability) and the automatic
    check and advance; operations an operator queues are still served. `on` resumes them. A running
    engine reads the switch at its next turn; a stopped run keeps it for its next engine. A switch
    already in that position appends nothing. `looplab inspect` shows the switch and its queue."""
    from looplab.core.errors import ConfigRefusal
    from looplab.engine.upstream_switch import set_upstream_auto
    choice = state.strip().lower()
    if choice not in ("on", "off"):
        raise ConfigRefusal(f"upstream-auto: state must be 'on' or 'off', not {state!r}")
    # Fail closed on a corrupt log before appending, and append through THAT store: the switch's
    # compare-and-swap reads and writes the one log this check vetted (review 2026-10-09).
    store = _require_run_dir(run_dir, healthy=True)
    typer.echo(set_upstream_auto(run_dir, choice == "on", reason, store=store))


@app.command(name="repair-log")
def repair_log_cmd(run_dir: Path = typer.Argument(..., help="Run dir whose events.jsonl to repair.")):
    """Repair a MID-FILE corrupted event log (the FUSE/NFS/S3 case `run`/`resume` fail closed on).

    Backs up the original bytes to `events.jsonl.corrupt-<ts>.bak`, atomically truncates the log to
    its last valid boundary (the recoverable prefix replay already folds), and records the repair as a
    `log_repaired` event. The dropped tail is preserved in the backup for manual salvage. A torn final
    line (the normal crash-mid-append case) is not a corruption and needs no repair.

    Refuses while an engine is live on the run: repair replaces the log with a prefix of itself, and
    a running engine's appends are authoritative events that a replace would silently delete. Holding
    engine.lock for the repair also stops one from starting halfway through it."""
    from looplab.cli import _engine_singleton
    from looplab.events.eventstore import repair_log
    log = run_dir / "events.jsonl"
    # The one caller that must NOT pass `healthy=True`: a mid-file corruption is this command's INPUT,
    # so failing closed on it would make the repair unreachable exactly when it is needed.
    _require_run_dir(run_dir, hint="`repair-log` repairs a run's event log; there is none here.")
    with _engine_singleton(run_dir) as offline:
        if not offline:
            typer.echo(f"refusing to repair {log}: an engine is still running on this run "
                       "(engine.lock is held). Stop it, then repair.")
            raise typer.Exit(2)
        rec = repair_log(log)
    if not rec:
        typer.echo(f"{log} has no mid-file corruption — nothing to repair "
                   "(a torn final line is tolerated on read).")
        return
    typer.echo(
        f"repaired {log}: truncated at line {rec['corrupt_line']} "
        f"(kept {rec['good_records']} record(s), dropped {rec['dropped_lines']}). "
        f"Original backed up to {rec['backup']}. You can now `looplab resume {run_dir}`.")


@app.command()
def init(
    out: Path = typer.Option(Path("looplab.yaml"), help="Where to write the config template."),
    kind: str = typer.Option("dataset", help=f"Task kind to scaffold. One of: {', '.join(_TASK_KINDS)}."),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing file."),
):
    """Scaffold a documented config file (YAML) you can edit and `looplab run`.

    The template leads with the task and active values for the knobs most runs touch, then lists every
    remaining setting commented out at its default. Active values override matching environment
    variables. Run it with
    `looplab run looplab.yaml`."""
    if out.exists() and not force:
        typer.echo(f"{out} already exists (use --force to overwrite)")
        raise typer.Exit(1)
    if kind not in _TASK_KINDS:
        raise typer.BadParameter(f"unknown task kind {kind!r}; choose one of: {', '.join(_TASK_KINDS)}")
    atomic_write_text(out, appconfig.render_template(kind))
    typer.echo(f"wrote {out} — edit it, then: looplab run {out}")
    # What the file needs before it runs, said here rather than discovered as two refusals in a row
    # (doc 75 UX-02): the default `dataset` scaffold names a `data.csv` that does not exist yet, and
    # every kind but the toy ones needs a model.
    from looplab.core.task_kinds import default_backend
    if kind == "dataset":
        typer.echo("  it reads data.csv (a table with a `target` column) next to the file — put your "
                   "data there or edit data_path")
    if (default_backend(kind, chosen=False) or "toy") != "toy":
        typer.echo("  it needs a model (LOOPLAB_LLM_BASE_URL; check it with `looplab smoke`). "
                   "To try LoopLab offline first: looplab init --kind quadratic --out quadratic.yaml")


@app.command(name="reap-service-files")
def reap_service_files_cmd(
    runs_root: Path = typer.Argument(Path("runs"), help="The run root that holds the service files."),
    apply: bool = typer.Option(False, "--apply", help="Actually unlink. Without it, nothing is removed."),
    # 24 h, spelled as a literal rather than imported from `service_reaper`: a Typer default is
    # evaluated at MODULE IMPORT, and that module reaches `serve.appstate`, which imports fastapi —
    # so importing the constant here would make the whole CLI refuse to start without the `[ui]`
    # extra. `tests/test_service_reaper.py` asserts the two agree, so the duplication cannot drift.
    grace_hours: float = typer.Option(
        24.0, "--grace-hours",
        help="Only remove files older than this. 0 disables the grace period — do that only when "
             "no deletion, reset or resume is in flight."),
    show_kept: bool = typer.Option(False, "--show-kept", help="Also list what is being kept, and why."),
    as_json: bool = typer.Option(False, "--json", help="Emit the whole plan as JSON."),
):
    """Find (and with --apply remove) leftovers of finished operations.\fReport — and only with `--apply`, remove — the service files a FINISHED destructive operation
    left in the run root.

    Every whole-run deletion parks a receipt and an identity sidecar beside the runs and takes a
    lifecycle lock; nothing has ever removed one, so they accumulate for the life of the deployment.
    This reports what would go and the rule that decided each file BEFORE anything goes, because a
    sweep whose effect you can only read afterwards is one nobody consented to.

    What it refuses is the point, and it refuses by rule rather than by age alone: a receipt whose
    deletion has not SUCCEEDED (a retry resumes it), a `quarantine_ambiguous` receipt at any age (an
    absorbing state whose receipt is the only record a human still owes that run a look), an
    unfinished reset, a lifecycle lock whose run directory still exists (unlinking a held flock
    silently destroys the mutual exclusion it provides), a live fence, and a quarantine holding a
    run's own bytes. See `looplab/serve/service_reaper.py` for the four rules in full.
    """
    from looplab.serve.service_reaper import apply_service_file_reap, plan_service_file_reap

    # A ROOT THAT ISN'T THERE IS NOT AN EMPTY ROOT. `plan_service_file_reap` catches the `iterdir`
    # OSError and reports "0 service files" with exit 0, so a mistyped `runs_root` read exactly like
    # a clean one — in both modes, and to a scripted caller keyed on the exit code most of all.
    # Checked HERE rather than inside the planner because the planner is also used on a live tree
    # where a partially-readable root is a legitimate (and separately reported) state.
    if not Path(runs_root).is_dir():
        message = f"{runs_root}: no such runs root"
        if as_json:
            typer.echo(json.dumps({"root": str(runs_root), "error": message}, indent=2))
        else:
            typer.echo(message, err=True)
        raise typer.Exit(1)
    grace_seconds = grace_hours * 3600.0
    if not math.isfinite(grace_seconds):
        raise CliRefusal("--grace-hours must be finite when expressed in seconds")
    plan = plan_service_file_reap(runs_root, grace_s=max(0.0, grace_seconds))
    if as_json and not apply:
        typer.echo(json.dumps(plan, indent=2, default=str))
        raise typer.Exit(0)
    if as_json:
        # `--json --apply` used to fall through to prose, so a caller that asked for JSON got
        # neither the plan nor a receipt — for the one invocation of this command that DELETES.
        outcome = apply_service_file_reap(plan)
        typer.echo(json.dumps({"applied": True, "plan": plan, **outcome}, indent=2, default=str))
        raise typer.Exit(1 if outcome["failures"] else 0)
    typer.echo(f"{plan['root']}: {plan['total']} service files, "
               f"{plan['removable']} removable, {plan['kept']} kept "
               f"(grace {grace_hours:g}h)")
    for category in sorted(plan["counts"]):
        counts = plan["counts"][category]
        typer.echo(f"  {category:<18} remove {counts['remove']:>3}   keep {counts['keep']:>3}")
    if show_kept:
        typer.echo("\nKEPT:")
        for record in plan["keep"]:
            typer.echo(f"  {record['name'][:72]:<72} {record['rule']}")
    if not apply:
        typer.echo(f"\nNothing was removed. Re-run with --apply to remove {plan['removable']} file(s).")
        raise typer.Exit(0)
    outcome = apply_service_file_reap(plan)
    typer.echo(f"\nremoved {outcome['removed_count']} file(s); {outcome['failed_count']} failure(s)")
    for failure in outcome["failures"]:
        typer.echo(f"  FAILED {failure['name']}: {failure['error']}")
    raise typer.Exit(1 if outcome["failures"] else 0)
