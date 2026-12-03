"""Composite harness operations: one MCP call for the steps an external agent otherwise scripts.

Historical incident details omitted.

* `submit_experiment` — (optional) pre-register the experiment in the run's protocol journal,
  (optional) add the research question it answers, (optional) publish the research memo, record
  the reviewed decisions the run's settings require, and inject the candidate filed under the
  question with its concepts. `dry_run=True` reads progress and validates without writing.
* `finish_run` — (optional) publish the final report, (optional) the run-end knowledge reviews,
  then finalize (`run_abort` with a reason), after reading the finish gates.
* `retry_node` — a failed node's setup/launch retried as a NEW ATTEMPT of the same node
  (`node_reset` from `eval` or a later stage), never a new node or run.
* `upload_per_query` — a local per-query `.npz`/JSON file sent to the run (the bounded body route).
* `campaign_supertask` — create (or reuse) a super-task and assign runs to it.
* `start_run` — the external agent creates its own run (doc 82 П3): the composable task through the
  same `/api/start/preflight` funnel the UI card uses, then `/api/start` with the validation token and
  a key derived from `key`, then the startup status and the new run's generation. The body is saved on
  the client before the POST (`client_requests.py::ClientStarts`), so a repeat resends it exactly.

Every write step derives its idempotency key / action id from the caller's `key`, so repeating the
same call after a lost response resolves each step to its original receipt instead of repeating it.
"""
from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from looplab.core.errors import ConfigRefusal

MAX_UPLOAD_FILE_BYTES = 24 * 1024 * 1024
_TERMINAL = {"succeeded", "noop", "failed", "rejected", "timed_out"}


def _run_path(run_id: str, suffix: str = "") -> str:
    if not run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
        raise ConfigRefusal("run_id must be one literal run identifier")
    return f"/api/runs/{quote(run_id, safe='')}" + suffix


def _ok(result: dict) -> bool:
    return result.get("status") == 200 and not result.get("code")


def _trim(result: dict) -> dict:
    body = result.get("body")
    out = {k: result.get(k) for k in ("status", "code", "outcome", "reason", "message")
           if result.get(k) is not None}
    if isinstance(body, dict):
        for key in ("ok", "replayed", "id", "status", "event_type", "error", "event_seq", "detail",
                    "amendment", "upload", "decision", "narrative"):
            if key in body:
                value = body[key]
                if key == "amendment" and isinstance(value, dict):
                    value = {k: value.get(k) for k in ("amendment_id", "version", "kind", "summary",
                                                       "author")}
                if key == "upload" and isinstance(value, dict):
                    value = {k: value.get(k) for k in ("upload_id", "test_id", "n_queries",
                                                       "consistency", "metrics")}
                out[key] = value
    elif body is not None:
        out["body"] = str(body)[:500]
    return out


class _Steps:
    def __init__(self):
        self.steps: list[dict] = []

    def add(self, name: str, result: dict, ok: Optional[bool] = None) -> bool:
        success = _ok(result) if ok is None else ok
        self.steps.append({"step": name, "ok": success, **_trim(result)})
        return success

    def done(self, *, message: str, **extra) -> dict:
        failed = next((s for s in self.steps if not s["ok"]), None)
        if failed is not None and failed.get("code") == "command_rejected":
            # A REJECTED command is its key's final outcome: the same key replays the rejection.
            message = (f"stopped at {failed['step']}: the command was rejected — read its error, "
                       "fix the cause and call again with a NEW key (completed steps under the old "
                       "key stay recorded)")
        elif failed is not None and isinstance(failed.get("detail"), str) and (
                "action_id was reused with different content" in failed["detail"]):
            message = (f"stopped at {failed['step']}: this key already accepted a different payload; "
                       "restore the EXACT original payload for completed steps, including notes and "
                       "reason. Only a rejected later step may be corrected in this same-key resume. "
                       "Read the accepted receipt before submitting another action")
        elif failed is not None:
            message = (f"stopped at {failed['step']}: read its receipt; repeat this call with the "
                       "SAME key to resume, preserving the EXACT payload of completed steps "
                       "(including notes and reason); only rejected steps may be corrected")
        return {"ok": failed is None, "stopped_at": failed["step"] if failed else None,
                "steps": self.steps, "message": message, **extra}


def _command(api, run_id: str, generation: str, event_type: str, data: dict, key: str, *,
             settle_seconds: float = 10.0) -> dict:
    """Submit one durable command and wait briefly for a terminal status (folded intents settle
    at once; an engine-acknowledged intent may still be `accepted` when this returns)."""
    result = api.request("POST", _run_path(run_id, "/commands"),
                         {"type": event_type, "expected_generation": generation, "data": data}, key)
    if not _ok(result):
        return result
    deadline = time.monotonic() + settle_seconds
    record = result.get("body") if isinstance(result.get("body"), dict) else {}
    while record.get("status") not in _TERMINAL and time.monotonic() < deadline:
        time.sleep(0.25)
        receipt = api.command_receipt(run_id, generation, idempotency_key=key)
        if _ok(receipt):
            record = (receipt["body"].get("command") or {})
    status = record.get("status")
    out = {"status": 200, "body": {"id": record.get("id"), "status": status,
                                   "event_type": event_type, "event_seq": record.get("event_seq"),
                                   "error": record.get("error") or record.get("error_code")}}
    if event_type == "run_abort" and record.get("attached") is True:
        out["body"]["attached"] = True
    if status in ("failed", "rejected", "timed_out"):
        out["code"] = f"command_{status}"
    return out


def _settled_inject_refusal(steps: "_Steps", record: dict, status: str) -> dict:
    """A same-key resume whose inject already ended rejected/failed/timed_out: stop with ITS error.
    The key cannot carry a second attempt — the same key and payload resolve to this record — so
    the agent fixes the cause and submits under a NEW key (or, for a retryable failure, retries the
    recorded command itself)."""
    error = record.get("error") or record.get("error_code")
    steps.steps.append({"step": "inject", "ok": False, "status": status, "replayed": True,
                        "code": f"command_{status}", "id": record.get("id"), "error": error})
    retryable = (status in ("failed", "timed_out") and isinstance(error, dict)
                 and error.get("retryable") is True)
    message = (f"this key's inject was already {status}; a command key is bound to its first "
               "outcome, so repeating this call with the SAME key replays it. ")
    message += (f"Its failure is retryable: POST /api/runs/<run>/commands/{record.get('id')}/retry "
                "retries that exact command." if retryable else
                "Read its error, fix the cause (e.g. merge the base and resolve the named paths), "
                "then call again with a NEW key.")
    return {"ok": False, "stopped_at": "inject", "steps": steps.steps, "message": message}


