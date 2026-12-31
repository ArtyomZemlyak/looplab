"""Local FastAPI control plane. Command routes and OpenAPI come from the protocol."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from hmac import compare_digest
from ipaddress import ip_address
import errno
import fcntl
import json
import os
import stat
from pathlib import Path
import signal
import socket
import sys
import time
from threading import current_thread, main_thread
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import Response

from looplab.adapters.isolation.owner_auth import _peer_uid
from looplab.clients.sdk import (
    MAX_COMMAND_BYTES, OWNER_HEADER, WORKER_HEADER, Reply, dispatch, json_object,
)
from looplab.protocol.commands import COMMANDS, StatusCommand
from looplab.protocol.dto import AccessContext, Cursor, StageState, canonical_json, content_digest
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.protocol.schema_gen import openapi_schema

if TYPE_CHECKING:
    from looplab.core.service import KernelService


_READONLY_EXACT_PATHS = frozenset({
    "/api/overview", "/api/pipeline", "/api/health", "/api/approvals",
    "/api/knowledge", "/api/telemetry", "/api/compare", "/api/runs", "/api/leaderboard",
})
_READONLY_PREFIX_PATHS = ("/api/attempts/", "/api/knowledge/")


def _is_loopback_client(request: Request) -> bool:
    client = request.client
    if client is None or not client.host:
        return False
    host = client.host
    if host == "testclient":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _is_readonly_route(request: Request) -> bool:
    if request.method not in {"GET", "HEAD"}:
        return False
    path = request.url.path
    return path in _READONLY_EXACT_PATHS or path.startswith(_READONLY_PREFIX_PATHS)


class HeaderAuth:
    """Resolve server-configured credentials to immutable, scoped principals."""

    def __init__(
        self, *, owners: Mapping[str, AccessContext] | None = None, workers: Mapping[str, AccessContext] | None = None,
        unix_owners: Mapping[int, AccessContext] | None = None,
        readonly_loopback_access: AccessContext | None = None,
    ) -> None:
        self.owners = tuple((token.encode(), access) for token, access in (owners or {}).items())
        self.workers = tuple((token.encode(), access) for token, access in (workers or {}).items())
        self.unix_owners = dict(unix_owners or {})
        self.readonly_loopback_access = readonly_loopback_access
        if set(owners or {}) & set(workers or {}) or any(
            not token or not access.principal_id or not access.namespace_id or not access.session_id
            or ((access.role == "owner") != owner)
            for owner, grants in ((True, self.owners), (False, self.workers)) for token, access in grants
        ) or any(
            type(uid) is not int or uid < 0
            or not access.principal_id or not access.namespace_id or not access.session_id
            or access.role != "owner"
            for uid, access in self.unix_owners.items()
        ):
            raise ValueError("Credentials require distinct tokens and authenticated role-bound sessions")

    def __call__(self, request: Request) -> AccessContext:
        owner = request.headers.getlist(OWNER_HEADER)
        worker = request.headers.getlist(WORKER_HEADER)
        auth_headers = request.headers.getlist("authorization")
        bearer_tokens: list[str] = []
        for header_val in auth_headers:
            parts = header_val.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
                bearer_tokens.append(parts[1].strip())
            else:
                raise ProtocolError(ErrorCode.UNAUTHENTICATED, "Unsupported Authorization header format")
        if not owner and not worker and not bearer_tokens:
            peer_uid = request.scope.get("looplab.peer_uid")
            if type(peer_uid) is int and peer_uid in self.unix_owners:
                return self.unix_owners[peer_uid]
            if (
                self.readonly_loopback_access is not None
                and _is_loopback_client(request)
                and _is_readonly_route(request)
            ):
                return self.readonly_loopback_access
        if len(owner) + len(worker) + len(bearer_tokens) == 1:
            if bearer_tokens:
                token = bearer_tokens[0].encode()
                matched = None
                for expected, access in (*self.owners, *self.workers):
                    if compare_digest(expected, token):
                        matched = access
                if matched is not None:
                    return matched
            else:
                token = (owner or worker)[0].encode()
                matched = None
                for expected, access in (self.owners if owner else self.workers):
                    if compare_digest(expected, token):
                        matched = access
                if matched is not None:
                    return matched
        raise ProtocolError(ErrorCode.UNAUTHENTICATED, "A valid control-plane credential is required")


def json_response(body: object, status: int = 200) -> Response:
    return Response(canonical_json(body), status_code=status, media_type="application/json",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


async def read_arguments(request: Request) -> dict[str, Any]:
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_COMMAND_BYTES:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Request exceeds the command size limit")
            body.extend(chunk)
    except ClientDisconnect as error:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Request body was interrupted") from error
    return json_object(bytes(body))


def resolve_stage_log_file(
    service: KernelService, state_dir: str | Path | None, invocation_key: str,
) -> Path | None:
    custody = getattr(service.compute, "_custody", None)
    proc_dir: Path | None = getattr(custody, "path", None)
    if proc_dir is None and state_dir:
        proc_dir = Path(str(state_dir)) / "processes"
    if proc_dir is None or not Path(proc_dir).is_dir():
        return None
    candidate = Path(proc_dir) / (content_digest(invocation_key) + ".log")
    if candidate.is_symlink() or not candidate.is_file():
        return None
    return candidate


def read_attempt_stage_logs(
    service: KernelService,
    actor: AccessContext,
    attempt_id: str,
    *,
    state_dir: str | Path | None = None,
    stage_id: str | None = None,
    study_id: str | None = None,
    offset: int = 0,
    tail_bytes: int = 65536,
    tail_lines: int | None = None,
) -> dict[str, Any]:
    """Resolve an attempt (exact ID, arm name, or unique >=6-char prefix) and read its stage log safely."""
    if actor.role != "owner" and "read:attempt_evidence" not in actor.capabilities:
        raise ProtocolError(
            ErrorCode.FORBIDDEN_CAPABILITY,
            "Reading raw stage logs requires owner or read:attempt_evidence capability",
        )
    bounded_tail = max(1024, min(262144, int(tail_bytes)))
    token = str(attempt_id or "").strip()
    explicit_study = study_id
    if ":" in token and not explicit_study:
        lhs, _, rhs = token.partition(":")
        if lhs.strip() and rhs.strip():
            explicit_study = lhs.strip()
            token = rhs.strip()
    if not token:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Attempt identifier must be non-empty")

    full = service.status(StatusCommand(explicit_study, "full"), actor)
    exps_by_id = {row.experiment_id: row for row in full.experiments}
    pool = list(full.attempts)

    matched_row = next((item for item in pool if item.attempt_id == token), None)
    if matched_row is None:
        by_arm = [
            item for item in pool
            if (exps_by_id.get(item.experiment_id).arm_name if item.experiment_id in exps_by_id else "") == token
            and item.attempt_kind != "eval"
        ]
        if by_arm:
            matched_row = max(by_arm, key=lambda r: (r.attempt_no, r.attempt_id))
    if matched_row is None and len(token) >= 6:
        pref = [
            item for item in pool
            if item.attempt_id.startswith(token)
            or item.attempt_id.removeprefix("observed-").startswith(token)
            or (exps_by_id.get(item.experiment_id).arm_name if item.experiment_id in exps_by_id else "") == token
        ]
        if len(pref) == 1:
            matched_row = pref[0]
        elif len(pref) > 1:
            sample = ", ".join(r.attempt_id for r in pref[:5])
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                f"Ambiguous attempt prefix {token!r} matches {len(pref)} attempts ({sample})",
            )
    if matched_row is None:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Attempt {attempt_id!r} is unavailable")

    resolved_aid = matched_row.attempt_id
    att_stages = [st for st in full.stages if st.attempt_id == resolved_aid]
    if stage_id:
        candidates = [st for st in att_stages if st.stage_id == stage_id]
        if not candidates:
            avail = sorted({st.stage_id for st in att_stages})
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                f"Stage {stage_id!r} not found on attempt {resolved_aid!r} (available: {avail})",
            )
        chosen = max(candidates, key=lambda s: s.run_no)
    else:
        if not att_stages:
            return {
                "attempt_id": resolved_aid, "study_id": matched_row.study_id, "stage_id": stage_id,
                "offset": 0, "next_offset": 0, "size_bytes": 0, "truncated": False,
                "last_log_age_s": None, "text": "",
            }

        def _stage_rank(st: Any) -> tuple[int, int, int, str]:
            is_active = int(st.state in {StageState.RUNNING, StageState.STARTING})
            is_failed = int(st.state in {StageState.FAILED, StageState.CRASHED})
            has_remote = callable(has_route_fn := getattr(service.compute, "has_route", None)) and bool(
                has_route_fn(st.invocation_key)
            )
            has_file = int(resolve_stage_log_file(service, state_dir, st.invocation_key) is not None or has_remote)
            is_settled_ok = int(st.state == StageState.SUCCEEDED)
            priority_bucket = (
                3 if is_active else (2 if is_failed else (1 if (has_file or is_settled_ok) else 0))
            )
            return (priority_bucket, has_file, int(st.run_no), st.finished_at_utc.isoformat() if st.finished_at_utc else "")

        chosen = max(att_stages, key=_stage_rank)

    log_file = resolve_stage_log_file(service, state_dir, chosen.invocation_key)
    ext_ckpt = chosen.external_checkpoint if isinstance(chosen.external_checkpoint, Mapping) else {}
    timed_out = bool(ext_ckpt.get("timed_out"))
    settlement_error = str(ext_ckpt["settlement_error"]) if ext_ckpt.get("settlement_error") else None
    preparation_error = str(ext_ckpt["preparation_error"]) if ext_ckpt.get("preparation_error") else None
    exit_code = chosen.exit_code
    if log_file is not None:
        res_file = log_file.with_suffix(".result")
        if res_file.is_file() and not res_file.is_symlink():
            with suppress(OSError, ValueError):
                res_doc = json.loads(res_file.read_bytes())
                if isinstance(res_doc, Mapping):
                    if res_doc.get("timed_out") is True:
                        timed_out = True
                    if exit_code is None and type(res_doc.get("exit_code")) is int:
                        exit_code = int(res_doc["exit_code"])

    if log_file is None:
        read_logs_fn = getattr(service.compute, "read_logs", None)
        if callable(read_logs_fn):
            remote_log = read_logs_fn(
                chosen.invocation_key,
                tail=tail_lines,
                offset=offset,
                max_bytes=bounded_tail,
            )
            if isinstance(remote_log, Mapping):
                rem_exit = exit_code if exit_code is not None else remote_log.get("exit_code")
                rem_timed = timed_out or bool(remote_log.get("timed_out"))
                return {
                    "attempt_id": resolved_aid,
                    "study_id": matched_row.study_id,
                    "stage_id": chosen.stage_id,
                    "invocation_key": chosen.invocation_key,
                    "state": chosen.state.value,
                    "exit_code": rem_exit,
                    "timed_out": rem_timed,
                    "offset": int(remote_log.get("offset", 0)),
                    "next_offset": int(remote_log.get("next_offset", 0)),
                    "size_bytes": int(remote_log.get("size_bytes", 0)),
                    "truncated": bool(remote_log.get("truncated", False)),
                    "last_log_age_s": remote_log.get("last_log_age_s"),
                    "settlement_error": settlement_error,
                    "preparation_error": preparation_error,
                    "text": str(remote_log.get("text") or ""),
                }
        return {
            "attempt_id": resolved_aid,
            "study_id": matched_row.study_id,
            "stage_id": chosen.stage_id,
            "invocation_key": chosen.invocation_key,
            "state": chosen.state.value,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "offset": 0,
            "next_offset": 0,
            "size_bytes": 0,
            "truncated": False,
            "last_log_age_s": None,
            "settlement_error": settlement_error,
            "preparation_error": preparation_error,
            "text": "",
        }
    try:
        st_stat = log_file.stat()
        size = int(st_stat.st_size)
        age_s = round(max(0.0, time.time() - float(st_stat.st_mtime)), 1)
        with log_file.open("rb") as stream:
            if offset > 0:
                start_pos = min(size, max(0, int(offset)))
                stream.seek(start_pos)
                chunk = stream.read(bounded_tail)
                truncated = False
            else:
                start_pos = max(0, size - bounded_tail)
                stream.seek(start_pos)
                chunk = stream.read(bounded_tail)
                truncated = start_pos > 0
        next_pos = start_pos + len(chunk)
        text = chunk.decode("utf-8", errors="replace")
        if tail_lines is not None and int(tail_lines) > 0 and offset <= 0:
            all_lines = text.splitlines()
            limit_n = int(tail_lines)
            if len(all_lines) > limit_n:
                has_trailing_nl = text.endswith("\n")
                text = "\n".join(all_lines[-limit_n:]) + ("\n" if has_trailing_nl else "")
                truncated = True
    except OSError as exc:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Unable to read stage log: {exc}") from exc
    return {
        "attempt_id": resolved_aid,
        "study_id": matched_row.study_id,
        "stage_id": chosen.stage_id,
        "invocation_key": chosen.invocation_key,
        "state": chosen.state.value,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "offset": start_pos,
        "next_offset": next_pos,
        "size_bytes": size,
        "truncated": truncated,
        "last_log_age_s": age_s,
        "settlement_error": settlement_error,
        "preparation_error": preparation_error,
        "text": text,
    }


def evaluate_verdict_on_service(
    service: KernelService,
    actor: AccessContext,
    *,
    attempt_ref: str,
    gate_spec: Mapping[str, object],
    study_id: str | None = None,
    vs: str | None = None,
    record: bool = False,
    on_fail: str = "INCONCLUSIVE",
    summary: str | None = None,
) -> Reply:
    """Evaluate a gate specification server-side and optionally record receipt + verdict in authority CAS."""
    from hashlib import sha256

    from looplab.core.policy import validate_gate_spec
    from looplab.protocol.dto import BlobPut, to_wire
    from looplab.runtime.compare import compare_attempts

    if record and actor.role != "owner":
        raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Recording a scientific verdict requires owner credentials")
    if not isinstance(gate_spec, Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "gate_spec must be a JSON object")
    try:
        validate_gate_spec(gate_spec)
    except ValueError as exc:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, str(exc)) from exc

    need_full = (vs is not None and ":" in vs) or (":" in attempt_ref) or study_id is None
    snap_dto = service.status(StatusCommand(None if need_full else study_id, "full"), actor)
    snap = to_wire(snap_dto)
    comp = compare_attempts(
        snap, [attempt_ref], anchor_ref=vs, default_study_id=study_id, gate_spec=gate_spec,
    )
    rows = comp.get("rows") or ()
    if not rows:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Attempt {attempt_ref!r} not found for gate evaluation")
    target_row = rows[0]
    resolved_aid = str(target_row["attempt_id"])
    resolved_study = str(target_row["study_id"])
    gate_eval = dict(target_row["gate_evaluation"])
    status = str(gate_eval["status"])

    out_body: dict[str, Any] = {
        "schema": "looplab.gate_receipt/v1",
        "study_id": resolved_study,
        "attempt_id": resolved_aid,
        "arm_name": target_row.get("arm_name"),
        "anchor": comp.get("anchor"),
        "gate_evaluation": gate_eval,
        "comparability_warnings": comp.get("comparability_warnings", []),
        "recorded_verdict": False,
    }
    if not record:
        return Reply(200, out_body)

    if status == "MISSING":
        return Reply(422, {
            **out_body,
            "error": {
                "code": "ADMISSION_REFUSED",
                "message": (
                    f"Gate {gate_eval.get('gate_id')!r} evaluated to MISSING on {resolved_aid!r}; "
                    "run missing evaluation contract(s) before recording a scientific verdict."
                ),
                "retryable": False,
            },
        })

    raw_receipt = canonical_json({
        "schema": "looplab.gate_receipt/v1",
        "study_id": resolved_study,
        "attempt_id": resolved_aid,
        "gate_evaluation": gate_eval,
    })
    receipt_sha = sha256(raw_receipt).hexdigest()
    if service.artifacts is None:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Server artifact store is unavailable for gate_receipt")
    service.artifacts.put(
        BlobPut(media_type="application/json", size_bytes=len(raw_receipt), expected_sha256=receipt_sha),
        (raw_receipt,),
        actor,
    )

    study_snap = to_wire(service.status(StatusCommand(resolved_study, "full"), actor))
    study_obj = next((s for s in study_snap.get("studies", ()) if s["study_id"] == resolved_study), None)
    att_obj = next((a for a in study_snap.get("attempts", ()) if a["attempt_id"] == resolved_aid), None)
    if study_obj is None or att_obj is None:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Attempt {resolved_aid!r} is unavailable in {resolved_study!r}")
    fences = {
        name: study_obj[name]
        for name in ("protocol_rev", "driver_term")
        if type(study_obj.get(name)) is int and study_obj[name] > 0
    }
    art_req = {
        "study_id": resolved_study,
        "kind": "artifact",
        **fences,
        "idempotency_key": f"gate-art-{resolved_study}-{resolved_aid}-{receipt_sha[:16]}",
        "payload": {
            "artifact": {"sha256": receipt_sha},
            "fact_ref": receipt_sha,
        },
    }
    art_rep = dispatch(service, actor, "submit", art_req)
    if art_rep.status >= 400:
        return art_rep

    # Refresh study fences if SubmitArtifact advanced protocol/driver state
    study_snap_2 = to_wire(service.status(StatusCommand(resolved_study, "full"), actor))
    study_obj_2 = next((s for s in study_snap_2.get("studies", ()) if s["study_id"] == resolved_study), study_obj)
    fences_2 = {
        name: study_obj_2[name]
        for name in ("protocol_rev", "driver_term")
        if type(study_obj_2.get(name)) is int and study_obj_2[name] > 0
    }
    raw_decision = "GO" if status == "PASS" else str(on_fail).upper()
    sci_decision = "INCONCLUSIVE" if raw_decision == "PIVOT" else raw_decision
    ev_refs = list(dict.fromkeys([*(att_obj.get("evidence_refs") or ()), receipt_sha]))
    layer_b_total = int(gate_eval.get("layer_b_total") or 0)
    layer_suffix = (
        f"Layer A: {gate_eval.get('layer_a_passed', 0)}/{gate_eval.get('layer_a_total', 0)}, "
        f"Layer B: {gate_eval.get('layer_b_passed', 0)}/{layer_b_total}; "
        if layer_b_total > 0
        else ""
    )
    auto_summary = summary or (
        f"Gate {gate_eval.get('gate_id')} {status} "
        f"({layer_suffix}pass={gate_eval.get('passed_count')}, fail={gate_eval.get('failed_count')})"
    )
    v_payload: dict[str, Any] = {
        "attempt_id": resolved_aid,
        "scientific_assessment": sci_decision,
        "implementation_assessment": "CLEAN",
        "summary": auto_summary,
        "evidence_refs": ev_refs,
    }
    if raw_decision == "PIVOT":
        v_payload["tactical_decision"] = "PIVOT"
    v_req: dict[str, Any] = {
        "study_id": resolved_study,
        "kind": "verdict",
        **fences_2,
        "payload": v_payload,
    }
    v_req["idempotency_key"] = "verdict-gate-" + content_digest(v_req)
    v_rep = dispatch(service, actor, "submit", v_req)
    if v_rep.status >= 400:
        return v_rep
    out_body["recorded_verdict"] = True
    out_body["decision"] = raw_decision
    out_body["gate_receipt_ref"] = receipt_sha
    out_body["verdict_response"] = v_rep.body
    return Reply(200, out_body)


def create_app(service: KernelService, *, auth: HeaderAuth | None = None) -> FastAPI:
    app = FastAPI(title="LoopLab", openapi_url="/openapi.json", docs_url=None, redoc_url=None)
    app.openapi = openapi_schema
    app.state.auth = auth if auth is not None else HeaderAuth()

    @app.exception_handler(ProtocolError)
    async def protocol_error(request: Request, error: ProtocolError) -> Response:
        reply = Reply.refusal(error)
        return json_response(reply.body, reply.status)

    @app.exception_handler(RequestValidationError)
    async def invalid_parameters(request: Request, error: RequestValidationError) -> Response:
        return await protocol_error(request, ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid request parameters"))

    _readonly_verbs = frozenset({"status", "inspect", "guide", "explain"})

    def bind(verb: str) -> Callable[[Request], Awaitable[Response]]:
        async def route(request: Request) -> Response:
            access = app.state.auth(request)
            arguments = await read_arguments(request)
            reply = await run_in_threadpool(dispatch, service, access, verb, arguments)
            if verb not in _readonly_verbs and reply.status < 400:
                on_mutation = getattr(app.state, "on_mutation", None)
                if callable(on_mutation):
                    on_mutation()
            return json_response(reply.body, reply.status)

        return route

    for verb in COMMANDS:
        app.add_api_route(f"/v1/{verb}", bind(verb), methods=["POST"], name=verb)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> Response:
        return json_response({"ok": True})

    @app.get("/api/health", include_in_schema=False)
    def health(request: Request) -> Response:
        app.state.auth(request)
        pack_errors = list(getattr(app.state, "external_pack_errors", ()))
        store_health = service.authority.health()
        from looplab import __version__ as ll_version

        body: dict[str, object] = {
            "ok": not pack_errors,
            "version": ll_version,
            "publisher_configured": service.publisher is not None,
            "store_incarnation_id": store_health.store_incarnation_id,
            "external_pack_errors": pack_errors,
        }
        state_dir = getattr(app.state, "state_dir", None)
        if state_dir is not None:
            body["state_dir"] = str(state_dir)
        workspace = getattr(app.state, "workspace", None)
        if workspace is not None:
            body["workspace"] = str(workspace)
        return json_response(body)

    @app.get("/api/attempts/{attempt_id}/logs", include_in_schema=False)
    def attempt_logs(
        request: Request,
        attempt_id: str,
        stage_id: str | None = None,
        study_id: str | None = None,
        offset: int = 0,
        tail_bytes: int = 65536,
        tail_lines: int | None = None,
    ) -> Response:
        actor = app.state.auth(request)
        raw_sdir = getattr(app.state, "state_dir", None)
        payload = read_attempt_stage_logs(
            service,
            actor,
            attempt_id,
            state_dir=raw_sdir,
            stage_id=stage_id,
            study_id=study_id,
            offset=offset,
            tail_bytes=tail_bytes,
            tail_lines=tail_lines,
        )
        return json_response(payload)

    @app.get("/api/events", include_in_schema=False)
    def events(request: Request, after: int = 0, limit: int = 100) -> Response:
        access = app.state.auth(request)
        if access.role != "owner" and "read_events" not in access.capabilities:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "This principal cannot read the event feed")
        if after < 0 or not 1 <= limit <= 500:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Use a nonnegative cursor and a page size between 1 and 500")
        return json_response(service.authority.events(Cursor(after), limit, access))

    @app.get("/api/workers", include_in_schema=False)
    def list_workers(request: Request, refresh: bool = True) -> Response:
        access = app.state.auth(request)
        if access.role != "owner":
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Listing remote workers requires owner credentials")
        compute = service.compute
        list_fn = getattr(compute, "list_workers", None)
        workers = list_fn(refresh=bool(refresh)) if callable(list_fn) else []
        local_enabled = bool(getattr(compute, "local_enabled", compute is not None))
        return json_response({"ok": True, "local_enabled": local_enabled, "workers": workers})

    @app.post("/api/workers", include_in_schema=False)
    async def attach_worker(request: Request) -> Response:
        access = app.state.auth(request)
        if access.role != "owner":
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Attaching remote workers requires owner credentials")
        arguments = await read_arguments(request)
        compute = service.compute
        register_fn = getattr(compute, "register_worker", None)
        if not callable(register_fn):
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST, "Active compute backend does not support dynamic remote workers",
            )
        url = str(arguments.get("url") or "").strip()
        if not url:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Worker registration requires a non-empty url")
        raw_token = str(arguments.get("token") or "").strip()
        if not raw_token:
            raw_token = str(
                getattr(app.state, "worker_token", None)
                or os.getenv("LOOPLAB_REMOTE_WORKER_TOKEN", "")
                or os.getenv("LOOPLAB_WORKER_TOKEN", "")
            ).strip()
        if not raw_token:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Worker registration requires a non-empty token")
        raw_host_id = str(arguments.get("host_id") or "").strip()
        raw_token_file = str(arguments.get("token_file") or "").strip() or None
        verify = bool(arguments.get("verify", True))

        def _register() -> dict[str, Any]:
            resolved_host_id = raw_host_id
            if not resolved_host_id:
                from looplab.adapters.compute.remote_worker import RemoteHTTPComputeBackend

                probe = RemoteHTTPComputeBackend(url=url, token=raw_token, host_id="probe")
                health = probe.health()
                resolved_host_id = str(health.get("host_id") or "").strip()
                if not resolved_host_id:
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Unable to determine host_id from remote worker")
            try:
                try:
                    return register_fn(
                        url=url,
                        token=raw_token,
                        host_id=resolved_host_id,
                        verify=verify,
                        token_file=raw_token_file,
                    )
                except TypeError:
                    return register_fn(url=url, token=raw_token, host_id=resolved_host_id, verify=verify)
            except ValueError as exc:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, str(exc)) from exc

        worker_info = await run_in_threadpool(_register)
        on_mutation = getattr(app.state, "on_mutation", None)
        if callable(on_mutation):
            on_mutation()
        return json_response({"ok": True, "worker": worker_info})

    @app.delete("/api/workers/{host_id}", include_in_schema=False)
    def detach_worker(request: Request, host_id: str) -> Response:
        access = app.state.auth(request)
        if access.role != "owner":
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Detaching remote workers requires owner credentials")
        compute = service.compute
        unregister_fn = getattr(compute, "unregister_worker", None)
        if not callable(unregister_fn):
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST, "Active compute backend does not support dynamic remote workers",
            )
        removed = bool(unregister_fn(host_id))
        on_mutation = getattr(app.state, "on_mutation", None)
        if callable(on_mutation):
            on_mutation()
        return json_response({"ok": True, "host_id": host_id, "removed": removed})

    @app.post("/api/workers/prune", include_in_schema=False)
    async def prune_remote_workers(request: Request) -> Response:
        access = app.state.auth(request)
        if access.role != "owner":
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Pruning remote workers requires owner credentials")
        arguments = await read_arguments(request)
        prune_fn = getattr(service.compute, "prune_workers", None)
        if not callable(prune_fn):
            return json_response({"ok": True, "workers": {}})
        keep_last = max(0, int(arguments.get("keep_last", 4)))
        keep_failed = bool(arguments.get("keep_failed", True))
        keep_cas_last = max(1, int(arguments.get("keep_cas_last", 16)))
        protected_set: set[str] = set()
        raw_prot = arguments.get("protected_invocations")
        if isinstance(raw_prot, (list, tuple)):
            for item in raw_prot:
                if isinstance(item, str) and item.strip():
                    protected_set.add(item.strip())
        with suppress(Exception):
            snap = service.status(StatusCommand(None, "full"), access)
            if not isinstance(snap, Mapping):
                term_att = {
                    "SUCCEEDED", "REUSED", "FAILED", "CRASHED", "CANCELLED", "SUPERSEDED",
                }
                term_stg = {
                    "SUCCEEDED", "REUSED", "FAILED", "CRASHED", "CANCELLED", "TIMED_OUT", "SKIPPED",
                }
                active_atts = {
                    a.attempt_id for a in snap.attempts if a.state.value not in term_att
                }
                for st in snap.stages:
                    if (
                        st.attempt_id in active_atts
                        or st.state.value not in term_stg
                        or not st.termination_confirmed
                        or st.release_pending
                    ):
                        protected_set.add(st.invocation_key)
        protected_invocations = sorted(protected_set)
        results = await run_in_threadpool(
            lambda: prune_fn(
                keep_last=keep_last,
                keep_failed=keep_failed,
                keep_cas_last=keep_cas_last,
                protected_invocations=protected_invocations,
            ),
        )
        return json_response({"ok": True, "workers": results})

    @app.post("/api/verdict/evaluate", include_in_schema=False)
    async def verdict_evaluate_route(request: Request) -> Response:
        actor = app.state.auth(request)
        arguments = await read_arguments(request)
        attempt_ref = str(arguments.get("attempt_ref") or arguments.get("attempt_id") or "").strip()
        if not attempt_ref:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "verdict evaluate requires attempt_ref")
        gate_spec = arguments.get("gate_spec")
        if not isinstance(gate_spec, Mapping):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "verdict evaluate requires a gate_spec object")
        study_id = str(arguments["study_id"]).strip() if arguments.get("study_id") else None
        vs = str(arguments["vs"]).strip() if arguments.get("vs") else None
        record = bool(arguments.get("record", False))
        on_fail = str(arguments.get("on_fail") or "INCONCLUSIVE")
        summary = str(arguments["summary"]) if arguments.get("summary") else None
        reply = await run_in_threadpool(
            lambda: evaluate_verdict_on_service(
                service,
                actor,
                attempt_ref=attempt_ref,
                gate_spec=gate_spec,
                study_id=study_id,
                vs=vs,
                record=record,
                on_fail=on_fail,
                summary=summary,
            ),
        )
        if record and reply.status < 400:
            on_mutation = getattr(app.state, "on_mutation", None)
            if callable(on_mutation):
                on_mutation()
        return json_response(reply.body, reply.status)

    return app


def validate_tcp(host: str, port: int, cert: str | None, key: str | None, allow_http: bool) -> None:
    try:
        address = ip_address(host)
    except ValueError as error:
        raise ValueError("TCP requires a loopback address and valid port") from error
    if not address.is_loopback or not 1 <= port <= 65535:
        raise ValueError("TCP requires a loopback address and valid port")
    if bool(cert) != bool(key):
        raise ValueError("TLS requires both a certificate and a private key")
    if not cert and not allow_http:
        raise ValueError("TCP requires TLS (--cert/--key) or explicit --allow-loopback-http with a token")


def serve(
    app: FastAPI, *, host: str = "127.0.0.1", port: int = 8765, unix_socket: str | None = None,
    certificate: str | None = None, private_key: str | None = None,
    tcp: bool = False, allow_loopback_http: bool = False,
) -> None:
    """Bind to loopback or a Unix endpoint with owner-only filesystem permissions."""
    import uvicorn

    class ControlPlaneServer(uvicorn.Server):
        @contextmanager
        def capture_signals(self) -> Iterator[None]:
            # Let the caller close the runtime and unlink the socket after graceful shutdown.
            if current_thread() is not main_thread():
                yield
                return
            previous = {sig: signal.signal(sig, self.handle_exit) for sig in (signal.SIGINT, signal.SIGTERM)}
            try:
                yield
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)

    from contextlib import ExitStack
    from uvicorn.protocols.http.h11_impl import H11Protocol

    tcp = tcp or not unix_socket or allow_loopback_http
    if tcp:
        validate_tcp(host, port, certificate, private_key, allow_loopback_http)
        auth = getattr(app.state, "auth", None)
        if not isinstance(auth, HeaderAuth) or not (auth.owners or auth.workers):
            raise ProtocolError(ErrorCode.UNAUTHENTICATED, "TCP requires configured token authentication")
    if unix_socket and (certificate or private_key or not hasattr(socket, "SO_PEERCRED")):
        raise ValueError("Unix sockets require peer credentials and a separate listener from TLS")
    server_uid = os.getuid()

    class OwnerPeerProtocol(H11Protocol):
        _connection_accepted = False

        def connection_made(self, transport) -> None:
            peer = transport.get_extra_info("socket")
            if peer is None or peer.family not in {socket.AF_UNIX, socket.AF_INET, socket.AF_INET6}:
                transport.close()
                return
            if peer.family == socket.AF_UNIX:
                try:
                    if _peer_uid(peer) != server_uid:
                        transport.close()
                        return
                except OSError:
                    transport.close()
                    return
                # H11Protocol owns a per-connection ASGI callable, including keep-alive requests.
                original = self.app

                async def authorized(scope, receive, send) -> None:
                    await original({**scope, "looplab.peer_uid": server_uid}, receive, send)

                self.app = authorized
            self._connection_accepted = True
            super().connection_made(transport)

        def data_received(self, data: bytes) -> None:
            if not self._connection_accepted:
                return
            super().data_received(data)

    with ExitStack() as stack:
        listeners = []
        addresses = []
        if unix_socket:
            path = Path(unix_socket)
            stack.enter_context(_socket_lock(path))
            listener = stack.enter_context(socket.socket(socket.AF_UNIX))
            with suppress(OSError):
                os.fchmod(listener.fileno(), 0o600)
            listener.bind(str(path))
            os.chmod(path, 0o600)
            stack.callback(_unlink_socket, path, path.lstat())
            listeners.append(listener)
            addresses.append(f"unix={path}")
        if tcp:
            parsed_ip = ip_address(host)
            family = socket.AF_INET6 if parsed_ip.version == 6 else socket.AF_INET
            listener = stack.enter_context(socket.socket(family))
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((host, port))
            listeners.append(listener)
            url_host = f"[{host}]" if parsed_ip.version == 6 else host
            addresses.append(f"tcp={'https' if certificate else 'http'}://{url_host}:{port}")
        for listener in listeners:
            listener.listen(128)
        config = uvicorn.Config(app, host=host, port=port, loop="asyncio", http=OwnerPeerProtocol,
                                ws="none", ssl_certfile=certificate, ssl_keyfile=private_key)
        print("LoopLab listening", *addresses, file=sys.stderr, flush=True)
        ControlPlaneServer(config).run(sockets=listeners)


@contextmanager
def _socket_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ProtocolError(
                ErrorCode.RESOURCE_BUSY,
                f"Another LoopLab listener or recovery command holds {path}",
                retryable=True,
            ) from error
        try:
            identity = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if identity.st_uid != os.getuid() or not stat.S_ISSOCK(identity.st_mode):
                raise ValueError("Refusing to replace a non-owned Unix socket")
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(0.5)
                try:
                    client.connect(str(path))
                except OSError as error:
                    if error.errno != errno.ECONNREFUSED:
                        raise
                    _unlink_socket(path, identity)
                else:
                    raise ValueError("The Unix socket already has a live listener")
        yield
    finally:
        os.close(fd)


def _unlink_socket(path: Path, identity: os.stat_result) -> None:
    """Unlink the listener path if it still names the socket we bound."""
    try:
        current = path.lstat()
        if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
            path.unlink()
    except FileNotFoundError:
        return
