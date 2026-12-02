"""Cross-run orchestration for external agents: waking (agent events + hook) and GPU order.

Routes (all JSON; the harness token may use every one except the operator-only hook writes):

* `GET  /api/agent-events` — the long-poll over the durable outbox (`serve/agent_events.py`).
* `GET  /api/agent-notify` / `PUT` / `DELETE` / `POST /api/agent-notify/test` — the operator's
  notification hook and its delivery ledger. Writing the COMMAND is operator-only: it is code the
  server executes.
* `GET  /api/runs/{run_id}/agent-notify` / `PUT` — one run's recent events, ledger rows and its
  hook variables (`thread`, …) + on/off switch; the harness token may write these.
* `GET  /api/gpu-queue` — who holds the host GPU pool, who waits in FIFO order, and every run's
  GPU gate (`engine/gpu_queue.py`).
* `GET  /api/runs/{run_id}/gpu-gate` / `PUT` — hold a run's GPU work, or start it only after other
  runs' engines have exited.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional, Union

import anyio
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from looplab.serve.principal import request_agent_token


class StartCondition(BaseModel):
    """Start after a finer event of run `run` than its engine's exit (doc 78 leftover)."""
    model_config = ConfigDict(extra="forbid")
    run: str = Field(max_length=255)
    until: Literal["engine_exit", "node_evaluated", "stage_done", "gpu_released"] = "engine_exit"
    node_id: Optional[int] = Field(default=None, ge=0)
    stage: Optional[str] = Field(default=None, min_length=1, max_length=64)
    strict: bool = False
    run_uid: Optional[str] = Field(default=None, min_length=1, max_length=255)
    generation: Optional[StrictInt] = Field(default=None, ge=0)
    attempt: Optional[StrictInt] = Field(default=None, ge=0)
    required_terminal: Optional[Literal["node_evaluated"]] = None


class GpuGateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hold: bool = False
    # DRAIN: finish the GPU work already running, take no new (a hold that says why, and the
    # state a successor's `until: gpu_released` waits for).
    drain: bool = False
    start_after: list[Union[str, StartCondition]] = Field(default_factory=list, max_length=16)
    reason: str = Field(default="", max_length=500)
    clear: bool = False


class RunNotifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vars: Optional[dict[str, str]] = None
    enabled: Optional[bool] = None
    # A named agent connection (`PUT /api/agent-notify?hook=codex`); omitted = the default hook.
    hook: Optional[str] = Field(default=None, max_length=32)


class AgentHandoffBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^[0-9a-f]{64}$")
    action_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    recipient_hook: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
    reason: str = Field(min_length=1, max_length=300)
    next_read: str = Field(min_length=5, max_length=500)
    urgency: Literal["normal", "high"] = "normal"


class AgentAckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^[0-9a-f]{64}$")
    event_id: StrictInt = Field(ge=0)
    recipient: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    action_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    disposition: Literal["acknowledged", "resolved", "declined"]
    phase: Optional[Literal["working_observed", "effect_started"]] = None
    evidence_ref: Optional[str] = Field(default=None, min_length=1, max_length=240)


def _hook_param(hook: Optional[str]) -> Optional[str]:
    from looplab.serve.agent_events import check_hook_name
    try:
        return check_hook_name(hook)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _owner_only(request: Request, what: str) -> None:
    from looplab.serve.principal import require_owner
    require_owner(request, what)