def _preview_summary(result: dict) -> dict:
    """The preview receipt an agent reads: WHAT the submission becomes, never the file bodies
    (`include_files=false`), plus the warnings and the conflict paths a refusal names."""
    body = result.get("body") if isinstance(result.get("body"), dict) else {}
    out = {k: result.get(k) for k in ("status", "code", "outcome", "reason", "message")
           if result.get(k) is not None}
    if _ok(result):
        out.update(changed=[r.get("path") for r in (body.get("changed") or [])][:100],
                   deleted=list(body.get("deleted") or [])[:100],
                   **{k: body[k] for k in ("stale_base", "warnings", "inherited_outside_surface",
                                           "binary_files", "foreign", "base_digest")
                      if body.get(k)})
    elif isinstance(body.get("detail"), (dict, str)):
        out["detail"] = body["detail"]
    return out


def submit_experiment(api, run_id: str, expected_generation: str, *, key: str, idea: dict,
                      files: Optional[dict] = None, code: Optional[str] = None,
                      deleted: Optional[list] = None, parent_id: Optional[int] = None,
                      research_question: Optional[dict] = None,
                      experiment: Optional[dict] = None, experiment_reason: str = "",
                      memo: Optional[dict] = None, decisions: Optional[dict] = None,
                      dry_run: bool = False, code_from: Optional[dict] = None,
                      parent_ids: Optional[list] = None,
                      parent_generations: Optional[dict] = None,
                      node_kind: Optional[str] = None, uses: Optional[list[int]] = None,
                      pre_stages: Optional[list[dict]] = None, job_role: Optional[str] = None,
                      expected_evaluator_digest: Optional[str] = None) -> dict:
    """`code_from` (doc 79 §4) is the run-worktree / patch / foreign-branch alternative to
    `files`/`code`/`deleted` — exactly one of the two. It is PREVIEWED through the same route the
    intake converts it with (`POST .../code/overlay`, paths and sizes only) BEFORE anything is
    written, so a surface refusal or a merge conflict stops the call with nothing registered, and a
    dry run reports the paths the candidate would change. `parent_ids` names several parents — a
    worktree that ran `git merge nodes/n<id>` lists every node it combined — and is exclusive with
    `parent_id`."""
    # The ONE code_from vocabulary the intake and the preview also read (UI-free; deferred, as
    # every harness->serve edge is: `tests/test_package_layering.py::DEFERRED`).
    from looplab.serve.protocol import code_from_shape_error, normalize_code_from
    steps = _Steps()
    if not isinstance(idea, dict) or not isinstance(idea.get("operator"), str):
        raise ConfigRefusal("idea must be an object with an operator")
    idea = dict(idea)
    if not key or len(key) > 120:
        raise ConfigRefusal("key must be a stable non-empty string of at most 120 characters")
    if parent_id is not None and parent_ids is not None:
        raise ConfigRefusal("give parent_id or parent_ids, not both")
    if node_kind not in (None, "artifact"):
        raise ConfigRefusal("node_kind must be artifact or omitted")
    from looplab.core.execution_scope import JOB_ROLES
    if job_role is not None and job_role not in JOB_ROLES:
        raise ConfigRefusal(f"job_role must be one of {', '.join(JOB_ROLES)}")
    from looplab.core.evaluator_identity import (
        evaluator_mismatch_detail, normalize_expected_evaluator_digest,
    )
    try:
        expected_evaluator_digest = normalize_expected_evaluator_digest(expected_evaluator_digest)
    except ValueError as exc:
        raise ConfigRefusal(str(exc)) from None
    idea = dict(idea)
    progress = api.run_progress(run_id, expected_generation)
    if not steps.add("read_progress", progress):
        return steps.done(message="")
    body = progress["body"]
    current_evaluator_digest = body.get("current_evaluator_digest")
    evaluator_binding = "pinned" if expected_evaluator_digest is not None else "unpinned_legacy"
    prior_inject = (
        None if dry_run else api.command_receipt(run_id, expected_generation, idempotency_key=f"{key}:inject")
    )
    prior_record = (prior_inject.get("body") or {}).get("command") if prior_inject and _ok(prior_inject) else None
    prior_status = prior_record.get("status") if isinstance(prior_record, dict) else None
    if expected_evaluator_digest is not None:
        replaying_accepted_inject = (
            isinstance(prior_record, dict)
            and prior_status not in (None, "rejected", "failed", "timed_out")
        )
        if not replaying_accepted_inject:
            eval_mismatch = evaluator_mismatch_detail(expected_evaluator_digest, current_evaluator_digest)
            if eval_mismatch is not None:
                steps.steps.append({"step": "check_evaluator_digest", "ok": False, **eval_mismatch})
                return steps.done(message=eval_mismatch["message"], dry_run=dry_run)
    required = dict(body.get("candidate_decisions_per_idea") or {})
    if node_kind == "artifact":
        required.pop("novelty", None)
    requirements = body.get("candidate_requirements") or {}
    blockers = body.get("candidate_blockers_if_expanding") or []
    missing = []
    if requirements.get("effective_concepts") and not idea.get("concepts"):
        missing.append("idea.concepts (this run requires concept tags on every candidate)")
    if requirements.get("hypothesis_statement") and not idea.get("hypothesis"):
        missing.append("idea.hypothesis (this run requires a hypothesis statement)")
    decisions = dict(decisions or {})
    for phase in required:
        if phase not in decisions:
            missing.append(f"decisions[{phase!r}] = {{reason, alternatives?}} (required review)")
    if code_from is not None:
        if files or code or deleted:
            missing.append("code_from OR files/code/deleted, not both")
        elif code_from_shape_error(code_from):
            missing.append(code_from_shape_error(code_from))
        else:
            code_from = normalize_code_from(code_from)
    elif not (files or code or deleted or pre_stages):
        missing.append("code_from, or files or code (an external run evaluates ready-made "
                       "candidates; code_from={'worktree': name} is the default path)")
    if pre_stages is not None and (not isinstance(pre_stages, list) or not pre_stages):
        missing.append("pre_stages must be a non-empty list of preceding stage objects")
    if research_question is not None:
        if not isinstance(research_question, dict) or not research_question.get("id"):
            missing.append("research_question.id")
        else:
            idea.setdefault("parent_card_id", research_question["id"])
    question_card_id = experiment.get("question_card_id") if isinstance(experiment, dict) else None
    if question_card_id:
        idea.setdefault("parent_card_id", question_card_id)
        if idea["parent_card_id"] != question_card_id:
            missing.append("idea.parent_card_id must match experiment.question_card_id")
    file_question = isinstance(research_question, dict) and bool(research_question.get("statement"))
    question_first = file_question and question_card_id == research_question.get("id")
    question_step = ["add research question"] if file_question else []
    plan = (question_step if question_first else []) + (["register experiment"] if experiment else []) + \
        ([] if question_first else question_step) + \
        (["publish research memo"] if memo else []) + \
        [f"decision {p}" for p in decisions] + ["inject_node"]
    if pre_stages:
        plan.append("preceding stages: " + " -> ".join(
            str(stage.get("name") or "?") if isinstance(stage, dict) else "?"
            for stage in pre_stages) + " -> operator score")
    if code_from is not None and not missing:
        # A same-key RESUME whose inject already landed must replay it, not re-judge a worktree
        # the agent has edited since (or a base that has moved): the preview is skipped then.
        record = prior_record
        status = prior_status
        if status in ("rejected", "failed", "timed_out"):
            # Historical incident details omitted.
            return _settled_inject_refusal(steps, record, status)
        if isinstance(record, dict):
            steps.steps.append({"step": "preview_code", "ok": True,
                                "status": "skipped: this key's inject was already submitted"})
        else:
            # Before ANY write: the conversion the intake will apply, on the same route and rules.
            # A preview writes nothing the caller owns: `read_only` keeps a 5xx an unavailable
            # read, never an unknown WRITE outcome to recover (`mcp_server.py::HarnessAPI._result`).
            preview = api.request("POST", _run_path(run_id, "/code/overlay"), {
                **code_from, "expected_generation": expected_generation, "include_files": False},
                read_only=True)
            ok = _ok(preview)
            steps.steps.append({"step": "preview_code", "ok": ok, **_preview_summary(preview)})
            if not ok:
                return steps.done(message="")
    if missing or dry_run:
        steps.steps.append({"step": "validate", "ok": not missing, "missing": missing,
                            "blockers": blockers, "plan": plan,
                            "evaluator_binding": evaluator_binding,
                            "current_evaluator_digest": current_evaluator_digest})
        return steps.done(message=("dry run: nothing was written" if dry_run and not missing
                                   else "nothing was written"), dry_run=dry_run)
    def add_question():
        result = _command(api, run_id, expected_generation, "hypothesis_added", {
            "id": research_question["id"], "statement": research_question["statement"],
            "source": "external_agent",
            **({"concepts": research_question["concepts"]} if research_question.get("concepts") else {}),
        }, f"{key}:question")
        return steps.add("add_research_question", result)

    if question_first and not add_question():
        return steps.done(message="")
    if experiment is not None:
        result = api.request("POST", _run_path(run_id, "/protocol/amendments"), {
            "expected_generation": expected_generation, "action_id": f"{key}:experiment",
            "kind": "experiment", "experiment": experiment,
            "reason": experiment_reason or "pre-registered with the experiment's first candidate"})
        # Historical incident details omitted.
        body = result.get("body") if isinstance(result.get("body"), dict) else {}
        detail = body.get("detail") if isinstance(body.get("detail"), dict) else {}
        registered = (result.get("status") == 409 and detail.get("code") == "experiment_exists"
                      and detail.get("same_declaration") is True)
        if not steps.add("register_experiment", result, ok=_ok(result) or registered):
            return steps.done(message="")
    if file_question and not question_first and not add_question():
        return steps.done(message="")
    if memo is not None:
        result = _command(api, run_id, expected_generation, "research_completed", {"memo": memo},
                          f"{key}:memo")
        if not steps.add("publish_memo", result):
            return steps.done(message="")
    for phase, spec in decisions.items():
        spec = spec if isinstance(spec, dict) else {"reason": str(spec)}
        result = api.request("POST", _run_path(run_id, "/harness-decisions"), {
            "expected_generation": expected_generation, "action_id": f"{key}:decision:{phase}",
            "phase_id": phase, "idea": idea, "decision": "submit",
            "alternatives": spec.get("alternatives") or [],
            **{field: spec[field] for field in ("prior_node_ids", "alternatives_summary", "information_gain", "not_applicable_reason") if spec.get(field)},
            **({"implementations": spec["implementations"],
                "selected_index": spec.get("selected_index", 0)} if spec.get("implementations") else {}),
            "reason": spec.get("reason") or "reviewed before submission"})
        if not steps.add(f"decision:{phase}", result):
            return steps.done(message="")
    data: dict[str, Any] = {"idea": idea}
    for name, value in (("files", files), ("code", code), ("deleted", deleted),
                        ("parent_id", parent_id), ("parent_ids", parent_ids),
                        ("parent_generations", parent_generations), ("code_from", code_from),
                        ("node_kind", node_kind), ("uses", uses), ("pre_stages", pre_stages),
                        ("job_role", job_role),
                        ("expected_evaluator_digest", expected_evaluator_digest)):
        if value is not None:
            data[name] = value
    result = _command(api, run_id, expected_generation, "inject_node", data, f"{key}:inject",
                      settle_seconds=5.0)
    steps.add("inject", result)
    return steps.done(message=("submitted: an inject receipt proves admission, not training; "
                               "read result_notices after the node is terminal"))


