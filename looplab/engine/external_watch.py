"""Live evaluation observations owned by an external coding agent."""
from __future__ import annotations

import hashlib

import anyio

from looplab.engine.asha_monitor import (_ASHA_GRACE_TICKS, asha_underperforming,
                                         latest_intermediate_sample, sibling_final_metrics,
                                         sibling_metrics_at_resource)
from looplab.engine.train_monitor import (LOG_ROLE_TRAINING, _NON_TRAINING_ROLES,
                                          append_watchdog_row,
                                          read_stage_trajectory, read_training_tail_raw,
                                          resolve_stage_log, trajectory_vetoes_kill,
                                          training_authority_spent)
from looplab.engine.shared import engine_fold as fold
from looplab.events.types import EV_ASHA_RANK, EV_TRAIN_MONITOR_ALERT


async def observe_external_eval(engine, a, cancel, phase: str, *, final_pass: bool = False) -> None:
    """Publish changed, attributed live evidence and wait for a deliberate answer.

    No agent process or internal model is launched. A final observation is preserved without
    waiting for a decision about a process that has already returned.
    """
    # the external agent's checkpoints: an engine reach into the harness taken only in an
    # external_harness run (`tests/test_package_layering.py` DEFERRED, engine -> harness)
    from looplab.harness.checkpoints import CheckpointSubjectGone, answer_for, ask
    from looplab.engine.evaluate import _watch_limiter

    last_digest = None
    watched_stage = None
    watching = False
    under_streak = 0
    cadence = engine._monitor_cadence() if phase == "train_monitor" else engine._asha_cadence()
    metric = (engine._eval_spec or {}).get("metric") or {}
    if final_pass and phase in getattr(a, "_external_observed_phases", set()):
        return  # a live tick already gave the agent this phase's observation
    while True:
        if not final_pass:
            await anyio.sleep(cadence)
        if cancel.is_set():
            return

        def observe():
            nonlocal under_streak, watched_stage, watching
            resolved = resolve_stage_log(a.workdir, a._log_plan)
            if resolved is None or resolved.role in _NON_TRAINING_ROLES:
                return None
            tail = read_training_tail_raw(a.workdir, snapshot=a._log_snapshot,
                                          plan=a._log_plan)
            if not tail:
                return None
            stage = str(getattr(resolved, "stage", "") or getattr(resolved, "name", ""))
            if stage != watched_stage:
                watching = False
                under_streak = 0
                watched_stage = stage
            if phase == "train_monitor":
                eligible = (resolved.role == LOG_ROLE_TRAINING
                            and not training_authority_spent(a.workdir, a._log_plan))
                if eligible and watching:
                    # The same measured-curve veto as the built-in watchdog can
                    # only remove early-stop authority, never create it.
                    eligible = not trajectory_vetoes_kill(read_stage_trajectory(
                        resolved.path, snapshot=a._log_snapshot))
                return stage, tail, eligible, "", {"log_role": resolved.role}
            sample = latest_intermediate_sample(tail, a.workdir, metric)
            if sample is None:
                under_streak = 0
                return None
            state = fold(engine.store.read_all())
            endpoints = sibling_final_metrics(state, a.node_id)
            comparable = sibling_metrics_at_resource(state, a.node_id, metric, sample)
            if len(endpoints) < engine._asha_live_min_siblings:
                under_streak = 0
                return None
            under = (asha_underperforming(sample.value, comparable, state.direction,
                                          quantile=engine._asha_live_quantile)
                     if len(comparable) >= engine._asha_live_min_siblings else None)
            under_streak = under_streak + 1 if under is True else 0
            detail = (f"Intermediate objective={sample.value}; resource={sample.resource_key}:"
                      f"{sample.resource}; completed endpoints={endpoints[:32]}; "
                      f"same-resource peers={comparable[:32]}; "
                      f"same-resource underperforming={under}; "
                      f"consecutive underperforming ticks={under_streak}; "
                      f"minimum before stop={_ASHA_GRACE_TICKS + 1}.")
            retargeted = getattr(state, "objective_key", None) is not None
            if retargeted:
                detail += " Stop disabled: the active objective was retargeted; this curve remains on the task scale."
            return stage, tail, under_streak > _ASHA_GRACE_TICKS and not retargeted, detail, {
                "intermediate": round(sample.value, 6),
                "population": len(endpoints), "comparable_population": len(comparable),
                "direction": str(state.direction), "quantile": engine._asha_live_quantile,
                "endpoint_underperforming": bool(asha_underperforming(
                    sample.value, endpoints, state.direction,
                    quantile=engine._asha_live_quantile)),
                "resource_underperforming": under,
                "underperforming": bool(under) or bool(asha_underperforming(
                    sample.value, endpoints, state.direction,
                    quantile=engine._asha_live_quantile)),
                "kill_comparable": under is not None,
                **({"resource_key": sample.resource_key, "resource": sample.resource}
                   if sample.resource_key is not None and sample.resource is not None else {}),
            }

        try:
            observed = await anyio.to_thread.run_sync(
                observe, limiter=_watch_limiter(), abandon_on_cancel=final_pass)
            if observed is None or cancel.is_set():
                if final_pass:
                    return
                continue
            stage, tail, eligible, details, facts = observed
            digest = hashlib.sha256(tail.encode("utf-8", "replace")).hexdigest()
            if (stage, digest) == last_digest and not watching:
                continue
            last_digest = stage, digest
            redactor = getattr(engine, "_redact", None)
            text = redactor(tail) if callable(redactor) else tail
            # Keep the evidence-bound comparison ahead of a bounded, recent log tail.
            # Truncating the combined string from the end erased ASHA's stop conditions.
            prefix = details[:3000] + "\n" if details else ""
            observation = prefix + text[-(6000 - len(prefix)):]
            # The evaluator can finish while ask() is in the worker thread. Live observation keeps
            # the durable question and its in-process tracking together. A post-eval deadline instead
            # abandons the worker; `ask` revalidates the lifecycle under its write lock, so a late
            # question cannot land in the terminalized or reset generation.
            with anyio.CancelScope(shield=not final_pass):
                question = await anyio.to_thread.run_sync(
                    lambda: ask(engine.run_dir, a.node_id, a.generation, phase,
                                stage=stage, observation=observation,
                                kill_enabled=(eligible and watching and bool(
                                    engine._train_monitor_kill if phase == "train_monitor"
                                    else engine._asha_live_kill)),
                                advisory_cancel=cancel if final_pass else None), limiter=_watch_limiter(),
                    abandon_on_cancel=final_pass)
                observed_phases = getattr(a, "_external_observed_phases", set())
                observed_phases.add(phase)
                a._external_observed_phases = observed_phases
                a._live_questions.append(question["checkpoint_id"])
            if final_pass:
                return  # completion settlement records unanswered review separately from execution
            while not cancel.is_set():
                answer = await anyio.to_thread.run_sync(
                    lambda: answer_for(engine.run_dir, question["checkpoint_id"]),
                    limiter=_watch_limiter())
                if answer is not None:
                    watching = answer["verdict"] == "watch"
                    stop_refused = False
                    if phase == "asha_live" and answer["verdict"] == "abort":
                        # The operator can retarget AFTER POST accepted this answer.
                        # Consuming its old receipt cannot override the current safety veto.
                        stop_refused = await anyio.to_thread.run_sync(
                            lambda: getattr(fold(engine.store.read_all()), "objective_key", None) is not None,
                            limiter=_watch_limiter())
                    # Existing attention/audit readers consume these diagnostic
                    # events. The decision ledger remains the authoritative answer.
                    try:
                        if phase == "train_monitor":
                            await append_watchdog_row(EV_TRAIN_MONITOR_ALERT, {
                                "node_id": a.node_id, "generation": a.generation,
                                "status": ("broken" if answer["verdict"] == "abort" else
                                           "watch" if watching else "healthy"),
                                "reason": answer["reason"][:300],
                                "confidence": 0.0, "log_role": facts["log_role"],
                                "stage": stage,
                                "kill": answer["verdict"] == "abort",
                                "source": answer_source(answer),
                                "checkpoint_id": question["checkpoint_id"]},
                                engine, shield=answer["verdict"] == "abort")
                        else:
                            await append_watchdog_row(EV_ASHA_RANK, {
                                "node_id": a.node_id, "generation": a.generation,
                                **facts,
                                **({"stop_refusal": "objective_retargeted"} if stop_refused else {}),
                                "source": answer_source(answer),
                                "checkpoint_id": question["checkpoint_id"]},
                                engine, shield=answer["verdict"] == "abort")
                    except Exception:  # noqa: BLE001 — diagnostic failure cannot lose the answered stop
                        pass
                    if answer["verdict"] == "abort" and not stop_refused:
                        a.kill_signal.update(kill=True, reason=answer["reason"][:400],
                                             terminal_reason=("monitor_broken" if phase == "train_monitor"
                                                              else "asha_underperforming"))
                        cancel.set()
                        return
                    if stop_refused:
                        last_digest = None  # make the changed objective visible in a fresh advisory question
                    break
                await anyio.sleep(0.3)
            if final_pass:
                return
        except CheckpointSubjectGone:
            # The fold PROVES the lifecycle this watcher observes is no longer pending (a reset or
            # a terminal moved it): no question about it can be asked, now or on a later tick, and
            # the event that moved it owns the node. Not a hiccup to retry, and not a failed final
            # observation to raise into an attempt that no longer exists (critic 2026-09-29). The
            # intervention is handed to the settle as the intervention watcher would have: a final
            # pass runs after that watcher stopped, and an unseen reset settled as an ordinary
            # stale-generation terminal with no superseded record.
            seen = getattr(engine, "_eval_intervention_seen", None)
            if callable(seen) and not a._seen.get("kind"):
                card_id = getattr(getattr(getattr(a, "node", None), "idea", None), "card_id", None)
                kind = seen(a.node_id, a.generation, getattr(a, "start_seq", -1), card_id)
                if kind:
                    a._seen["kind"] = kind
            return
        except Exception:  # noqa: BLE001 — a tick hiccup cannot disable later observation
            # A transient storage/log read cannot turn an enabled review into an
            # implicit 'continue'. Keep observing; an opened question remains due.
            # On the post-eval final pass, the evaluation itself has already finished:
            # record unavailable advisory evidence rather than failing completed GPU work.
            if final_pass:
                a.advisory_review_status = "evidence_unavailable"
                return
            continue


