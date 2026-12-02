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
4. Confirmed generation-bound ``acknowledge_agent_event`` receipt matching the current run
   generation; unacknowledged deliveries or stale-generation ACKs never receive ``ready=True``.

``looplab wrap`` remains completely independent of MCP (``wrap_requires_mcp=False``).
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import anyio

from looplab.core.atomicio import append_jsonl_bytes_locked
from looplab.core.errors import ConfigRefusal
from looplab.core.redact import redact_persisted_text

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
    structured = getattr(call_result, "structuredContent", None)
    if isinstance(structured, dict):
        if "result" in structured and isinstance(structured["result"], dict):
            return structured["result"]
        return structured
    for item in getattr(call_result, "content", None) or []:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            parsed = json.loads(text)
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

                    if notify_command is not None:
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

                    if run_root is not None:
                        from looplab.serve.agent_ack import acknowledgements
                        recorded = acknowledgements(Path(run_root), run_id, generation, recipient=client_name)
                        matched = any(
                            row.get("event_id") == event_id and row.get("generation") == generation
                            for row in recorded
                        )
                    else:
                        matched = (ack_behavior == "send_ack" and not stale_generation)

                    if not matched:
                        return {
                            "ready": False,
                            "code": "ack_missing",
                            "client": client_name,
                            "run_id": run_id,
                            "generation": generation,
                            "event_id": event_id,
                            "agent_connection": "delivery_unacknowledged",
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
    ack_behavior: str = "send_ack",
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
    result = anyio.run(
        lambda: _stdio_roundtrip(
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
        )
    )
    final = {
        "version": 1,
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