_OVERVIEW_KEYS = ("summary", "objective", "recommendation", "key_findings",
                  "evidence", "limitations", "next_steps")


def _normalize_final_report(report: dict) -> dict:
    """Backfill `campaign_overview` from top-level fields (and vice versa) without caller duplication."""
    if not isinstance(report, dict):
        return report
    out = dict(report)
    existing = out.get("campaign_overview")
    overview = dict(existing) if isinstance(existing, dict) else {}
    changed = False
    for field in _OVERVIEW_KEYS:
        if field in out and field not in overview:
            overview[field] = out[field]
            changed = True
        elif field in overview and field not in out:
            out[field] = overview[field]
            changed = True
    if overview and ("campaign_overview" not in out or changed):
        out["campaign_overview"] = overview
    return out


def finish_run(api, run_id: str, expected_generation: str, *, key: str,
               report: Optional[dict] = None, reviews: Optional[list] = None,
               reason: str = "campaign complete", dry_run: bool = False) -> dict:
    steps = _Steps()
    progress = api.run_progress(run_id, expected_generation)
    if not steps.add("read_progress", progress):
        return steps.done(message="")
    body = progress["body"]
    gates = {k: body.get(k) for k in ("finish_report_due", "finish_pending_nodes",
                                      "finish_reviews_due", "finish_blockers", "next_step")
             if k in body}
    normalized_report = _normalize_final_report(report) if isinstance(report, dict) else report
    if dry_run:
        steps.steps.append({"step": "validate", "ok": True, "gates": gates,
                            "plan": (["report"] if normalized_report else []) +
                                    [f"review {r.get('phase_id')}" for r in reviews or []] + ["finalize"]})
        return steps.done(message="dry run: nothing was written", dry_run=True)
    if normalized_report is not None:
        result = _command(api, run_id, expected_generation, "report_generated",
                          {"content": normalized_report}, f"{key}:report")
        if not steps.add("final_report", result):
            return steps.done(message="")
    for review in reviews or []:
        result = api.request("POST", _run_path(run_id, "/harness-reviews"), {
            "expected_generation": expected_generation,
            "action_id": f"{key}:review:{review.get('phase_id')}", **review})
        if not steps.add(f"review:{review.get('phase_id')}", result):
            return steps.done(message="")
    result = _command(api, run_id, expected_generation, "run_abort", {"reason": reason},
                      f"{key}:finalize", settle_seconds=5.0)
    steps.add("finalize", result)
    receipt = result.get("body") or {}
    if _ok(result) and receipt.get("status") == "succeeded":
        if receipt.get("attached"):
            return steps.done(message="a prior finalization settled", gates=gates,
                              completed_clean=False)
        return steps.done(message="run finalized cleanly", gates=gates,
                          completed_clean=True, finalized_reason=reason)
    return steps.done(message="finalize submitted; see the command receipt for its outcome",
                      gates=gates, completed_clean=False)