def answer_source(answer: dict) -> str:
    """WHO answered, as the diagnostic monitor rows name it (doc 78 §4). A rule's or the engine's
    answer is never presented as the external agent's decision."""
    return {"rule": "rule", "engine": "engine", "human": "operator"}.get(
        str(answer.get("answerer") or ""), "external_agent")


def attempt_failed(res, node=None, objective_key=None, run_direction=None) -> bool:
    """Did the evaluation this attempt ran FAIL, by the engine's own success rule
    (`eval_attempt_rules.py::attempt_succeeded`)? Then every live monitor question about it is moot.

    `node` says whether it is an ARTIFACT, which succeeds clean with no metric. The rule used to be
    re-spelled here as "non-zero exit, timeout or no metric", which called two engine successes
    failures (review 2026-10-15) — a stall-salvaged attempt (metric printed, non-zero exit from the
    watchdog's kill) and every artifact — so RUN_ATTEMPT skipped their final monitor observation
    and closed their open checkpoints as "ended without a measurement", which was false."""
    if res is None:
        return False
    from looplab.engine.eval_attempt_rules import attempt_succeeded
    try:
        return not attempt_succeeded(res, artifact=getattr(node, "kind", None) == "artifact",
                                     objective_key=objective_key, run_direction=run_direction)
    except (AttributeError, TypeError, ValueError):
        return True


