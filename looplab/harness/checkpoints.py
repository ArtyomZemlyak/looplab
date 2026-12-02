"""Durable, lifecycle-fenced questions asked of the external agent during an eval.

The engine never calls a model here. Stage/deadline gates require an explicit answer;
live observers preserve unresolved review separately once their evaluator returns. The append-only
ledger survives server and engine restarts, and answers are bound to a run incarnation
and the exact node lifecycle. The engine does not trust an answer about a different
checkpoint or a completed/reset node.
"""
from __future__ import annotations

import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Optional

import orjson
from fastapi import HTTPException

from looplab.core.atomicio import append_jsonl_bytes_locked
from looplab.core.jsonlio import read_jsonl_lenient_with_health
from looplab.events.eventstore import (EventStore, EventStoreLockError, interprocess_lock,
                                       log_integrity)
from looplab.events.replay import fold
from looplab.events.run_generation import run_generation_token
from looplab.harness.checkpoint_history import (CHECKPOINT_PHASES as _PHASES,
                                               allowed_verdicts, checkpoint_records,
                                               current_question_authority, project_checkpoints)

_MAX_LEDGER = 16 * 1024 * 1024


def respond_external_checkpoint(receipt_path: Path, journal: Path, checkpoint: dict,
                                request: dict, **verification) -> dict:
    """Fence a cooperative external barrier against the current wrap receipt."""
    from looplab.harness.external_attempts import _read, attempt_abort
    from looplab.harness.midrun_switch import decide_midrun

    row = _read(receipt_path)
    for key in ("attempt_id", "incarnation", "arm_id"):
        if not row.get(key) or checkpoint.get(key) != row[key]:
            raise ValueError("external checkpoint is stale or belongs to a different arm")
    if request.get("verdict") == "switch_runtime":
        # A coordinator must first stop the old trainer cooperatively and settle its tree.
        verification["old_tree_exited"] = lambda: (
            row.get("process_exited") is True and row.get("descendants_settled") is True
            and (not row.get("devices") or row.get("lease_released") is True)
        )
        verification["prior_gpu_hours"] = row.get("cumulative_gpu_hours", row.get("gpu_hours"))
    decision = decide_midrun(journal, checkpoint, request, **verification)
    if decision["verdict"] == "emergency_abort" and row.get("status") == "running":
        attempt_abort(receipt_path, attempt_id=row["attempt_id"], expected_incarnation=row["incarnation"])
    return decision


class CheckpointSubjectGone(ValueError):
    """`ask` refused because the fold PROVES the asked lifecycle moved: the node's generation is
    past the asked one, or it is the asked one and no longer pending.

    No answer could ever be matched to such a question (`pending` lists only pending lifecycles),
    and the state does not heal: a lifecycle leaves `pending` only through a terminal or a reset,
    and a reset bumps the generation. One caller meets it on purpose — a confirm RE-MEASUREMENT of
    an evaluated node runs the same stage chain (in external mode the operator's `force_confirm`;
    the noise floor has the same shape but never runs there) — and one by accident, an attempt a
    reset or abort abandoned mid-eval. A caller that retried it would spin until cancelled, and a
    re-measurement passes no cancel (critic 2026-09-29, driven): so it is a TYPE, apart from the
    transient errors a caller does retry. A node the read does not show, or shows at an EARLIER
    generation, proves nothing moved — the read may simply be behind — and stays a plain,
    retryable `ValueError`."""


def _claim_seq(events, node_id: int, node_generation: int) -> int:
    """The latest evaluator invocation, even after a crash/reclaim of the same ID."""
    return max((event.seq for event in events if event.type == "eval_invocation_claimed"
                and event.data.get("node_id") == node_id
                and event.data.get("generation") == node_generation), default=-1)


def _path(rd: Path) -> Path:
    return Path(rd) / "harness_checkpoints.jsonl"