def stop_node(api, run_id: str, expected_generation: str, *, node_id: int, key: str,
              reason: str, generation: Optional[int] = None) -> dict:
    """Abort one exact active attempt; pause remains a separate new-work boundary."""
    steps = _Steps()
    # A reconnect's key names the ORIGINAL abort, even if another operator has since
    # retried the node. Resolve it before reading the current (possibly newer) attempt.
    inferred = generation is None
    step_key = (f"{key}:abort:{node_id}" if inferred
                else f"{key}:abort:{node_id}:{generation}")
    if inferred:
        prior = api.command_receipt(run_id, expected_generation, idempotency_key=step_key)
        record = (prior.get("body") or {}).get("command") if _ok(prior) else None
        if isinstance(record, dict) and record.get("id"):
            status = record.get("status")
            out = {"status": 200, "body": {
                "id": record["id"], "status": status, "event_type": "node_abort",
                "event_seq": record.get("event_seq"), "replayed": True,
                "error": record.get("error") or record.get("error_code")}}
            if status in ("failed", "rejected", "timed_out"):
                out["code"] = f"command_{status}"
            steps.add("abort", out)
            return steps.done(
                message=f"node {node_id}: this key's original abort was already submitted",
                stop_kind="active_evaluator_abort", node_id=int(node_id),
                checkpoint={"status": "not_collected",
                            "reason": "abort does not prove a checkpoint or save-on-stop; unsaved steps are not claimed"})
        if prior.get("status") != 404:
            steps.add("read_abort_receipt", prior, ok=False)
            return steps.done(message="")
    if generation is None:
        node = api.request("GET", _run_path(
            run_id, f"/nodes/{int(node_id)}?expected_generation={expected_generation}"))
        if not steps.add("read_node", node):
            return steps.done(message="")
        generation = (node.get("body") or {}).get("attempt")
        if node.get("truncated") or type(generation) is not int or generation < 0:
            steps.steps.append({"step": "exact_attempt", "ok": False,
                                "message": "complete node attempt unavailable; pass generation= explicitly"})
            return steps.done(message="")
    result = _command(api, run_id, expected_generation, "node_abort", {
        "node_id": int(node_id), "generation": int(generation), "reason": reason},
        step_key, settle_seconds=5.0)
    if not steps.add("abort", result):
        return steps.done(message="")
    observed = api.request("GET", _run_path(
        run_id, f"/nodes/{int(node_id)}?expected_generation={expected_generation}"))
    steps.add("observed_node", observed)
    progress = api.run_progress(run_id, expected_generation)
    steps.add("observed_progress", progress)
    gpu = api.request("GET", "/api/gpu-queue")
    steps.add("observed_gpu_queue", gpu)
    execution = (progress.get("body") or {}).get("execution") or {}
    return steps.done(
        message="abort admitted for the exact attempt; engine/GPU and checkpoint are separate observations",
        stop_kind="active_evaluator_abort", node_id=int(node_id), generation=int(generation),
        node_status=(observed.get("body") or {}).get("status"),
        engine_running=execution.get("engine_running"),
        gpu_queue=gpu.get("body"),
        checkpoint={"status": "not_collected",
                    "reason": "abort does not prove a checkpoint or save-on-stop; unsaved steps are not claimed"})


