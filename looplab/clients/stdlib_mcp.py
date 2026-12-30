"""Newline-delimited JSON-RPC 2.0 MCP server using only the Python standard library."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any, TextIO

from looplab.clients.sdk import LoopLabClient, MAX_COMMAND_BYTES, Reply
from looplab.protocol import SCHEMA_VERSION
from looplab.protocol.dto import canonical_json
from looplab.protocol.schema_gen import mcp_tools

_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_TOOLS = frozenset(tool["name"] for tool in mcp_tools())

_HELPER_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "looplab_guide",
        "description": "Return the compact LoopLab v2.3 onboarding card and discovered .looplab/ config.",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_preview_recipe",
        "description": "Validate a multi-arm recipe without writing to authority or grabbing devices.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "recipe": {"type": "object"},
                "recipe_path": {"type": "string"},
                "workspace": {"type": "string"},
                "allow_gpu_indices": {"type": "boolean"},
                "only_arms": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_submit_recipe",
        "description": "Snapshot workspace and submit a validated multi-arm recipe.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "recipe": {"type": "object"},
                "recipe_path": {"type": "string"},
                "workspace": {"type": "string"},
                "submission_id": {"type": "string"},
                "allow_gpu_indices": {"type": "boolean"},
                "only_arms": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["workspace"],
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_wait_any",
        "description": "Wait for the first settled attempt or stage in a study.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "study_id": {"type": "string"},
                "targets": {"type": "array", "items": {"type": "string"}},
                "on_stage": {"type": "array", "items": {"type": "string"}},
                "timeout_s": {"type": "number"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_lineage",
        "description": "Project experiment lineage, metric deltas, and declarative strategy evaluation.",
        "inputSchema": {
            "type": "object",
            "properties": {"study_id": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_doctor",
        "description": "Run local read-only health diagnostics for LoopLab state and project configuration.",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string"}, "state_dir": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_report_bundle",
        "description": "Build and store a deterministic looplab.report-bundle/v1 JSON in CAS for an attempt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "attempt_id": {"type": "string"},
                "study_id": {"type": "string"},
                "state_dir": {"type": "string"},
            },
            "required": ["attempt_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_eval",
        "description": "Batch 0-GPU CPU re-evaluation of settled attempts under an active evaluation contract.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "study_id": {"type": "string"},
                "eval_contract_id": {"type": "string"},
                "attempts": {"type": "array", "items": {"type": "string"}},
                "output_key": {"type": "string"},
                "from_manifest": {"type": "object"},
                "cpus": {"type": "integer"},
                "preview": {"type": "boolean"},
                "workspace": {"type": "string"},
            },
            "required": ["study_id", "eval_contract_id", "attempts"],
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_review_open",
        "description": "Create a review_cycle obligation bound to frozen attempt evidence and bundles.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "study_id": {"type": "string"},
                "attempts": {"type": "array", "items": {"type": "string"}},
                "role": {"type": "string"},
                "cycle_id": {"type": "string"},
                "round": {"type": "integer"},
                "state_dir": {"type": "string"},
            },
            "required": ["study_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_review_ack",
        "description": "Acknowledge a review_cycle obligation with looplab-review/v1 JSON and optionally record knowledge.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "obligation_id": {"type": "string"},
                "review": {"type": "object"},
                "record_knowledge": {"type": "boolean"},
            },
            "required": ["obligation_id", "review"],
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_compare",
        "description": "Cross-study attempt comparison with comparability checks and optional multi-metric gate evaluation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "attempts": {"type": "array", "items": {"type": "string"}},
                "study_id": {"type": "string"},
                "vs": {"type": "string"},
                "metrics": {"type": "array", "items": {"type": "string"}},
                "gate": {"type": "string"},
                "workspace": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_verdict_evaluate",
        "description": "Evaluate a universal multi-metric gate spec against an attempt (PASS/FAIL/MISSING) and optionally record verdict.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "attempt_id": {"type": "string"},
                "gate": {"type": "string"},
                "vs": {"type": "string"},
                "study_id": {"type": "string"},
                "workspace": {"type": "string"},
                "record": {"type": "boolean"},
                "on_fail": {"type": "string"},
                "summary": {"type": "string"},
                "state_dir": {"type": "string"},
            },
            "required": ["attempt_id", "gate"],
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_knowledge_query",
        "description": "Full-text search or filter LoopLab Knowledge Base entities (Problem, Lesson, Attempt, Study).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "kind": {"type": "string"},
                "domain": {"type": "string"},
                "study_id": {"type": "string"},
                "proven": {"type": "boolean"},
                "state_dir": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_logs",
        "description": "Read or tail stage stdout/stderr logs for an attempt (exact ID, arm_name, or >=6-char prefix).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "attempt_id": {"type": "string"},
                "stage_id": {"type": "string"},
                "study_id": {"type": "string"},
                "tail_lines": {"type": "integer"},
                "tail_bytes": {"type": "integer"},
                "offset": {"type": "integer"},
                "state_dir": {"type": "string"},
            },
            "required": ["attempt_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_runs",
        "description": "Return unified active/recent attempts, DAG progress, GPU indices, and SM%/VRAM telemetry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "study_id": {"type": "string"},
                "active": {"type": "boolean"},
                "failed": {"type": "boolean"},
                "all": {"type": "boolean"},
                "stages": {"type": "boolean"},
                "limit": {"type": "integer"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_leaderboard",
        "description": "Rank VALID_OBSERVED / VALID_PROTECTED attempts with anchor deltas, gates, and partial-valid.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "study_id": {"type": "string"},
                "anchor": {"type": "string"},
                "sort_by": {"type": "string"},
                "direction": {"type": "string"},
                "gate": {"type": "string"},
                "include_partial_valid": {"type": "boolean"},
                "limit": {"type": "integer"},
                "workspace": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_status",
        "description": (
            "Return study status (meter or full) together with reporting_debt and pending_report_obligations."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "study_id": {"type": "string"},
                "detail": {"type": "string", "enum": ["meter", "full"]},
                "workspace": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "looplab_report_record",
        "description": (
            "Record a validated external report publication and close open report_publication obligations "
            "(fail-closed)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "study_id": {"type": "string"},
                "obligation_id": {"type": "string"},
                "target_ref": {"type": "string"},
                "connector_id": {"type": "string"},
                "version": {"type": "string"},
                "attempt_ids": {"type": "array", "items": {"type": "string"}},
                "validation_report": {"type": "string"},
                "validation_passed": {"type": "boolean"},
                "run_validator": {"type": "boolean"},
                "evidence_ref": {"type": "string"},
                "published_at_utc": {"type": "string"},
                "notes": {"type": "string"},
                "workspace": {"type": "string"},
                "state_dir": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
)
_HELPER_TOOL_NAMES = frozenset(tool["name"] for tool in _HELPER_TOOLS)


def _error(request_id: object, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class MCPServer:
    def __init__(self, client: LoopLabClient, *, include_helpers: bool = False) -> None:
        self.client = client
        self.include_helpers = include_helpers

    def _call_helper(self, name: str, arguments: dict[str, Any]) -> Reply:
        from looplab.clients import cli, guide
        from looplab.runtime.lineage import project_lineage
        from looplab.runtime.multi_arm import load_recipe_file, preview_multi_arm, submit_multi_arm

        try:
            if name == "looplab_guide":
                ws = Path(arguments["workspace"]).resolve() if arguments.get("workspace") else Path.cwd()
                status_reply = self.client.invoke("status", {"detail": "full"})
                studies = [
                    r["study_id"] for r in status_reply.body.get("studies", ())
                    if r.get("state") == "OPEN"
                ] if status_reply.status < 400 else []
                text = guide.render_compact(
                    state_dir=cli._state_dir().resolve(),
                    endpoint="mcp",
                    reachable=status_reply.status < 500,
                    workspace=ws,
                    active_studies=studies,
                )
                return Reply(200, {"guide": text})
            if name in {"looplab_preview_recipe", "looplab_submit_recipe"}:
                ws = Path(arguments["workspace"]).resolve() if arguments.get("workspace") else None
                recipe = arguments.get("recipe")
                if recipe is None and arguments.get("recipe_path"):
                    rpath = cli._resolve_recipe_path(Path(str(arguments["recipe_path"])), ws or Path.cwd())
                    recipe = load_recipe_file(rpath)
                if recipe is None:
                    raise ValueError("Provide either recipe or recipe_path")
                only_arms = tuple(arguments.get("only_arms") or ()) or None
                if name == "looplab_preview_recipe":
                    body = preview_multi_arm(
                        recipe,
                        workspace=ws,
                        client=self.client,
                        allow_gpu_indices=bool(arguments.get("allow_gpu_indices", False)),
                        only_arms=only_arms,
                    )
                    return Reply(200 if body["ready"] else 422, body)
                if ws is None:
                    raise ValueError("workspace is required for looplab_submit_recipe")
                replies = submit_multi_arm(
                    self.client,
                    recipe,
                    workspace=ws,
                    submission_id=arguments.get("submission_id"),
                    strict_snapshot_paths=True,
                    allow_gpu_indices=bool(arguments.get("allow_gpu_indices", False)),
                    only_arms=only_arms,
                )
                return Reply(200, {"arms": {k: v.body for k, v in replies.items()}})
            if name == "looplab_wait_any":
                req: dict[str, Any] = {"mode": "any"}
                if arguments.get("study_id"):
                    req["study_id"] = arguments["study_id"]
                if arguments.get("targets"):
                    req["targets"] = arguments["targets"]
                if arguments.get("on_stage"):
                    req["on_stage"] = arguments["on_stage"]
                if arguments.get("timeout_s") is not None:
                    req["timeout_s"] = arguments["timeout_s"]
                return self.client.invoke("wait", req)
            if name == "looplab_lineage":
                sid = arguments.get("study_id")
                snap = self.client.status(study_id=sid, detail="full") if sid else self.client.status(detail="full")
                return Reply(200, project_lineage(snap, study_id=sid))
            if name == "looplab_doctor":
                state_dir = Path(arguments["state_dir"]).resolve() if arguments.get("state_dir") else cli._state_dir()
                ws = Path(arguments["workspace"]).resolve() if arguments.get("workspace") else Path.cwd()
                return cli.run_doctor(state_dir=state_dir, workspace=ws, client=self.client)
            if name == "looplab_report_bundle":
                sdir = Path(arguments["state_dir"]).resolve() if arguments.get("state_dir") else None
                return cli.build_and_store_bundle_cmd(
                    self.client,
                    str(arguments["attempt_id"]),
                    study_id=arguments.get("study_id"),
                    state_dir=sdir,
                )
            if name == "looplab_eval":
                ws = Path(arguments["workspace"]).resolve() if arguments.get("workspace") else None
                return cli.batch_eval_cmd(
                    self.client,
                    study_id=str(arguments["study_id"]),
                    eval_contract_id=str(arguments["eval_contract_id"]),
                    attempts_raw=arguments["attempts"],
                    output_key=str(arguments.get("output_key", "predictions")),
                    from_manifest_raw=arguments.get("from_manifest"),
                    cpus=int(arguments.get("cpus", 2)),
                    preview=bool(arguments.get("preview", False)),
                    workspace=ws,
                )
            if name == "looplab_review_open":
                sdir = Path(arguments["state_dir"]).resolve() if arguments.get("state_dir") else None
                return cli.review_open_cmd(
                    self.client,
                    study_id=str(arguments["study_id"]),
                    attempts_raw=arguments.get("attempts"),
                    role=str(arguments.get("role", "arbiter")),
                    cycle_id=arguments.get("cycle_id"),
                    review_round=int(arguments.get("round", 1)),
                    state_dir=sdir,
                )
            if name == "looplab_review_ack":
                return cli.review_ack_cmd(
                    self.client,
                    obligation_id=str(arguments["obligation_id"]),
                    review_payload=arguments["review"],
                    record_knowledge=bool(arguments.get("record_knowledge", True)),
                )
            if name == "looplab_compare":
                ws = Path(arguments["workspace"]).resolve() if arguments.get("workspace") else None
                return cli.compare_cmd(
                    self.client,
                    target_refs=tuple(arguments.get("attempts") or ()),
                    study_id=arguments.get("study_id"),
                    vs=arguments.get("vs"),
                    metrics=tuple(arguments.get("metrics") or ()) or None,
                    gate_ref=arguments.get("gate"),
                    workspace=ws,
                )
            if name == "looplab_verdict_evaluate":
                ws = Path(arguments["workspace"]).resolve() if arguments.get("workspace") else None
                sdir = Path(arguments["state_dir"]).resolve() if arguments.get("state_dir") else None
                return cli.verdict_evaluate_cmd(
                    self.client,
                    attempt_ref=str(arguments["attempt_id"]),
                    gate_ref=str(arguments["gate"]),
                    study_id=arguments.get("study_id"),
                    vs=arguments.get("vs"),
                    workspace=ws,
                    record=bool(arguments.get("record", False)),
                    on_fail=str(arguments.get("on_fail", "INCONCLUSIVE")),
                    summary=arguments.get("summary"),
                    state_dir=sdir,
                )
            if name == "looplab_knowledge_query":
                sdir = Path(arguments["state_dir"]).resolve() if arguments.get("state_dir") else None
                return cli.knowledge_query_cmd(
                    self.client,
                    query_text=arguments.get("query"),
                    kind=str(arguments.get("kind", "Lesson")),
                    domain=arguments.get("domain"),
                    study_id=arguments.get("study_id"),
                    proven=bool(arguments.get("proven", False)),
                    state_dir=sdir,
                )
            if name == "looplab_logs":
                sdir = Path(arguments["state_dir"]).resolve() if arguments.get("state_dir") else None
                return cli.logs_cmd(
                    self.client,
                    attempt_ref=str(arguments["attempt_id"]),
                    stage_id=arguments.get("stage_id"),
                    study_id=arguments.get("study_id"),
                    offset=int(arguments.get("offset", 0)),
                    tail_bytes=int(arguments.get("tail_bytes", 65536)),
                    tail_lines=int(arguments["tail_lines"]) if arguments.get("tail_lines") is not None else 100,
                    state_dir=sdir,
                )
            if name == "looplab_runs":
                return cli.runs_cmd(
                    self.client,
                    study_id=arguments.get("study_id"),
                    active_only=bool(arguments.get("active", False)),
                    failed_only=bool(arguments.get("failed", False)),
                    show_all=bool(arguments.get("all", False)),
                    limit=int(arguments.get("limit", 25)),
                    include_stages=bool(arguments.get("stages", False)),
                    as_json=True,
                )
            if name == "looplab_leaderboard":
                ws = Path(arguments["workspace"]).resolve() if arguments.get("workspace") else None
                return cli.leaderboard_cmd(
                    self.client,
                    study_id=arguments.get("study_id"),
                    anchor_ref=arguments.get("anchor"),
                    sort_by=arguments.get("sort_by"),
                    direction=arguments.get("direction"),
                    gate_ref=arguments.get("gate"),
                    include_partial_valid=bool(arguments.get("include_partial_valid", False)),
                    limit=int(arguments.get("limit", 30)),
                    workspace=ws,
                    as_json=True,
                )
            if name == "looplab_status":
                sid = arguments.get("study_id")
                detail = str(arguments.get("detail") or "meter")
                ws = Path(arguments["workspace"]).resolve() if arguments.get("workspace") else None
                req_args: dict[str, Any] = {"detail": detail}
                if sid:
                    req_args["study_id"] = sid
                st_rep = self.client.invoke("status", req_args)
                if st_rep.status >= 400:
                    return st_rep
                rep_st = cli.report_status_cmd(self.client, study_id=sid, workspace=ws, as_table=False)
                if rep_st.status < 400 and isinstance(st_rep.body, dict):
                    merged = dict(st_rep.body)
                    merged["reporting_debt"] = rep_st.body["reporting_debt"]
                    merged["pending_report_obligations"] = rep_st.body["pending_report_obligations"]
                    merged["report_stale"] = rep_st.body["report_stale"]
                    return Reply(st_rep.status, merged)
                return st_rep
            if name == "looplab_report_record":
                ws = Path(arguments["workspace"]).resolve() if arguments.get("workspace") else None
                sdir = Path(arguments["state_dir"]).resolve() if arguments.get("state_dir") else None
                val_path = (
                    Path(str(arguments["validation_report"])).resolve()
                    if arguments.get("validation_report") else None
                )
                return cli.report_record_cmd(
                    self.client,
                    study_id=arguments.get("study_id"),
                    obligation_id=arguments.get("obligation_id"),
                    target_ref=arguments.get("target_ref"),
                    connector_id=arguments.get("connector_id"),
                    version=arguments.get("version"),
                    attempt_ids=arguments.get("attempt_ids"),
                    validation_report_path=val_path,
                    validation_passed=arguments.get("validation_passed"),
                    run_validator=bool(arguments.get("run_validator", False)),
                    evidence_ref=arguments.get("evidence_ref"),
                    published_at_utc=arguments.get("published_at_utc"),
                    notes=arguments.get("notes"),
                    workspace=ws,
                    state_dir=sdir,
                )
        except Exception as exc:  # noqa: BLE001 — return structured error to MCP caller
            return Reply(422, {"error": {"code": "INVALID_REQUEST", "message": str(exc), "retryable": False}})
        return Reply(404, {"error": {"code": "INVALID_REQUEST", "message": f"Unknown helper {name!r}"}})

    def handle(self, request: object) -> dict[str, object] | None:
        if not isinstance(request, dict):
            return _error(None, -32600, "Invalid Request")
        request_id = request.get("id")
        use_id = type(request_id) in {str, int} or request_id is None
        method = request.get("method")
        if request.get("jsonrpc") != "2.0" or not isinstance(method, str) or not use_id:
            return _error(request_id if use_id else None, -32600, "Invalid Request")
        if "id" not in request:
            return None
        params = request.get("params", {})
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Invalid params")
        if method == "initialize":
            version = params.get("protocolVersion")
            result = {
                "protocolVersion": version if version in _VERSIONS else _VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "looplab", "version": SCHEMA_VERSION},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            tools = list(mcp_tools())
            if self.include_helpers:
                tools.extend(_HELPER_TOOLS)
            result = {"tools": tools}
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments", {})
            allowed_helpers = _HELPER_TOOL_NAMES if self.include_helpers else frozenset()
            if not isinstance(name, str) or (name not in _TOOLS and name not in allowed_helpers) or not isinstance(
                arguments, dict
            ):
                return _error(request_id, -32602, "Unknown tool or invalid tool arguments")
            if name in allowed_helpers:
                reply = self._call_helper(name, arguments)
            else:
                call_args = dict(arguments)
                allow_empty = bool(call_args.pop("allow_empty_contracts", False))
                proto = call_args.get("protocol")
                if (
                    name == "start"
                    and "create_spec" in call_args
                    and not allow_empty
                    and (proto is None or isinstance(proto, dict))
                    and not (proto or {}).get("eval_contracts")
                ):
                    reply = Reply(422, {"error": {
                        "code": "INVALID_REQUEST",
                        "message": (
                            "Study creation requires at least one eval_contracts entry "
                            "(pass allow_empty_contracts=true to explicitly create a study without eval_contracts)"
                        ),
                        "retryable": False,
                    }})
                else:
                    reply = self.client.invoke(name, call_args, prepare=False)
            try:
                body = canonical_json(reply.body).decode()
            except (TypeError, ValueError, RecursionError):
                return _error(request_id, -32603, "Tool response could not be encoded")
            result = {
                "content": [{"type": "text", "text": body}],
                "structuredContent": reply.body,
                "isError": reply.status >= 400,
            }
        else:
            return _error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def handle_line(self, line: str) -> dict[str, object] | None:
        try:
            if len(line.encode("utf-8")) > MAX_COMMAND_BYTES:
                return _error(None, -32600, "Request too large")
            request = json.loads(line)
            canonical_json(request)
        except (ValueError, RecursionError):
            return _error(None, -32700, "Parse error")
        return self.handle(request)

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        source, target = stdin or sys.stdin, stdout or sys.stdout
        while line := source.readline(MAX_COMMAND_BYTES + 1):
            if len(line) > MAX_COMMAND_BYTES and not line.endswith("\n"):
                tail = line
                while tail and not tail.endswith("\n"):
                    tail = source.readline(MAX_COMMAND_BYTES + 1)
                response = _error(None, -32600, "Request too large")
            else:
                response = self.handle_line(line)
            if response is not None:
                target.write(canonical_json(response).decode() + "\n")
                target.flush()


def main() -> int:
    from looplab.clients.cli import client_from_environment

    MCPServer(client_from_environment()).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