async def settle_external_observations(engine, a, advisory_cancel=None) -> None:
    """A returned evaluator preserves unanswered observations without waiting for advisory review."""
    # the external agent's checkpoints: an engine reach into the harness taken only in an
    # external_harness run (`tests/test_package_layering.py` DEFERRED, engine -> harness)
    from looplab.harness.checkpoints import close_completed_observations, close_unanswered
    from looplab.engine.evaluate import _watch_limiter

    if a._seen.get("kind"):
        return  # explicit operator abort/reset owns the lifecycle
    result = getattr(a, "res", None)
    if result is None or getattr(result, "exit_code", None) is None:
        return  # an incomplete/unknown result does not prove that the process ended
    if attempt_failed(getattr(a, "res", None), getattr(a, "node", None),
                      objective_key=getattr(getattr(a, "state", None), "objective_key", None),
                      run_direction=getattr(getattr(a, "state", None), "direction", None)):
        # A FAILED EVALUATION DOES NOT WAIT FOR AN ADVISORY ANSWER (audit 2026-10-14 L-05, incident
        # C2: the failed stage sat 139 s on a `train_monitor` question). The question asked whether
        # to stop a process that has already ended; the engine closes it, saying so, and the
        # failure goes on to its terminal now.
        res = a.res
        reason = (f"engine: the evaluation already ended without a measurement "
                  f"(exit {getattr(res, 'exit_code', None)}, timed_out="
                  f"{bool(getattr(res, 'timed_out', False))}); this live question is moot")
        try:
            await anyio.to_thread.run_sync(
                lambda: close_unanswered(engine.run_dir, list(a._live_questions), reason,
                                         advisory_cancel=advisory_cancel),
                limiter=_watch_limiter(), abandon_on_cancel=True)
        except Exception:  # noqa: BLE001 — a ledger failure must not hold a failed terminal back
            pass
        return
    try:
        await anyio.to_thread.run_sync(
            lambda: close_completed_observations(engine.run_dir, list(a._live_questions),
                                                 a.node_id, a.generation, advisory_cancel=advisory_cancel),
            limiter=_watch_limiter(),
            abandon_on_cancel=True)
        a.advisory_review_status = "recorded"
    except Exception:  # noqa: BLE001 — unavailable evidence is not review approval or a terminal barrier
        a.advisory_review_status = "evidence_unavailable"


async def settle_post_eval_watch(engine, a, failed_attempt: bool, timeout: float) -> None:
    """Bound every final observation without waiting for an abandoned I/O worker.

    The worker may remain stuck in uninterruptible storage I/O after the async deadline. Its writes
    are fenced by the checkpoint ledger's lifecycle recheck; the attempt itself proceeds with an
    explicit unavailable-evidence record rather than treating the missing review as approval.
    """
    import threading

    advisory_cancel = threading.Event()
    with anyio.move_on_after(timeout) as post_watch:
        if getattr(engine, "_eval_spec", None) and not a._seen.get("kind") and not failed_attempt:
            for phase, enabled in (("train_monitor", getattr(engine, "_train_monitor", False)),
                                   ("asha_live", getattr(engine, "_asha_live", False))):
                if enabled:
                    await observe_external_eval(engine, a, advisory_cancel, phase, final_pass=True)
        if a._live_questions:
            await settle_external_observations(engine, a, advisory_cancel)
    if post_watch.cancelled_caught:
        advisory_cancel.set()
        a.advisory_review_status = "evidence_unavailable"