def retry_node(api, run_id: str, expected_generation: str, *, node_id: int, key: str,
               from_stage: str = "eval", generation: Optional[int] = None,
               resume_inputs: Optional[list[dict]] = None) -> dict:
    """Retry a node's setup/launch as a new ATTEMPT of the same node. The engine keeps the earlier
    attempt's terminal row and archives its stage logs (`attempt_logs/node_<id>/`, doc 78)."""
    steps = _Steps()
    # The step key must not depend on what THIS call reads: the attempt counter moves the moment
    # the reset lands, so a key derived from it made a repeat after a lost response either refuse
    # (`node_terminal`, the node is now pending) or reset the node a SECOND time under a new key.
    # An explicit `generation=` keys as before; an inferred one keys on (key, node) alone and the
    # original receipt is looked up FIRST, so the repeat replays it instead of reading the node.
    inferred = generation is None
    step_key = (f"{key}:reset:{node_id}" if inferred
                else f"{key}:reset:{node_id}:{generation}")
    if inferred:
        prior = api.command_receipt(run_id, expected_generation, idempotency_key=step_key)
        record = (prior.get("body") or {}).get("command") if _ok(prior) else None
        if isinstance(record, dict) and record.get("id"):
            status = record.get("status")
            out = {"status": 200, "body": {"id": record.get("id"), "status": status,
                                           "event_type": "node_reset",
                                           "event_seq": record.get("event_seq"), "replayed": True,
                                           "error": record.get("error") or record.get("error_code")}}
            if status in ("failed", "rejected", "timed_out"):
                out["code"] = f"command_{status}"
            steps.add("reset", out)
            return steps.done(message=f"node {node_id}: this key's reset was already submitted")
    if generation is None:
        node = api.request("GET", _run_path(
            run_id, f"/nodes/{int(node_id)}?expected_generation={expected_generation}"))
        if node.get("truncated"):
            steps.steps.append({"step": "read_node", "ok": False, **_trim(node),
                                "message": "node detail too large; pass generation= explicitly"})
            return steps.done(message="")
        if not steps.add("read_node", node):
            return steps.done(message="")
        generation = node["body"].get("attempt", 0)
        status = node["body"].get("status")
        if status not in ("failed", "evaluated"):
            steps.steps.append({"step": "node_terminal", "ok": False,
                                "message": f"node {node_id} is {status!r}; retry a terminal node"})
            return steps.done(message="")
    if resume_inputs is not None:
        from looplab.core.retry_inputs import normalize_resume_inputs
        try:
            resume_inputs = normalize_resume_inputs(resume_inputs)
        except ValueError as exc:
            raise ConfigRefusal(str(exc)) from None
    reset_payload: dict[str, Any] = {
        "node_id": int(node_id), "generation": int(generation), "from_stage": from_stage,
    }
    if resume_inputs:
        reset_payload["resume_inputs"] = resume_inputs
    result = _command(api, run_id, expected_generation, "node_reset", reset_payload,
        step_key, settle_seconds=5.0)
    steps.add("reset", result)
    return steps.done(message=(f"node {node_id} queued for attempt {int(generation) + 1}; "
                               "earlier attempts stay in the event log and the attempt_logs/ archive"))


def _per_query_preflight(api, run_id: str, metadata: dict) -> dict:
    checked = api.request("POST", _run_path(run_id, "/per-query/preflight"), metadata, read_only=True)
    if not _ok(checked):
        return {**checked, "step": "metadata_preflight"}
    body = checked.get("body")
    # A transport may return HTTP 200 with an incomplete body. Never turn that into an unfenced
    # binary upload (or call it a successful dry run). Old servers must be upgraded explicitly.
    valid = isinstance(body, dict) and not checked.get("truncated")
    if valid:
        attempt = body.get("expected_attempt")
        valid = (type(body.get("v")) is int and body["v"] == 1 and body.get("ok") is True
                 and body.get("metadata_only") is True
                 and isinstance(body.get("run_uid"), str) and bool(body["run_uid"])
                 and body.get("generation") == metadata["expected_generation"].lower()
                 and body.get("payload_validation") == "not_checked")
        if body.get("mode") == "new_upload":
            valid = (valid and body.get("metadata_validation") == "checked"
                     and type(attempt) is int and attempt >= 0
                     and type(body.get("node_id")) is int and body["node_id"] == metadata["node_id"]
                     and type(body.get("node_terminal_seq")) is int
                     and body["node_terminal_seq"] > 0)
        elif body.get("mode") == "exact_replay_only":
            valid = (valid and body.get("metadata_validation") == "prior_receipt_only"
                     and isinstance(body.get("upload_id"), str) and bool(body["upload_id"])
                     and (attempt is None or (type(attempt) is int and attempt >= 0)))
        else:
            valid = False
    if not valid:
        return {"status": 503, "code": "metadata_preflight_incomplete", "step": "metadata_preflight",
                "message": "metadata preflight did not return a complete supported receipt"}
    return checked


def upload_per_query(api, run_id: str, expected_generation: str, *, node_id: int, path: str,
                     metrics: dict, action_id: str, test_label: Optional[str] = None,
                     experiment_id: Optional[str] = None, arm: Optional[str] = None,
                     query_key: str = "keys", cluster_key: Optional[str] = "users",
                     measured_check: Optional[dict] = None, dry_run: bool = False) -> dict:
    source = Path(path).expanduser() if path else None
    fmt = "json" if source is not None and source.suffix.lower() == ".json" else "npz"
    metadata = {"expected_generation": expected_generation, "action_id": action_id,
                "node_id": node_id, "format": fmt, "metrics": metrics,
                "query_key": query_key, "cluster_key": cluster_key,
                **{k: v for k, v in (("test_label", test_label), ("experiment_id", experiment_id),
                                     ("arm", arm), ("measured_check", measured_check)) if v is not None}}
    if dry_run:
        return _per_query_preflight(api, run_id, metadata)
    if source is None or not source.is_file():
        # RESUME (doc 81 §8 leftover): the file is gone or was never passed again, but this client
        # spooled the exact request under (run_id, action_id) — resend that.
        resumed = api.resume_upload(_run_path(run_id, "/per-query"), run_id, action_id)
        if resumed is not None:
            return resumed
        raise ConfigRefusal("path must be a readable local file (and no spooled upload is pending "
                         "for this action_id)")
    checked = _per_query_preflight(api, run_id, metadata)
    if not _ok(checked):
        return {**checked, "step": "metadata_preflight"}
    attempt = (checked.get("body") or {}).get("expected_attempt")
    if attempt is not None:
        metadata["expected_attempt"] = attempt
    size = source.stat().st_size
    if size > MAX_UPLOAD_FILE_BYTES:
        raise ConfigRefusal(f"per-query files are at most {MAX_UPLOAD_FILE_BYTES} bytes")
    body = {**metadata, "content_b64": base64.b64encode(source.read_bytes()).decode("ascii")}
    return api.post_large(_run_path(run_id, "/per-query"), body, spool=(run_id, action_id),
                          source=str(source))


