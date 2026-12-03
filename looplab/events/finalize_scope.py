"""The finalize-SCOPE projection: is a staged terminal boundary still open?

Pure functions over a raw event list — no engine state, no I/O, no fold. They live in `events/`
rather than `engine/finalize.py` because a POLICY module needs them: `search/speculation_quality.py`
must know whether quality evidence retains a pending finalization scope, and reaching up into the
engine to ask was the layering violation in doc 25 XP-07. `events` imports only `core`, so every
consumer — engine, serve, search — now imports this DOWNWARD.

`engine/finalize.py` re-exports all five names, so its own callers and the five `serve` importers are
unchanged; it remains where the finalization WRITER lives, and this is only the read side.
"""
from __future__ import annotations

from looplab.events.finalize_protocol import (
    FINALIZE_STEP_ABANDONED,
    FINALIZE_STEP_BEGUN,
    FINALIZE_STEP_COMPLETE,
)
from looplab.core.models import RUN_STOP_ERROR
from looplab.events.types import (
    EV_BUDGET,
    EV_CARD_ENRICHED,
    EV_COMMAND_ACK,
    EV_DIVERSITY_ARCHIVE,
    EV_FINALIZATION_FINISHED,
    EV_FINALIZE_STEP,
    EV_LESSONS_DISTILLED,
    EV_LLM_COST,
    EV_LLM_USAGE,
    EV_READMODEL_SKIPPED,
    EV_REFLECTION_NOTE,
    EV_REPORT_GENERATED,
    EV_RUN_FINISHED,
    FENCE_NEUTRAL_EVENTS,
)


def adjacent_claim(event) -> bool:
    """Validate an optional physical tail claim carried by a lifecycle event."""
    data = event.data or {}
    if "after_seq" not in data:
        return True
    raw = data.get("after_seq")
    if isinstance(raw, bool):
        return False
    try:
        after_seq = int(raw)
    except (TypeError, ValueError, OverflowError):
        return False
    return event.seq is not None and event.seq == after_seq + 1


# Keep the engine's declared pre-public import seam resolvable.
_adjacent_claim = adjacent_claim


def _finalize_begun(events, scope: str):
    return next(
        (
            event
            for event in reversed(events)
            if event.type == EV_FINALIZE_STEP
            and (event.data or {}).get("scope") == scope
            and (event.data or {}).get("step") == FINALIZE_STEP_BEGUN
            and _adjacent_claim(event)
        ),
        None,
    )


def _scope_has_step(events, scope: str, step: str) -> bool:
    return any(
        event.type == EV_FINALIZE_STEP
        and (event.data or {}).get("scope") == scope
        and (event.data or {}).get("step") == step
        for event in events
    )


def finalize_scope_quiescent(events, scope: str) -> bool:
    """Whether a staged finish has seen only its own effects/diagnostics since its CAS claim.

    A control, reset, inject, resume, or unknown domain event invalidates the stale finish decision.
    Cost deltas and command acknowledgements are allowed: they are diagnostics produced while the
    synchronous paid report is completing, not a change to the decision snapshot.
    """
    begun = _finalize_begun(events, scope)
    if begun is None:
        return True  # compatibility: short-lived scoped terminal format without a begun marker
    for event in events:
        if event.seq is None or event.seq <= begun.seq:
            continue
        data = event.data or {}
        if event.type == EV_FINALIZE_STEP and data.get("scope") == scope:
            continue
        if event.type == EV_REPORT_GENERATED and data.get("finalize_scope") == scope:
            continue
        if event.type in FENCE_NEUTRAL_EVENTS:
            # Rows that cannot move this decision (`events/types.py::FENCE_NEUTRAL_EVENTS`): every
            # diagnostic but a FOREIGN `finalize_step` (the own-scope one was admitted just above),
            # plus `llm_usage`. Without this, the `agent_phase_*` rows the engine's phase sink
            # writes around a tool-loop FINISH REPORT read as foreign: the scope was abandoned, the
            # next loop turn bought another report, and the run never finished (review 2026-09-22,
            # EVT-01: 122 reports and 0 `run_finished` in 20 s) — and a crash after such a report
            # made the scope unrecoverable through `incomplete_finalize_scope`.
            continue
        if event.type in {EV_LLM_USAGE, EV_COMMAND_ACK, EV_READMODEL_SKIPPED,
                          EV_REFLECTION_NOTE, EV_LESSONS_DISTILLED, EV_CARD_ENRICHED}:
            # The reflection finalize step emits reflection_note (always) and lessons_distilled
            # (comparative). They are this finalization's OWN effects, so — like llm_usage/command_ack
            # diagnostics — they must not read as a foreign event that abandons scope-based recovery
            # (REPLAY-1): otherwise a crash after reflection_note but before the completion markers
            # leaves the non-modern error-recovery finish permanently unfinished.
            # `card_enriched` is the same case, found later: `finalize_run` appends it itself via
            # `_sync_card_enrichments` between the scope's `begun` claim and `_publish_completion`.
            # Left out, a crash in that window made the finalization's OWN effect read as foreign —
            # `finalize_scope_quiescent` False, `incomplete_finalize_scope` None — and for a scoped
            # finish WITHOUT `finalization_required` (exactly the old scoped-log population this
            # predicate exists for) `should_finalize` never fired again, so the llm_cost roll-up and
            # completion markers stayed missing forever. It is main-task-authored and
            # selection-fenced by replay, so it qualifies on the same terms as the reflection pair.
            continue
        if event.type in {EV_BUDGET, EV_DIVERSITY_ARCHIVE, EV_LLM_COST} and (
            data.get("finalize_scope") == scope
        ):
            continue
        if event.type == EV_FINALIZATION_FINISHED:
            continue
        if event.type == EV_RUN_FINISHED:
            if data.get("finalize_scope") == scope and _adjacent_claim(event):
                continue
            # An outer invocation guard can record the exception raised after ``begun``. It must not
            # steal the original terminal intent; recovery republishes the exact staged payload.
            if is_guarded_abort(data.get("reason")):
                continue
        return False
    return True