def _rows(path: Path) -> list[dict]:
    if path.exists() and path.stat().st_size > _MAX_LEDGER:
        raise OSError("external checkpoint ledger exceeds its review bound")
    rows, health = read_jsonl_lenient_with_health(path)
    checkpoint_records(rows, health)
    if not health["read_complete"]:
        raise OSError("external checkpoint journal is incomplete; repair the source before responding")
    return rows


def _projection(rows: list[dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    health = {"read_complete": True}
    records = checkpoint_records(rows, health)
    if not health["read_complete"]:
        raise OSError("external checkpoint records are incomplete")
    return records


def _require_event_source(rd: Path):
    path = Path(rd) / "events.jsonl"
    if not log_integrity(path)["complete"]:
        raise OSError("external checkpoint event history is incomplete")
    # Display readers may call a missing/empty log complete. An existing checkpoint
    # cannot be resolved without its run's event source.
    if path.stat().st_size == 0:
        raise OSError("external checkpoint event history is absent")


def _events(rd: Path):
    _require_event_source(rd)
    events = EventStore(Path(rd) / "events.jsonl").read_all()
    # Detect a damaged append during the read; an ordinary valid append is harmless.
    _require_event_source(rd)
    return events


def _event_write_fence(rd, advisory_cancel):
    # A deadline-bound observer owns no execution verdict. Its possibly stuck sidecar I/O
    # cannot hold the engine event append lock. Readers independently fence its question ID
    # against the current pending lifecycle, including a write already in kernel I/O at expiry.
    if advisory_cancel is not None:
        return nullcontext()
    return interprocess_lock(Path(str(rd / "events.jsonl") + ".lock"), required=True)


def ask(rd: Path, node_id: int, node_generation: int, phase_id: str,
        *, stage: str = "", expectation: str = "", observation: str = "",
        kill_enabled: bool = False, advisory_cancel=None) -> dict:
    """Open one question; the engine calls this in the eval worker or observer."""
    if advisory_cancel is not None and (kill_enabled or phase_id not in ("train_monitor", "asha_live")):
        raise ValueError("only an advisory monitor can use the post-eval deadline")
    if phase_id not in _PHASES:
        raise ValueError("unknown external checkpoint phase")
    events = _events(rd)
    state = fold(events)
    node = state.nodes.get(node_id)
    if node is None or node.attempt < node_generation:
        # Not proof of a move: a read that does not yet show the lifecycle the evaluator runs.
        raise ValueError("node lifecycle not visible to the checkpoint yet")
    if node.attempt != node_generation or node.status != "pending":
        raise CheckpointSubjectGone("node lifecycle changed before checkpoint")
    row = {"type": "question", "checkpoint_id": uuid.uuid4().hex,
           "run_uid": state.run_uid, "run_generation": run_generation_token(events),
           "node_id": node_id, "node_generation": node_generation,
           "claim_seq": _claim_seq(events, node_id, node_generation),
           "phase_id": phase_id, "stage": stage[:160],
           "expectation": expectation[:1000], "observation": observation[-6000:],
           "kill_enabled": bool(kill_enabled), "created_at": time.time()}
    path = _path(rd)
    # The event writer's OWN lock closes the last check -> append race. A post-eval reader abandoned
    # on I/O may wake after a terminal or reset; it must not publish its stale question into that
    # new lifecycle merely because its earlier fold was valid.
    with _event_write_fence(rd, advisory_cancel):
        latest_events = _events(rd)
        latest_state = fold(latest_events)
        latest_node = latest_state.nodes.get(node_id)
        if (latest_node is None or latest_node.attempt != node_generation
                or latest_node.status != "pending"
                or latest_state.run_uid != row["run_uid"]
                or run_generation_token(latest_events) != row["run_generation"]
                or _claim_seq(latest_events, node_id, node_generation) != row["claim_seq"]):
            raise CheckpointSubjectGone("node lifecycle changed before checkpoint write")
        with interprocess_lock(Path(str(path) + ".lock"), required=True):
            rows = _rows(path)
            if advisory_cancel is not None and advisory_cancel.is_set():
                raise CheckpointSubjectGone("advisory observer deadline expired")
            append_jsonl_bytes_locked(path, orjson.dumps(row))
            # ROUTINE QUESTIONS ARE ANSWERED BY THE AGENT'S DECLARED RULES, here, in the same critical
            # section (`harness/monitor_rules.py`, audit 2026-10-14 L-05): the engine never waits on a
            # question whose answer the agent already wrote down as policy, and the answer says it was
            # a rule — never an agent decision.
            _answer_by_rule(rd, path, row, rows)
    return row


def rule_previous_progress(rows: list[dict], question: dict) -> Optional[float]:
    """The `progress` a RULE answer last recorded for `question`'s lifecycle (same node, node
    generation and phase) among journal `rows` — what `progress_advances` compares against.

    `rows` are the journal rows that PRECEDED the question (what `ask` saw when it decided). The
    ONE reading: `ask` decides with it, and the agent-event pump judges whether an open question is
    routine with it (`serve/agent_events.py::AgentEventPump._routine_by_rules`) — a pump that kept
    its own memory instead called "routine" a question `ask` had left open because progress
    stalled (review 2026-10-15)."""
    previous = None
    questions = {r["checkpoint_id"]: r for r in rows if r.get("type") == "question"}
    for r in rows:
        if r.get("type") != "answer" or not isinstance(r.get("rule_facts"), dict):
            continue
        q = questions.get(r.get("checkpoint_id"))
        if (q is not None and q.get("node_id") == question.get("node_id")
                and q.get("node_generation") == question.get("node_generation")
                and q.get("phase_id") == question.get("phase_id")
                and isinstance(r["rule_facts"].get("progress"), (int, float))):
            previous = r["rule_facts"]["progress"]
    return previous


def rule_previous_progress_by_rule(rows: list[dict], question: dict) -> dict[str, float]:
    """Per-`rule_id` last recorded `progress` for `question`'s lifecycle (used by `any_of` rules)."""
    by_rule: dict[str, float] = {}
    questions = {r["checkpoint_id"]: r for r in rows if r.get("type") == "question"}
    for r in rows:
        if r.get("type") != "answer" or not isinstance(r.get("rule_facts"), dict):
            continue
        q = questions.get(r.get("checkpoint_id"))
        rid = r.get("rule_id")
        if (q is not None and isinstance(rid, str) and rid
                and q.get("node_id") == question.get("node_id")
                and q.get("node_generation") == question.get("node_generation")
                and q.get("phase_id") == question.get("phase_id")
                and isinstance(r["rule_facts"].get("progress"), (int, float))):
            by_rule[rid] = r["rule_facts"]["progress"]
    return by_rule


def _answer_by_rule(rd: Path, path: Path, question: dict, rows: list[dict]) -> None:
    from looplab.harness.monitor_rules import evaluate, read_rules

    rules = read_rules(rd)
    if not rules:
        return
    previous = rule_previous_progress(rows, question)
    previous_by_rule = rule_previous_progress_by_rule(rows, question)
    try:
        verdict = evaluate(rules, question, previous_progress=previous,
                           previous_by_rule=previous_by_rule)
    except Exception:  # noqa: BLE001 — a rule that cannot be evaluated leaves the question to the agent
        return
    if verdict is None:
        return
    append_jsonl_bytes_locked(path, orjson.dumps({
        "type": "answer", "checkpoint_id": question["checkpoint_id"],
        "verdict": verdict["verdict"], "failure_kind": "", "reason": verdict["reason"][:1000],
        "action_id": f"rule:{question['checkpoint_id']}", "answered_at": time.time(),
        "answerer": "rule", "rule_id": verdict["rule_id"], "rule_facts": verdict["facts"]}))


def close_unanswered(rd: Path, checkpoint_ids, reason: str, *, advisory_cancel=None) -> list[str]:
    """Record an ENGINE answer for live questions that can no longer matter — the evaluation they
    asked about already ended (a failed stage must not wait for an advisory answer). Only advisory
    live-monitor questions are closed; returns the ids answered here."""
    path = _path(rd)
    closed = []
    with _event_write_fence(rd, advisory_cancel):
        events = _events(rd)
        state = fold(events)
        generation = run_generation_token(events)
        with interprocess_lock(Path(str(path) + ".lock"), required=True):
            questions, answers = _projection(_rows(path))
            for cid in checkpoint_ids:
                if advisory_cancel is not None and advisory_cancel.is_set():
                    break
                q = questions.get(cid)
                if q is None or cid in answers or q.get("phase_id") not in ("train_monitor", "asha_live"):
                    continue
                node = state.nodes.get(q["node_id"])
                if (q.get("run_uid") != state.run_uid or q.get("run_generation") != generation
                        or node is None or node.attempt != q["node_generation"]
                        or node.status != "pending"
                        or q.get("claim_seq") != _claim_seq(events, q["node_id"],
                                                            q["node_generation"])):
                    continue
                append_jsonl_bytes_locked(path, orjson.dumps({
                    "type": "answer", "checkpoint_id": cid, "verdict": "continue",
                    "failure_kind": "", "reason": reason[:1000], "action_id": f"engine:{cid}",
                    "answered_at": time.time(), "answerer": "engine"}))
                closed.append(cid)
    return closed


def close_completed_observations(rd: Path, checkpoint_ids, node_id: int,
                                 node_generation: int, *, advisory_cancel=None) -> list[str]:
    """Close only the operational stop question of a returned evaluator, without answering review.

    The observation stays immutable. This is neither a healthy verdict nor permission for another
    attempt; stage/deadline gates are never eligible, and reset/reclaim fences are retained.
    """
    path = _path(rd)
    closed = []
    with _event_write_fence(rd, advisory_cancel):
        events = _events(rd)
        state = fold(events)
        node = state.nodes.get(node_id)
        if node is None or node.attempt != node_generation or node.status != "pending":
            return []
        generation = run_generation_token(events)
        claim_seq = _claim_seq(events, node_id, node_generation)
        with interprocess_lock(Path(str(path) + ".lock"), required=True):
            questions, resolutions = _projection(_rows(path))
            for cid in checkpoint_ids:
                if advisory_cancel is not None and advisory_cancel.is_set():
                    break
                q = questions.get(cid)
                if (q is None or cid in resolutions
                        or q["phase_id"] not in ("train_monitor", "asha_live")
                        or q["node_id"] != node_id or q["node_generation"] != node_generation
                        or q["run_uid"] != state.run_uid or q["run_generation"] != generation
                        or q["claim_seq"] != claim_seq):
                    continue
                append_jsonl_bytes_locked(path, orjson.dumps({
                    "type": "closure", "checkpoint_id": cid, "disposition": "ended_before_decision",
                    "review_status": "unreviewed", "answerer": "engine", "closed_at": time.time(),
                    "action_id": f"ended:{cid}",
                    "reason": "The evaluator returned before a decision; its observation remains unreviewed."
                }))
                closed.append(cid)
    return closed


def answer_for(rd: Path, checkpoint_id: str) -> dict | None:
    events = _events(rd)
    state = fold(events)
    history = project_checkpoints(_rows(_path(rd)), {"read_complete": True},
                                  events, state, run_generation_token(events))
    # Receipt replay proves prior acceptance. A worker needs authority for THIS
    # pending lifecycle and claim; a reset/reclaim must not inherit the verdict.
    for row in history:
        question = row["question"]
        if (question["checkpoint_id"] == checkpoint_id
                and row["lifecycle"] == "same_node_attempt"
                and state.nodes[question["node_id"]].status == "pending"):
            return row["answer"]
    return None


def pending(rd: Path, expected_generation: str) -> list[dict]:
    events = _events(rd)
    if run_generation_token(events) != expected_generation.lower():
        raise HTTPException(409, "run generation changed")
    state = fold(events)
    questions, answers = _projection(_rows(_path(rd)))
    return [current_question_authority(q, state) for key, q in questions.items() if key not in answers
            and q["run_generation"] == expected_generation.lower()
            and q["run_uid"] == state.run_uid
            and q.get("claim_seq") == _claim_seq(events, q["node_id"], q["node_generation"])
            and (node := state.nodes.get(q["node_id"])) is not None
            and node.attempt == q["node_generation"] and node.status == "pending"]


def respond(srv, rd: Path, body, *, answerer: str = "agent") -> dict:
    from looplab.core.config import read_config_snapshot
    from looplab.runtime.command_eval import STAGE_CHECK_HARD_KINDS

    try:
        with srv.commands.sequence(rd):
            if not read_config_snapshot(rd / "config.snapshot.json").external_harness:
                raise HTTPException(409, "checkpoints require external harness mode")
            events = _events(rd)
            generation = run_generation_token(events)
            if not generation or generation != body.expected_generation.lower():
                raise HTTPException(409, "run generation changed")
            state = fold(events)
            path = _path(rd)
            with interprocess_lock(Path(str(path) + ".lock"), required=True):
                questions, answers = _projection(_rows(path))
                q = questions.get(body.checkpoint_id)
                if q is None or q["run_generation"] != generation or q["run_uid"] != state.run_uid:
                    raise HTTPException(404, "checkpoint not found in this run incarnation")
                previous = answers.get(body.checkpoint_id)
                if previous:
                    if previous.get("type") == "closure":
                        raise HTTPException(409, {"code": "checkpoint_execution_ended",
                                                  "message": "The evaluator ended; its observation remains unreviewed."})
                    if (previous["action_id"] != body.action_id
                            or previous["verdict"] != body.verdict
                            or previous["failure_kind"] != body.failure_kind
                            or previous["reason"] != body.reason):
                        raise HTTPException(409, "checkpoint already answered differently")
                    return {"ok": True, "replayed": True, "answer": previous}
                node = state.nodes.get(q["node_id"])
                if node is None or node.attempt != q["node_generation"] or node.status != "pending":
                    raise HTTPException(409, "checkpoint node lifecycle changed")
                if q.get("claim_seq") != _claim_seq(events, q["node_id"], q["node_generation"]):
                    raise HTTPException(409, "checkpoint belongs to a superseded evaluator attempt")
                if q["phase_id"] == "stage_check":
                    if body.verdict not in allowed_verdicts(q):
                        raise HTTPException(400, "stage check needs proceed, inconclusive or fail")
                    if body.verdict == "fail" and (body.failure_kind not in STAGE_CHECK_HARD_KINDS
                                                    or body.failure_kind == "unstructured"
                                                    or (body.failure_kind == "declared_condition_violated"
                                                        and not q["expectation"])):
                        raise HTTPException(400, "invalid stage failure kind")
                elif q["phase_id"] == "deadline_grace":
                    if body.verdict not in allowed_verdicts(q):
                        raise HTTPException(400, "deadline review needs extend or stop")
                elif body.verdict not in allowed_verdicts(current_question_authority(q, state)):
                    raise HTTPException(400, "this monitor is advisory; abort is disabled")
                if body.verdict != "fail" and body.failure_kind:
                    raise HTTPException(400, "failure_kind is only valid on fail")
                row = {"type": "answer", "checkpoint_id": body.checkpoint_id,
                       "verdict": body.verdict, "failure_kind": body.failure_kind,
                       "reason": body.reason, "action_id": body.action_id,
                       "answered_at": time.time(),
                       # WHO answered (doc 78 §4): `agent` (the harness credential) or `human`
                       # (the owner). Rule and engine answers are written by LoopLab itself.
                       "answerer": answerer if answerer in ("agent", "human") else "agent"}
                append_jsonl_bytes_locked(path, orjson.dumps(row))
                return {"ok": True, "replayed": False, "answer": row}
    except HTTPException:
        raise
    except (OSError, EventStoreLockError, ValueError, KeyError) as exc:
        raise HTTPException(503, "checkpoint ledger unavailable") from exc