def resume_per_query_upload(api, run_id: str, action_id: str) -> dict:
    resumed = api.resume_upload(_run_path(run_id, "/per-query"), run_id, action_id)
    if resumed is None:
        entry = api.uploads.entry(run_id, action_id) if api.uploads is not None else None
        return {"ok": False, "code": "no_pending_upload",
                "message": ("this upload was already answered (status "
                            f"{entry.get('http_status')}); read the run's per-query view"
                            if entry and entry.get("status") == "settled" else
                            "no spooled body for this run_id/action_id on this client")}
    return resumed


def campaign_supertask(api, name: str, run_ids: list, supertask_id: Optional[str] = None) -> dict:
    """Create (or reuse) a super-task and put each run in it, CAS-fenced on the Runs list."""
    steps = _Steps()
    if supertask_id is None:
        listing = api.request("GET", "/api/supertasks")
        if not steps.add("list_supertasks", listing):
            return steps.done(message="")
        existing = next((s for s in listing["body"].get("supertasks", [])
                         if s.get("name") == name), None)
        if existing is None:
            created = api.request("POST", "/api/supertasks", {"name": name})
            if not steps.add("create_supertask", created):
                return steps.done(message="")
            supertask_id = created["body"]["id"]
        else:
            supertask_id = existing["id"]
    runs = api.request("GET", "/api/runs")
    if runs.get("truncated"):
        return {"ok": False, "steps": steps.steps, "message": "the Runs list is too large for one read"}
    if not steps.add("list_runs", runs):
        return steps.done(message="")
    rows = runs["body"].get("runs", []) if isinstance(runs["body"], dict) else runs["body"]
    by_id = {row.get("run_id"): row for row in rows if isinstance(row, dict)}
    for rid in run_ids:
        row = by_id.get(rid)
        if row is None:
            steps.steps.append({"step": f"assign:{rid}", "ok": False, "message": "no such run"})
            return steps.done(message="")
        if row.get("supertask_id") == supertask_id:
            steps.steps.append({"step": f"assign:{rid}", "ok": True, "status": "already assigned"})
            continue
        result = api.request("POST", _run_path(rid, "/supertask"), {
            "supertask_id": supertask_id, "expected_supertask_id": row.get("supertask_id"),
            "expected_generation": row.get("generation")})
        if not steps.add(f"assign:{rid}", result):
            return steps.done(message="")
    return steps.done(message=f"runs grouped under super-task {supertask_id}",
                      supertask_id=supertask_id)


def _load_tabular_rows(path: Optional[str], rows: Optional[list[dict]]) -> list[dict]:
    import csv
    import json

    if rows is not None:
        if not isinstance(rows, list) or not rows or any(not isinstance(r, dict) for r in rows):
            raise ConfigRefusal("rows must be a non-empty list of row objects")
        return [dict(r) for r in rows]
    if not path:
        raise ConfigRefusal("upload_per_query_slices requires either `path` or `rows`")
    source = Path(path).expanduser()
    if not source.is_file():
        raise ConfigRefusal("path must be a readable local CSV, JSONL or JSON file")
    if source.stat().st_size > MAX_UPLOAD_FILE_BYTES:
        raise ConfigRefusal(f"per-query files are at most {MAX_UPLOAD_FILE_BYTES} bytes")
    text = source.read_text(encoding="utf-8-sig")
    suffix = source.suffix.lower()
    if suffix == ".csv" or suffix == ".tsv":
        delim = "\t" if suffix == ".tsv" else ","
        parsed = [dict(r) for r in csv.DictReader(text.splitlines(), delimiter=delim)]
    elif suffix == ".jsonl":
        parsed = [json.loads(line) for line in text.splitlines() if line.strip()]
    else:
        raw = json.loads(text)
        parsed = list(raw["rows"]) if isinstance(raw, dict) and isinstance(raw.get("rows"), list) else raw
    if not isinstance(parsed, list) or not parsed or any(not isinstance(r, dict) for r in parsed):
        raise ConfigRefusal("table must contain at least one row object")
    return parsed


