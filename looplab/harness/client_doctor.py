"""End-to-end external client MCP preflight and generation-bound ACK handshake (OPEN-86-15).

Verifies the full live round-trip for external agent clients (``antigravity``, ``codex``,
``claude``, ``kimi``):
1. Live MCP stdio tool discovery (``connection_check``, ``send_agent_handoff``,
   ``acknowledge_agent_event``).
2. Fenced ``connection_check`` identity/handoff/progress verification (stopping immediately with
   an actionable code on credential refusal, zero blind retries).
3. Addressed outbox event emission and optional notify-hook execution (terminating the spawned
   hook's POSIX process group on timeout via ``AgentEventPump._run_command``; descendants that
   detach via ``setsid``/``setpgid`` or Windows children without a Job Object remain outside PGID
   containment and are flagged in ``cleanup_complete`` / ``detached_descendants_possible``).
4. Generation-bound recipient ACK and separate Working/effect observations. Loopback
   verification retains the legacy transport verdict; ``live_client_ready`` requires Working evidence.

``looplab wrap`` remains completely independent of MCP (``wrap_requires_mcp=False``).
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import anyio

from looplab.core.atomicio import append_jsonl_bytes_locked, atomic_write_text
from looplab.core.errors import ConfigRefusal
from looplab.core.redact import redact_persisted_text
from looplab.events.eventstore import interprocess_lock

SUPPORTED_DOCTOR_CLIENTS = ("antigravity", "codex", "claude", "kimi")
REQUIRED_DOCTOR_TOOLS = frozenset({
    "connection_check",
    "send_agent_handoff",
    "acknowledge_agent_event",
})
DOCTOR_LEDGER = "doctor_receipts.jsonl"


def _record_doctor_audit(run_root: Path | None, receipt: dict) -> None:
    if run_root is None:
        return
    out_dir = Path(run_root) / ".agent-events"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = {
        k: (redact_persisted_text(v, max_chars=240) if isinstance(v, str) else v)
        for k, v in receipt.items()
    }
    append_jsonl_bytes_locked(
        out_dir / DOCTOR_LEDGER,
        json.dumps(safe, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n",
    )


def _extract_mcp_json(call_result) -> dict:
    if getattr(call_result, "isError", False) is True:
        raise ValueError("MCP tool reported an execution error")
    structured = getattr(call_result, "structuredContent", None)
    if isinstance(structured, dict):
        if "result" in structured and isinstance(structured["result"], dict):
            return structured["result"]
        return structured
    for item in getattr(call_result, "content", None) or []:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            try:
                parsed = json.loads(text)
            except (ValueError, RecursionError):
                continue
            if isinstance(parsed, dict):
                return parsed
    raise ValueError("MCP tool call did not return a JSON object")


async def _stdio_roundtrip(
    *,
    server_url: str,
    token: str,
    run_id: str,
    client_name: str,
    ack_behavior: str,
    stale_generation: str,
    notify_command: list[str] | None,
    notify_timeout_s: float,
    call_timeout_s: float,
    total_timeout_s: float,
    run_root: Path | None,
    mcp_server_command: tuple[str, list[str]] | None = None,
    recovery_path: Path | None = None,
) -> dict:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = {
        key: val for key, val in os.environ.items()
        if key not in ("LOOPLAB_UI_TOKEN", "LOOPLAB_HARNESS_TOKEN")
    }
    env["LOOPLAB_HARNESS_URL"] = server_url
    env["CUDA_VISIBLE_DEVICES"] = ""
    if token:
        env["LOOPLAB_HARNESS_TOKEN"] = token

    srv_cmd, srv_args = (
        mcp_server_command
        if mcp_server_command is not None
        else (sys.executable, ["-m", "looplab.cli", "harness-mcp"])
    )
    params = StdioServerParameters(
        command=srv_cmd,
        args=list(srv_args),
        env=env,
    )
    probe_id = f"doctor-{client_name}-{uuid.uuid4().hex[:12]}"
    deadline = time.monotonic() + float(total_timeout_s)
    current_phase = "stdio_startup"

    def _step_budget() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise TimeoutError(f"doctor total_timeout_s ({total_timeout_s:.2f}s) exceeded")
        return min(float(call_timeout_s), remaining)

    try:
        with anyio.fail_after(float(total_timeout_s) + 5.0):
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    current_phase = "initialize"
                    with anyio.fail_after(_step_budget()):
                        await session.initialize()

                    current_phase = "list_tools"
                    with anyio.fail_after(_step_budget()):
                        listed = await session.list_tools()
                    tool_names = {tool.name for tool in listed.tools}
                    missing_tools = sorted(REQUIRED_DOCTOR_TOOLS - tool_names)
                    if missing_tools:
                        return {
                            "ready": False,
                            "code": "mcp_tools_incomplete",
                            "client": client_name,
                            "run_id": run_id,
                            "agent_connection": "tools_incomplete",
                            "missing_tools": missing_tools,
                            "wrap_requires_mcp": False,
                        }

                    current_phase = "connection_check"
                    with anyio.fail_after(_step_budget()):
                        conn_raw = await session.call_tool("connection_check", {"run_id": run_id})
                    conn = _extract_mcp_json(conn_raw)
                    if not conn.get("ok"):
                        return {
                            "ready": False,
                            "code": conn.get("code", "connection_failed"),
                            "at": conn.get("at"),
                            "status": conn.get("status"),
                            "client": client_name,
                            "run_id": run_id,
                            "agent_connection": "refused",
                            "message": conn.get("message", "Connection check failed."),
                            "wrap_requires_mcp": False,
                        }

                    generation = conn["generation"]
                    recovery = {}
                    if recovery_path is not None and recovery_path.exists():
                        try:
                            recovery = json.loads(recovery_path.read_text(encoding="utf-8"))
                            if recovery["generation"] != generation:
                                recovery = {}
                        except (OSError, ValueError, TypeError, KeyError) as exc:
                            raise ConfigRefusal("doctor recipient recovery state is unreadable") from exc
                    if recovery_path is not None and not recovery:
                        recovery = {
                            "generation": generation, "unfinished_action_key": probe_id,
                            "cursor": -1, "signal_phase": None,
                        }

                    def persist(**changes):
                        if recovery_path is not None:
                            recovery.update(changes)
                            atomic_write_text(recovery_path, json.dumps(recovery, sort_keys=True), mode=0o600)

                    if recovery:
                        probe_id = recovery["unfinished_action_key"] or recovery["completed_action_key"]
                        persist()
                    current_phase = "send_agent_handoff"
                    with anyio.fail_after(_step_budget()):
                        handoff_raw = await session.call_tool("send_agent_handoff", {
                            "run_id": run_id,
                            "expected_generation": generation,
                            "action_id": probe_id,
                            "recipient_hook": client_name,
                            "reason": "doctor_preflight_probe",
                            "next_read": f"/api/runs/{quote(run_id, safe='')}/harness-progress",
                            "urgency": "normal",
                        })
                    handoff_res = _extract_mcp_json(handoff_raw)
                    body = handoff_res.get("body") if isinstance(handoff_res.get("body"), dict) else {}
                    event_row = body.get("event") if isinstance(body.get("event"), dict) else body
                    event_id = event_row.get("id") if type(event_row.get("id")) is int else event_row.get("event_id")
                    if handoff_res.get("status") != 200 or type(event_id) is not int:
                        return {
                            "ready": False,
                            "code": handoff_res.get("code") or "event_delivery_failed",
                            "client": client_name,
                            "run_id": run_id,
                            "generation": generation,
                            "agent_connection": "event_delivery_failed",
                            "wrap_requires_mcp": False,
                        }

                    if recovery.get("cursor", -1) == -1:
                        persist(cursor=event_id, signal_phase="recorded")
                    elif recovery["cursor"] != event_id:
                        raise ConfigRefusal("doctor handoff identity changed during recovery")

                    phase = recovery.get("signal_phase") or "recorded"
                    if run_root is not None and ack_behavior == "await_external_ack":
                        from looplab.serve.agent_ack import signal_phase
                        phase = signal_phase(run_root, run_id, generation, event_id, client_name,
                                             delivered=phase == "delivered")

                    if notify_command is not None and phase == "recorded" and not recovery.get("notify_started"):
                        # The outbox remains the recovery path if the wake-up is interrupted.
                        # A one-shot command with an ambiguous outcome is never blindly repeated.
                        persist(notify_started=True)
                        current_phase = "notify_command"
                        from looplab.serve.agent_events import AgentEventPump
                        effective_notify_timeout = min(
                            float(notify_timeout_s),
                            max(0.05, deadline - time.monotonic()),
                        )
                        notify_res = await anyio.to_thread.run_sync(
                            AgentEventPump._run_command, notify_command, effective_notify_timeout
                        )
                        if not notify_res.get("ok"):
                            code = notify_res.get("code") or (
                                "notify_timeout" if notify_res.get("timed_out") else "notify_failed"
                            )
                            return {
                                "ready": False,
                                "code": code,
                                "client": client_name,
                                "run_id": run_id,
                                "generation": generation,
                                "event_id": event_id,
                                "agent_connection": "notify_failed",
                                "cleanup_scope": notify_res.get("cleanup_scope"),
                                "cleanup_complete": notify_res.get("cleanup_complete"),
                                "detached_descendants_possible": notify_res.get(
                                    "detached_descendants_possible"
                                ),
                                "error": notify_res.get("error", ""),
                                "wrap_requires_mcp": False,
                            }

                        phase = "delivered"
                        persist(signal_phase=phase)

                    if ack_behavior == "send_ack":
                        current_phase = "acknowledge_agent_event"
                        ack_gen = stale_generation if stale_generation else generation
                        with anyio.fail_after(_step_budget()):
                            ack_raw = await session.call_tool("acknowledge_agent_event", {
                                "run_id": run_id,
                                "expected_generation": ack_gen,
                                "event_id": event_id,
                                "recipient": client_name,
                                "action_id": f"{probe_id}-ack",
                                "disposition": "acknowledged",
                            })
                        ack_res = _extract_mcp_json(ack_raw)
                        if ack_res.get("status") == 409:
                            return {
                                "ready": False,
                                "code": "generation_mismatch",
                                "client": client_name,
                                "run_id": run_id,
                                "generation": generation,
                                "event_id": event_id,
                                "agent_connection": "stale_generation_ack",
                                "wrap_requires_mcp": False,
                            }
                        if ack_res.get("status") != 200:
                            return {
                                "ready": False,
                                "code": ack_res.get("code") or "ack_refused",
                                "client": client_name,
                                "run_id": run_id,
                                "generation": generation,
                                "event_id": event_id,
                                "agent_connection": "ack_refused",
                                "wrap_requires_mcp": False,
                            }

                    matched = ack_behavior == "send_ack"
                    if run_root is not None:
                        if ack_behavior == "await_external_ack":
                            current_phase = "await_external_ack"
                            ack_deadline = time.monotonic() + _step_budget()
                            while True:
                                phase = signal_phase(
                                    run_root, run_id, generation, event_id, client_name,
                                    delivered=phase == "delivered",
                                )
                                matched = phase in ("external_acked", "working_observed", "effect_started")
                                if matched or time.monotonic() >= ack_deadline:
                                    break
                                await anyio.sleep(min(0.1, max(0, ack_deadline - time.monotonic())))
                        else:
                            from looplab.serve.agent_ack import acknowledgements
                            matched = any(
                                row.get("event_id") == event_id and row.get("action_id") == f"{probe_id}-ack"
                                for row in acknowledgements(run_root, run_id, generation, recipient=client_name)
                            )
                    if matched and ack_behavior == "await_external_ack":
                        from looplab.core.run_ref import resolve_run_address
                        from looplab.events.run_generation import run_generation_token
                        from looplab.harness.journals import read_event_source

                        address = resolve_run_address(run_root, run_id)
                        if (address.defect is not None
                                or run_generation_token(read_event_source(address.path)) != generation):
                            return {
                                "ready": False,
                                "code": "generation_mismatch",
                                "client": client_name,
                                "run_id": run_id,
                                "generation": generation,
                                "event_id": event_id,
                                "agent_connection": "stale_generation_ack",
                                "wrap_requires_mcp": False,
                            }

                    persist(signal_phase=phase)
                    if phase == "effect_started":
                        persist(unfinished_action_key=None, completed_action_key=probe_id)

                    if not matched:
                        return {
                            "ready": False,
                            "code": "ack_missing",
                            "client": client_name,
                            "run_id": run_id,
                            "generation": generation,
                            "event_id": event_id,
                            "agent_connection": "delivery_unacknowledged",
                            "signal_phase": phase,
                            "unfinished_action_key": recovery.get("unfinished_action_key"),
                            "wrap_requires_mcp": False,
                        }

                    return {
                        "ready": True,
                        "code": "ready",
                        "client": client_name,
                        "run_id": run_id,
                        "generation": generation,
                        "event_id": event_id,
                        "discovered_tool_count": len(tool_names),
                        "agent_connection": "verified_generation_ack",
                        "signal_phase": phase,
                        "unfinished_action_key": recovery.get("unfinished_action_key"),
                        "live_client_ready": ack_behavior == "await_external_ack"
                        and phase in ("working_observed", "effect_started"),
                        "wrap_requires_mcp": False,
                    }
    except (TimeoutError, BaseExceptionGroup) as exc:
        if isinstance(exc, BaseExceptionGroup):
            _, rest = exc.split(TimeoutError)
            if rest is not None:
                raise rest
        return {
            "ready": False,
            "code": "mcp_timeout",
            "phase": current_phase,
            "client": client_name,
            "run_id": run_id,
            "agent_connection": "mcp_timeout",
            "error": f"MCP stdio round-trip timed out during {current_phase}",
            "wrap_requires_mcp": False,
        }


def run_client_doctor(
    *,
    client: str = "antigravity",
    run_id: str,
    server_url: str,
    token: str = "",
    run_root: Path | str | None = None,
    ack_behavior: str = "await_external_ack",
    stale_generation: str = "",
    notify_command: list[str] | None = None,
    notify_timeout_s: float = 5.0,
    call_timeout_s: float = 10.0,
    total_timeout_s: float = 30.0,
    mcp_server_command: tuple[str, list[str]] | None = None,
) -> dict:
    """Execute the live stdio MCP doctor preflight and persist an audit receipt."""
    import math

    client_name = str(client or "").strip().lower()
    if client_name not in SUPPORTED_DOCTOR_CLIENTS:
        raise ConfigRefusal(
            f"unsupported --client {client!r}; expected one of {', '.join(SUPPORTED_DOCTOR_CLIENTS)}"
        )
    if ack_behavior not in ("send_ack", "await_external_ack"):
        raise ConfigRefusal("ack_behavior must be 'send_ack' or 'await_external_ack'")
    for label, val in (
        ("notify_timeout_s", notify_timeout_s),
        ("call_timeout_s", call_timeout_s),
        ("total_timeout_s", total_timeout_s),
    ):
        if type(val) not in (int, float) or isinstance(val, bool) or not math.isfinite(val) or val <= 0:
            raise ConfigRefusal(f"{label} must be a positive finite number")
    root_path = Path(run_root).resolve() if run_root is not None else None
    started = time.monotonic()

    def run(recovery_path: Path | None = None):
        return anyio.run(lambda: _stdio_roundtrip(
            server_url=server_url,
            token=token,
            run_id=run_id,
            client_name=client_name,
            ack_behavior=ack_behavior,
            stale_generation=stale_generation,
            notify_command=notify_command,
            notify_timeout_s=float(notify_timeout_s),
            call_timeout_s=float(call_timeout_s),
            total_timeout_s=float(total_timeout_s),
            run_root=root_path,
            mcp_server_command=mcp_server_command,
            recovery_path=recovery_path,
        ))

    if root_path is not None and ack_behavior == "await_external_ack":
        directory = root_path / ".agent-events"
        directory.mkdir(parents=True, exist_ok=True)
        scope = hashlib.sha256(json.dumps([run_id, client_name]).encode()).hexdigest()
        recovery_path = directory / f"doctor-{scope}.json"
        with interprocess_lock(recovery_path.with_suffix(".lock"), required=True):
            result = run(recovery_path)
    else:
        result = run()
    final = {
        "version": 1,
        "ack_behavior": ack_behavior,
        "verification_scope": "transport_loopback_only" if ack_behavior == "send_ack" else "external_client",
        "live_client_ready": False,
        **result,
        "elapsed_s": round(time.monotonic() - started, 4),
        "checked_at": time.time(),
    }
    _record_doctor_audit(root_path, final)
    return final


__all__ = [
    "DOCTOR_LEDGER",
    "REQUIRED_DOCTOR_TOOLS",
    "SUPPORTED_DOCTOR_CLIENTS",
    "run_client_doctor",
]