# THE GUARDED-ABORT CLASS, and why it is a predicate rather than a literal ANYWHERE.
#
# `reason == "error"` never meant "this run crashed". It means "this terminal event was written by
# `cli/run_cmds.py::_run_engine_guarded`'s outer handler rather than by the engine's own clean
# finish", and the finalization protocol keys on that distinction: an outer invocation guard may
# record the exception raised after `begun`, and it must not steal the original terminal intent.
#
# Reaching the operator's spend ceiling travels that same path while being the DESIGNED end of a
# budgeted run, so `run_finished` now names it `budget_exhausted` -- measured on the 2026-08-24
# campaign, all eleven finishes in `runs-B` said `error` and every one was the ceiling, zero
# genuine failures. Introducing that reason WITHOUT this predicate would have flipped all six
# protocol checks at once and made a guarded abort look like a clean engine finish.
#
# The six checks in `engine/finalize.py` and this file were converted on the day the reason was
# introduced; docs/57 (`guarded-abort-class-has-six-private-spellings`, closed 2026-09-06) then
# found the OLDER decision sites the paragraph above had not reached, every one still comparing
# the literal over `stop_reason` (or `run_finished.reason`) and every one an inert defense-in-depth
# layer for the ORDINARY terminal of a budgeted campaign: `orchestrator.py::_enter_run`'s
# abort-scope republish ("a retryable failed wrap-up", never retried for `budget_exhausted`) and
# its `entry_finished` gate beside the re-run-wrap-up-once path; `cli/run_cmds.py::
# classify_prior_run` (`pending_finalize` excluded the ceiling class); `serve/control_validation.py
# ::_decide_run_abort` (an operator's abort on a ceiling-ended run answered `noop` where an `error`
# finish got `append`); two spellings in `serve/run_commands.py`; `serve/appstate.py::phase`
# (published the ceiling's not-yet-finalized finish as FINISHED); the observation pair
# `serve/command_observation.py::domain_failure_after` / `has_non_error_finish_after`, which
# `run_commands` reads its own answers off and which must therefore name a finish the same way;
# and -- found by the tree-wide scan, not by the review that counted six -- the FOLD's own
# crash-prefix clause in `events/replay.py::_on_run_finished`, which retained a mid-build marker
# for resume recovery on `error` and cleared it on the ceiling written by the same guard from the
# same exception. All route through `is_guarded_abort` now, and
# `tests/test_budget_exhausted_is_not_an_error.py` bans every literal spelling over the whole
# `looplab/` tree -- which is what would have caught this on the day.
# Built FROM `core/models.py::RUN_STOP_ERROR` rather than repeating its literal (doc 52 row 6):
# the write site in `cli/run_cmds.py` names that constant, and after the 2026-09-07 merge this
# tuple is the only other place the word appears — two registries for one word is how the
# eleven literals row 6 collected got there in the first place.
GUARDED_ABORT_REASONS = (RUN_STOP_ERROR, "budget_exhausted")


def is_guarded_abort(reason) -> bool:
    """True when a `run_finished` reason was written by the guarded-abort path."""
    return str(reason or "").lower() in GUARDED_ABORT_REASONS


def incomplete_finalize_scope(events) -> str | None:
    """Return the latest valid scoped terminal intent until its local checklist is complete.

    Legacy markerless finishes remain complete. A modern CAS claim that lost to a foreign event is
    ignored rather than later swallowing that control. ``finalization_pending()`` independently
    covers upstream ``finish_seq``-only logs.
    """
    candidate: tuple[int, str] | None = None
    for event in events:
        data = event.data or {}
        is_begun = (
            event.type == EV_FINALIZE_STEP
            and data.get("step") == FINALIZE_STEP_BEGUN
            and _adjacent_claim(event)
        )
        is_finished = (
            event.type == EV_RUN_FINISHED
            and not is_guarded_abort(data.get("reason"))
            and _adjacent_claim(event)
        )
        scope = data.get("scope") if is_begun else data.get("finalize_scope")
        if (is_begun or is_finished) and isinstance(scope, str) and scope:
            candidate = (event.seq, scope)
    if candidate is None:
        return None
    _, scope = candidate
    if (_scope_has_step(events, scope, FINALIZE_STEP_COMPLETE)
            or _scope_has_step(events, scope, FINALIZE_STEP_ABANDONED)):
        return None
    return scope if finalize_scope_quiescent(events, scope) else None