def upload_per_query_slices(
    api,
    run_id: str,
    expected_generation: str,
    *,
    node_id: int,
    action_id: str,
    metrics: dict,
    path: Optional[str] = None,
    rows: Optional[list[dict]] = None,
    query_key: str = "id",
    cluster_key: Optional[str] = None,
    slice_key: str = "family",
    include_all: bool = True,
    experiment_id: Optional[str] = None,
    arm: Optional[str] = None,
    measured_check: Optional[dict] = None,
    dry_run: bool = False,
) -> dict:
    """Upload `all` plus every distinct `row[slice_key]` cohort from ONE table in a single call."""
    import json
    import tempfile

    if not isinstance(metrics, dict) or not metrics:
        raise ConfigRefusal("metrics must be a non-empty mapping of metric_name -> direction/spec")
    records = _load_tabular_rows(path, rows)
    buckets: dict[str, list[dict]] = {}
    if include_all:
        buckets["all"] = records
    if slice_key:
        for row in records:
            val = row.get(slice_key)
            if val is not None and str(val).strip():
                label = str(val).strip()
                if label != "all":
                    buckets.setdefault(label, []).append(row)
    if not buckets:
        buckets["all"] = records

    steps = _Steps()
    uploaded: list[str] = []
    with tempfile.TemporaryDirectory(prefix="looplab-pq-slices-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for cohort, subset in buckets.items():
            payload_obj: dict[str, Any] = {
                query_key: [str(r[query_key]) for r in subset],
            }
            if cluster_key:
                payload_obj[cluster_key] = [str(r[cluster_key]) for r in subset]
            for m_name in metrics:
                payload_obj[m_name] = [float(r[m_name]) for r in subset]
            slice_file = tmp_root / f"slice_{len(uploaded)}.json"
            slice_file.write_text(json.dumps(payload_obj, ensure_ascii=False), encoding="utf-8")
            sub_action = f"{action_id}:{cohort}"
            res = upload_per_query(
                api,
                run_id,
                expected_generation,
                node_id=node_id,
                path=str(slice_file),
                metrics=metrics,
                action_id=sub_action,
                test_label=cohort,
                experiment_id=experiment_id,
                arm=arm,
                query_key=query_key,
                cluster_key=cluster_key,
                measured_check=measured_check,
                dry_run=dry_run,
            )
            if not steps.add(f"upload:{cohort}", res):
                return steps.done(message="", uploaded_slices=uploaded)
            uploaded.append(cohort)
    return steps.done(
        message=(f"dry run validated {len(uploaded)} slice(s)"
                 if dry_run else f"uploaded {len(uploaded)} per-query slice(s): {', '.join(uploaded)}"),
        dry_run=dry_run,
        uploaded_slices=uploaded,
    )


def submit_eval_arms(
    api,
    run_id: str,
    expected_generation: str,
    *,
    key: str,
    arms: list[dict],
    experiment: Optional[dict] = None,
    experiment_reason: str = "",
    decisions: Optional[dict] = None,
    dry_run: bool = False,
) -> dict:
    """Submit multiple ready-made evaluation arms in one idempotent call without a dummy `train` stage."""
    if not isinstance(arms, list) or not arms:
        raise ConfigRefusal("arms must be a non-empty list of {arm, files?, code_from?, idea?} objects")
    steps = _Steps()
    submitted: list[dict] = []
    for idx, spec in enumerate(arms):
        if not isinstance(spec, dict) or not isinstance(spec.get("arm"), str) or not spec["arm"].strip():
            raise ConfigRefusal(f"arms[{idx}] must include a non-empty string `arm` name")
        arm_name = spec["arm"].strip()
        idea = dict(spec.get("idea") or {})
        idea.setdefault("operator", "draft")
        idea.setdefault("rationale", f"Evaluate pre-registered arm {arm_name!r}")
        params = dict(idea.get("params") or {})
        if experiment and isinstance(experiment.get("experiment_id"), str):
            params.setdefault("experiment_id", experiment["experiment_id"])
        params.setdefault("arm", arm_name)
        idea["params"] = params
        res = submit_experiment(
            api,
            run_id,
            expected_generation,
            key=f"{key}:arm:{arm_name}",
            idea=idea,
            files=spec.get("files"),
            code=spec.get("code"),
            deleted=spec.get("deleted"),
            code_from=spec.get("code_from"),
            parent_id=spec.get("parent_id"),
            job_role=spec.get("job_role", "score"),
            experiment=experiment if idx == 0 else None,
            experiment_reason=experiment_reason if idx == 0 else "",
            decisions=decisions,
            dry_run=dry_run,
        )
        ok = bool(res.get("ok"))
        steps.steps.append({"step": f"arm:{arm_name}", "ok": ok, "result": res})
        if not ok:
            return steps.done(message="", submitted_arms=submitted)
        submitted.append({"arm": arm_name, "steps": res.get("steps", [])})
    return steps.done(
        message=(f"dry run validated {len(submitted)} evaluation arm(s)"
                 if dry_run else f"submitted {len(submitted)} evaluation arm(s)"),
        dry_run=dry_run,
        submitted_arms=submitted,
    )


finalize_campaign = finish_run

__all__ = ["campaign_supertask", "finalize_campaign", "finish_run", "resume_per_query_upload",
           "retry_node", "submit_eval_arms", "submit_experiment", "upload_per_query",
           "upload_per_query_slices"]


# The startup statuses `serve/start_record.py::start_public` reports while an engine is coming up.
_START_PENDING = {"preparing", "accepted", "executing"}


def _start_run_id(task: dict, key: str) -> str:
    """A run name that is a pure function of the task's goal and the caller's key, so the same
    `start_run` repeated after a lost response names the same run (and the server's keyed replay
    answers it) while a new key never collides with an old run."""
    import hashlib
    from looplab.core.run_proposal import slug_run_id
    stem = slug_run_id(task.get("goal") or task.get("competition") or task.get("kaggle") or "run")
    return f"{(stem or 'run')[:30].rstrip('-')}-{hashlib.sha256(key.encode()).hexdigest()[:8]}"


def _refusal_fields(result: dict) -> dict:
    """A 4xx launch refusal's `code`/`message`/`field_errors`, so the agent can fix and repeat."""
    body = result.get("body")
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        out = {k: detail[k] for k in ("code", "message", "field_errors", "remediation")
               if k in detail}
    else:
        out = {"message": str(detail)[:500]} if detail else {}
    out.setdefault("message", "")
    return out


def start_run(api, *, task: dict, key: str, run_id: Optional[str] = None,
              settings: Optional[dict] = None, dry_run: bool = False,
              wait_seconds: float = 60.0, allow_run_id_normalization: bool = False) -> dict:
    """Create an EXTERNAL run from a composable task and wait until its engine has started.

    `external_harness=true` is always set; the launch point then fills `backend=toy` and the
    `agent-minimal` profile when `settings` names neither (`core/config.py::external_launch_defaults`).
    A refused task comes back with the funnel's `field_errors`: fix them and call again with the same
    key — nothing was started. After a lost response, the same key resends the SAVED body; a new
    task needs a new key. Explicit IDs must already be canonical unless
    `allow_run_id_normalization=True` is set; the receipt then reports both spellings."""
    from looplab.core.run_proposal import RunProposal, slug_run_id
    from looplab.events.eventstore import InterprocessLockContended
    from looplab.harness.client_requests import ClientRequestRefused

    steps = _Steps()
    if not isinstance(task, dict) or not task:
        raise ConfigRefusal("task must be a composable task object: goal + direction + the fields "
                            "you have (repo / dataset / cmd / kaggle); no `kind`")
    if (not isinstance(key, str) or not key or len(key) > 190
            or any(ord(c) < 32 or ord(c) > 126 for c in key)):
        raise ConfigRefusal("key must be printable ASCII of 1-190 characters")
    if run_id is not None and not isinstance(run_id, str):
        raise ConfigRefusal("run_id must be a string")
    if settings is not None and not isinstance(settings, dict):
        raise ConfigRefusal("settings must be an object of Settings fields")

    def identity_refusal(code, requested, normalized):
        message = ("pass the normalized run_id or explicitly allow normalization"
                   if code == "requested_run_id_mismatch" else
                   "the saved launch identity differs; use the original run ID and key "
                   "or choose a different normalized run ID")
        steps.steps.append({"step": "validate_run_id", "ok": False, "code": code,
                            "outcome": "not_sent", "message": message})
        return steps.done(message=message, code=code, requested_run_id=requested,
                          run_id=normalized, outcome="not_sent")

    name = _start_run_id(task, key) if run_id is None else slug_run_id(run_id).rstrip("-")
    if run_id is not None and (not name or (
            name != run_id and allow_run_id_normalization is not True)):
        return identity_refusal("requested_run_id_mismatch", run_id, name)

    start_key = f"{key}:start"
    reach = api.ensure_reachable() if callable(getattr(api, "ensure_reachable", None)) else None
    if reach is not None and not reach.get("ok"):
        steps.steps.append({"step": "server", "ok": False, **reach})
        return steps.done(message="")
    store = getattr(api, "starts", None)
    identity = {}

    def done(*, message, **extra):
        warnings = extra.pop("warnings", None) or []
        if identity:
            warnings = [*warnings, "the requested run_id was normalized"]
            extra.update(identity)
        if warnings or extra.get("dry_run"):
            extra["warnings"] = warnings
        return steps.done(message=message, **extra)

    try:
        body = store.saved(start_key) if store is not None else None
        if body is not None and (not isinstance(body.get("run_id"), str) or not body["run_id"]):
            raise ValueError("saved launch body lacks a valid run_id")
        name = body["run_id"] if body is not None and run_id is None else name
        # A separate key namespace binds each normalized name to its original spelling.
        # ClientStarts.save serializes competing claims and refuses unequal records.
        identity_key = f"run-id:{name}"
        claim = store.saved(identity_key) if store is not None else None
        if claim is not None and not isinstance(claim.get("requested_run_id"), str):
            raise ValueError("saved launch identity claim is malformed")
        original = claim["requested_run_id"] if claim is not None else name
        requested = run_id if run_id is not None else (original if body is not None else name)
        if ((body is not None and body["run_id"] != name)
                or (requested != original and (claim is not None or body is not None))):
            return identity_refusal("requested_run_id_conflict", requested, name)
        if requested != name:
            identity = {"requested_run_id": requested, "run_id": name}
            if store is None:
                raise ValueError("normalization requires a durable start store")
        if body is None:
            merged = {**(settings or {}), "external_harness": True}
            body = RunProposal.from_card({"run_id": name, "task": task, "settings": merged},
                                         planner="mcp").start_body()
            pre = api.request("POST", "/api/start/preflight", body, read_only=True)
            if not steps.add("preflight", pre):
                return done(**_refusal_fields(pre))
            if dry_run:
                return done(message="dry run: validated, nothing was started", dry_run=True,
                            run_id=body["run_id"], preview=pre["body"].get("preview"),
                            warnings=pre["body"].get("warnings", []))
            body = {**body, "validation_token": pre["body"].get("validation_token"),
                    "idempotency_key": start_key}
            if store is not None:
                if claim is None:
                    try:
                        store.save(identity_key, {"requested_run_id": requested})
                    except ClientRequestRefused:
                        return identity_refusal("requested_run_id_conflict", requested, name)
                body = store.save(start_key, body)["request"]["body"]
        elif dry_run:
            return done(message="dry run: this key's launch is already saved; nothing was sent",
                        dry_run=True, run_id=body.get("run_id"))
    except InterprocessLockContended:
        code = "start_request_lock_contended"
        steps.steps.append({"step": "save_request", "ok": False, "outcome": "not_sent",
                            "code": code, "retryable": True,
                            "message": "the local start request store is busy; retry the same key"})
        return done(message="", code=code, outcome="not_sent", retryable=True)
    except (OSError, ValueError) as exc:
        code = getattr(exc, "code", None)
        step = {"step": "save_request", "ok": False, "outcome": "not_sent",
                "message": getattr(exc, "message", None) or
                "the launch body could not be saved on this machine; nothing was sent"}
        if isinstance(code, str) and code:
            step["code"] = code
        steps.steps.append(step)
        return done(message="", **({"code": code} if isinstance(code, str) and code else {}))
    run = body["run_id"]
    started = api.request("POST", "/api/start", body)
    if started.get("outcome") != "unknown" and not steps.add("start", started):
        return done(**_refusal_fields(started))
    if started.get("outcome") == "unknown":
        # A lost acknowledgement: observe the durable startup record instead of guessing.
        steps.steps.append({"step": "start", "ok": True, "outcome": "unknown",
                            "message": "acknowledgement lost; observing the startup record"})
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    status_path = f"/api/start/{quote(run, safe='')}/status"
    while True:
        status = api.request("GET", status_path, idempotency_key=start_key)
        record = status.get("body") if isinstance(status.get("body"), dict) else {}
        if (status.get("status") != 200 or record.get("status") not in _START_PENDING
                or time.monotonic() >= deadline):
            break
        time.sleep(0.5)
    # Appended by hand: `_Steps.add` would let the startup record's own `ok` (true while the engine is
    # merely `executing`) overwrite this step's verdict.
    started_ok = status.get("status") == 200 and record.get("status") == "succeeded"
    steps.steps.append({"step": "startup", "ok": started_ok, "http_status": status.get("status"),
                        **{k: status[k] for k in ("code", "outcome", "message") if status.get(k)},
                        **{k: record[k] for k in ("status", "started", "can_retry",
                                                  "paid_effect_unknown", "error") if k in record}})
    if not started_ok:
        if record.get("status") in _START_PENDING:
            steps.steps[-1]["message"] = ("the engine has not reported run_started yet; repeat "
                                          "start_run with the same key to keep observing")
        return done(message="", run_id=run)
    state = api.request("GET", _run_path(run, "/state?observe_only=true"))
    generation = (state.get("body") or {}).get("generation") if isinstance(state.get("body"), dict) else None
    if not steps.add("read_state", state, ok=_ok(state) and isinstance(generation, str)):
        return done(message="", run_id=run)
    progress = api.run_progress(run, generation)
    next_step = (progress.get("body") or {}).get("next_step") if _ok(progress) else None
    steps.add("read_progress", progress)
    execution = (progress.get("body") or {}).get("execution") if _ok(progress) else None
    if isinstance(execution, dict) and execution.get("engine_running") is True:
        # One more observation now that the engine lock is visible: it retires the start's spawn
        # lease (`serve/start_record.py::reconcile_start`), so the first command is not refused.
        api.request("GET", status_path, idempotency_key=start_key)
    base = str(api.client.base_url).rstrip("/")
    return done(message="run started; drive it with run_progress, submit_experiment and "
                        "wait_for_next. Give the user ui_url.",
                run_id=run, generation=generation, ui_url=f"{base}/#/run/{quote(run, safe='')}",
                next_step=next_step)