def build_router(srv) -> APIRouter:
    router = APIRouter()

    def _pump():
        return getattr(srv, "agent_events", None)

    @router.post("/api/runs/{run_id}/agent-handoff")
    def post_agent_handoff(run_id: str, body: AgentHandoffBody):
        """Send an optional addressed wake-up; this does not authorize or launch work."""
        from looplab.serve.agent_handoff import publish
        srv.run_dir(run_id)
        return publish(srv.root, run_id, body.expected_generation, body.action_id,
                       body.recipient_hook, body.reason, body.next_read, body.urgency)

    @router.post("/api/runs/{run_id}/agent-event-ack")
    def post_agent_event_ack(run_id: str, body: AgentAckBody):
        """Record an optional recipient handoff acknowledgement; no work is authorized."""
        from looplab.serve.agent_ack import acknowledge
        srv.run_dir(run_id)
        return acknowledge(srv.root, run_id, body.expected_generation, body.event_id,
                           body.recipient, body.action_id, body.disposition,
                           phase=body.phase, evidence_ref=body.evidence_ref)

    @router.get("/api/runs/{run_id}/agent-event-ack")
    def get_agent_event_ack(run_id: str, expected_generation: str = Query(..., pattern=r"^[0-9a-f]{64}$"),
                            recipient: Optional[str] = Query(None, max_length=64)):
        """List optional handoff acknowledgements for a run generation."""
        from looplab.serve.agent_ack import acknowledgements
        from looplab.events.run_generation import run_generation_token
        from looplab.harness.journals import read_event_source
        rd = srv.run_dir(run_id)
        if run_generation_token(read_event_source(rd)) != expected_generation:
            raise HTTPException(409, "run generation changed")
        return {"generation": expected_generation, "items": acknowledgements(srv.root, run_id, expected_generation, recipient)}

    # ------------------------------------------------------------------ agent events (long poll)
    @router.get("/api/agent-events")
    async def get_agent_events(response: Response, after: Optional[int] = Query(None, ge=-1),
                               timeout: float = Query(0.0, ge=0.0, le=600.0),
                               run_id: Optional[str] = Query(None, max_length=255),
                               kinds: Optional[str] = Query(None, max_length=400),
                               limit: int = Query(100, ge=1, le=500)):
        """Actionable events LoopLab recorded for external agents, oldest first.

        `after` is the cursor: the last event id you processed. Omitted, the call subscribes
        "from now" (no events; `next_after` is the newest id). `-1` reads from the start of the
        retained outbox. `timeout` (seconds, <= 600) turns the read into a long poll that returns
        as soon as an event past the cursor exists. `run_id` keeps that run's events plus host
        events (`gpu_free`); `kinds` is a comma list. An event is a nudge: read the run's
        harness-progress before acting. `stale_cursor` means the outbox was rebuilt — continue
        from `next_after`; `gap` means older events rotated away."""
        from looplab.serve.agent_events import ACTIONABLE_KINDS, read_outbox, wait_for_events

        response.headers["Cache-Control"] = "no-store"
        wanted = None
        if kinds:
            wanted = [k.strip() for k in kinds.split(",") if k.strip()]
            bad = [k for k in wanted if k not in ACTIONABLE_KINDS]
            if bad:
                raise HTTPException(400, f"unknown kinds {bad}; choose from {list(ACTIONABLE_KINDS)}")
        if run_id is not None:
            # 404 for an unknown run, before any wait — off the loop (a lookup touches the disk).
            await anyio.to_thread.run_sync(srv.run_dir, run_id)
        if after is None:
            page = await anyio.to_thread.run_sync(
                lambda: read_outbox(srv.root, after=10**18, run_id=run_id, kinds=wanted, limit=1))
            return {"events": [], "next_after": page["newest_id"], "newest_id": page["newest_id"],
                    "has_more": False, "timed_out": False, "subscribed_from_now": True}
        # The wait itself is ASYNC (`wait_for_events`): only each outbox read takes a worker
        # thread, so a long poll never holds a threadpool token for its whole timeout.
        return await wait_for_events(_pump(), srv.root, after=after, timeout=timeout,
                                     run_id=run_id, kinds=wanted, limit=limit)

    # ------------------------------------------------------------------ notification hook
    @router.get("/api/run-mirror")
    def get_run_mirror(response: Response):
        """Is the run root in memory (tmpfs), is a durable mirror configured
        (`LOOPLAB_RUN_MIRROR_DST`), its supervised child's state and when it last finished a pass.
        Reads the run root and the mirror's state file only, never the destination (doc 82 П6)."""
        from looplab.serve.mirror_supervisor import mirror_view
        response.headers["Cache-Control"] = "no-store"
        return mirror_view(srv.root, getattr(srv, "run_mirror", None))

    @router.get("/api/agent-notify")
    def get_agent_notify(response: Response):
        """The operator's notification hook, its delivery watermark and the recent ledger."""
        from looplab.serve.agent_events import describe_event_kinds, notify_status

        response.headers["Cache-Control"] = "no-store"
        return {**notify_status(srv.root), "kinds": describe_event_kinds()}

    @router.get("/api/runs/{run_id}/notify-scope")
    def get_notify_scope(run_id: str):
        """Whether the run is excluded from each existing hook's run filter."""
        from looplab.serve.agent_events import notify_scope
        srv.run_dir(run_id)
        return notify_scope(srv.root, run_id)

    @router.post("/api/runs/{run_id}/notify-scope/attach")
    def post_notify_scope_attach(run_id: str, request: Request,
                                 hook: Optional[str] = Query(None, max_length=32)):
        """Attach exactly this run to one existing hook, preserving all other configuration."""
        from looplab.serve.agent_events import attach_notify_scope
        _owner_only(request, "attach a run to the notification scope")
        srv.run_dir(run_id)
        return attach_notify_scope(srv.root, run_id, _hook_param(hook))

    @router.put("/api/agent-notify")
    async def put_agent_notify(request: Request,
                               hook: Optional[str] = Query(None, max_length=32)):
        """Configure the hook: `{command: [argv...] | "string", vars: {...}, debounce_s, ...}`.

        Operator only. The command runs without a shell; placeholders are `{message}`,
        `{run_id}`, `{runs}`, `{kinds}`, `{count}`, `{after}`, `{first_id}`, `{last_id}` and
        every name in `vars` (a run may override vars via its own agent-notify). `?hook=<name>`
        configures a NAMED agent connection beside the default one (its own command, vars, kinds,
        runs, watermark and retries; a new one is woken only for events from now on)."""
        from looplab.serve.agent_events import write_notify_config

        from looplab.serve.http import json_object

        _owner_only(request, "configure the notification command")
        name = _hook_param(hook)
        body = await json_object(request, "notification hook")
        try:
            return {"ok": True, "hook": name, "config": await anyio.to_thread.run_sync(
                lambda: write_notify_config(srv.root, body, name))}
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.delete("/api/agent-notify")
    def delete_agent_notify(request: Request, hook: Optional[str] = Query(None, max_length=32)):
        """Remove the hook, or the named connection `?hook=` (the outbox and ledger stay)."""
        from looplab.serve.agent_events import clear_notify_config

        _owner_only(request, "remove the notification command")
        clear_notify_config(srv.root, _hook_param(hook))
        return {"ok": True}

    @router.post("/api/agent-notify/test")
    def test_agent_notify(request: Request, hook: Optional[str] = Query(None, max_length=32)):
        """Run the configured command once with a test message; the result lands in the ledger.

        `?hook=<name>` tests a named agent connection instead of the default hook."""
        from looplab.serve.agent_events import (DEFAULT_HOOK, _append_ledger, read_notify_config,
                                                render_argv)
        import time as _time

        _owner_only(request, "run the notification command")
        name = _hook_param(hook)
        config = read_notify_config(srv.root, name)
        if not config:
            raise HTTPException(409, "no notification hook is configured")
        pump = _pump()
        runner = pump.runner if pump is not None else None
        if runner is None:
            from looplab.serve.agent_events import AgentEventPump
            runner = AgentEventPump._run_command
        fields = {**config.get("vars", {}), "message": "LoopLab test notification (no events).",
                  "run_id": "", "runs": "", "kinds": "test", "count": "0", "after": "-1",
                  "first_id": "-1", "last_id": "-1"}
        try:
            argv = render_argv(config["command"], fields)
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, f"template: {exc}") from exc
        result = runner(argv, float(config.get("timeout_s", 60)))
        row = {"ts": _time.time(), "attempt": 1, "event_ids": [], "runs": [], "kinds": ["test"],
               "status": "delivered" if result["ok"] else "failed",
               "exit_code": result.get("exit_code"), "error": str(result.get("error") or "")[:400],
               "command": config["command"][0], "test": True}
        if name != DEFAULT_HOOK:
            row["hook"] = name
        _append_ledger(srv.root, row)
        return row

    @router.get("/api/runs/{run_id}/agent-notify")
    def get_run_agent_notify(run_id: str, response: Response):
        """This run's recent actionable events, its delivery ledger rows and hook variables."""
        from looplab.serve.agent_events import run_event_summary

        response.headers["Cache-Control"] = "no-store"
        srv.run_dir(run_id)
        return run_event_summary(srv.root, run_id)

    @router.put("/api/runs/{run_id}/agent-notify")
    def put_run_agent_notify(run_id: str, body: RunNotifyBody):
        """Set this run's hook variables (e.g. `{"thread": "<id>"}`) or switch its notifications
        on/off — for the default hook, or for the named connection `hook`. Values are short
        tokens; the command itself is the operator's."""
        from looplab.serve.agent_events import write_run_notify

        rd = srv.run_dir(run_id)
        name = _hook_param(body.hook)
        try:
            return {"ok": True, "hook": name,
                    "notify": write_run_notify(rd, variables=body.vars, enabled=body.enabled,
                                               hook=name)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    # ------------------------------------------------------------------ earlier attempts' logs
    @router.get("/api/runs/{run_id}/attempt-logs")
    def get_attempt_logs(run_id: str, response: Response,
                         node_id: Optional[int] = Query(None, ge=0)):
        """Logs of earlier lifecycles, kept when a node's workdir was rebuilt (reset/retry).

        Each file's `path` is readable through `GET /api/runs/{run_id}/artifact?root=run&path=...`
        with the current expected_generation."""
        from looplab.engine.attempt_logs import list_attempt_logs

        response.headers["Cache-Control"] = "no-store"
        return {"run_id": run_id, "archives": list_attempt_logs(srv.run_dir(run_id), node_id)}

    @router.get("/api/runs/{run_id}/nodes/{node_id}/failure-forensics")
    def get_failure_forensics(run_id: str, node_id: int, response: Response):
        """Every recorded forensic record of a node's failed attempts (newest first) — the
        `failure_forensics` on its `node_failed` / `node_repaired` rows — plus the logs of its
        earlier lifecycles kept across resets."""
        from looplab.engine.attempt_logs import list_attempt_logs
        from looplab.events.types import EV_NODE_FAILED, EV_NODE_REPAIRED

        response.headers["Cache-Control"] = "no-store"
        rd = srv.run_dir(run_id)
        attempts = []
        for ev in srv.events(rd):
            if ev.type not in (EV_NODE_FAILED, EV_NODE_REPAIRED):
                continue
            data = ev.data if isinstance(ev.data, dict) else {}
            if data.get("node_id") != node_id or not isinstance(data.get("failure_forensics"), dict):
                continue
            attempts.append({"seq": ev.seq, "event": ev.type, "generation": data.get("generation"),
                             "attempt": data.get("attempt"),
                             "forensics": data["failure_forensics"]})
        return {"run_id": run_id, "node_id": node_id, "attempts": attempts[::-1],
                "attempt_logs": list_attempt_logs(rd, node_id)}

    # ------------------------------------------------------------------ GPU queue and gates
    def _gates() -> list[dict]:
        from looplab.engine.gpu_queue import gate_blockers, read_gate

        rows = []
        try:
            children = sorted(p for p in Path(srv.root).iterdir()
                              if p.is_dir() and not p.name.startswith("."))
        except OSError:
            return rows
        for rd in children:
            gate = read_gate(rd)
            if gate is None:
                continue
            rows.append({"run_id": rd.name, **gate,
                         "start_after_ids": [Path(p).name for p in gate.get("start_after", [])],
                         "blockers": gate_blockers(gate)})
        return rows

    @router.get("/api/gpu-queue")
    def get_gpu_queue(response: Response):
        """Who holds the host GPU pool, who waits for it (FIFO order) and every run's GPU gate."""
        from looplab.engine import resources
        from looplab.engine.gpu_queue import queue_status

        response.headers["Cache-Control"] = "no-store"
        status = queue_status(resources.default_gpu_host_lease_path())
        return {**status, "gates": _gates()}

    @router.get("/api/runs/{run_id}/gpu-gate")
    def get_gpu_gate(run_id: str, response: Response):
        """This run's GPU gate and what it still waits for (empty `blockers` = open)."""
        from looplab.engine.gpu_queue import gate_blockers, read_gate

        response.headers["Cache-Control"] = "no-store"
        rd = srv.run_dir(run_id)
        gate = read_gate(rd)
        return {"run_id": run_id, "gate": gate, "blockers": gate_blockers(gate)}

    @router.put("/api/runs/{run_id}/gpu-gate")
    def put_gpu_gate(run_id: str, body: GpuGateBody):
        """Hold this run's GPU admission, or start it only after other runs' engines exit.

        `{"hold": true}` takes no GPU until a later PUT with `hold: false`; `{"drain": true}` is a
        hold that lets the GPU work already running finish. `{"start_after": ["run-a"]}` waits
        until run-a's engine is no longer running (paused, finished, aborted or crashed); an entry
        `{"run": "run-a", "until": "node_evaluated"|"stage_done"|"gpu_released", "node_id"?,
        "stage"?}` waits for that event of run-a instead (any legacy condition also opens when
        run-a's engine exits). A `strict` node condition additionally names `run_uid`, `generation`,
        `attempt` and `required_terminal="node_evaluated"`; neither failure nor engine exit opens
        it. `{"clear": true}` removes the gate. CPU-only work is never gated. The engine re-reads
        the gate on every admission poll; a cycle of start_after edges is refused."""
        from looplab.engine.gpu_queue import clear_gate, gate_blockers, read_gate, write_gate

        rd = srv.run_dir(run_id)
        if body.clear:
            clear_gate(rd)
            return {"run_id": run_id, "gate": None, "blockers": []}
        targets, entries = [], []
        for other in body.start_after:
            cond = other if isinstance(other, StartCondition) else StartCondition(run=other)
            if cond.run == run_id:
                raise HTTPException(400, "a run cannot start after itself")
            if cond.until == "stage_done" and not cond.stage:
                raise HTTPException(400, "until=stage_done names the stage")
            target = srv.run_dir(cond.run)               # 404 for an unknown run
            targets.append(target)
            entries.append(str(target) if cond.until == "engine_exit" else
                           {"run": str(target), "until": cond.until,
                            **({"node_id": cond.node_id} if cond.node_id is not None else {}),
                            **({"stage": cond.stage} if cond.stage else {}),
                            **({"strict": True, "run_uid": cond.run_uid,
                                "generation": cond.generation, "attempt": cond.attempt,
                                "required_terminal": cond.required_terminal} if cond.strict else {})})
        edges = {g["run_id"]: set(g["start_after_ids"]) for g in _gates()}
        edges[run_id] = {Path(t).name for t in targets}
        if _has_cycle(edges):
            raise HTTPException(409, "start_after would create a cycle; no run could ever start")
        try:
            gate = write_gate(rd, hold=body.hold, start_after=entries, reason=body.reason,
                              updated_by="api", drain=body.drain)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"run_id": run_id, "gate": read_gate(rd) or gate,
                "blockers": gate_blockers(read_gate(rd))}

    return router


def _has_cycle(edges: dict[str, set[str]]) -> bool:
    WHITE, GREY, BLACK = 0, 1, 2
    color: dict[str, int] = {}

    def visit(node: str) -> bool:
        color[node] = GREY
        for nxt in edges.get(node, ()):
            c = color.get(nxt, WHITE)
            if c == GREY or (c == WHITE and visit(nxt)):
                return True
        color[node] = BLACK
        return False

    return any(color.get(n, WHITE) == WHITE and visit(n) for n in list(edges))
