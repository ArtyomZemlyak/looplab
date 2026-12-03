"""Stdio MCP adapter over LoopLab's authenticated, durable HTTP API.

One domain API: MCP never writes events or reads server workspaces directly.
Domain operations use the same routes/command service as the UI. The stdio client
also retains original command/action requests in a private store on the CLIENT machine.
The external agent can discover live domain operations through OpenAPI.
"""
from __future__ import annotations

import json
import os
import re
import queue
import threading
import time
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import quote, unquote, urlencode, urlsplit

import httpx
from pydantic import StrictInt

from looplab.core.errors import ConfigRefusal
from looplab.core.jsonutil import strict_json_loads
from looplab.events.eventstore import EventStoreLockError, InterprocessLockContended
from looplab.harness.manifest import harness_manifest
from looplab.harness.phases import phase_catalog, phase_detail


MAX_RESPONSE_BYTES = 256 * 1024
MAX_CATALOG_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_WALL_SECONDS = 30.0
MAX_REQUEST_BYTES = 1024 * 1024
WRITE_RECOVERY_MESSAGE = (
    "API write acknowledgement unavailable; the server may already have accepted or applied it. "
    "Read original receipts and current state/checkpoints before retrying. For commands, use "
    "command_receipt with the original Idempotency-Key and generation; preserve the exact body/key. "
    "For other actions preserve their original action_id and exact body. Do not create a new key "
    "or action_id to recover a missing acknowledgement. No automatic retry was made."
)
MCP_INSTRUCTIONS = (
    "First: 1. start_run(task, key): run_id, generation, ui_url for the user. "
    "2. run_progress: next step. 3. submit_experiment; wait_for_next. "
    "LoopLab evaluates ready-made experiments; the external agent proposes candidates. "
    "Start with capabilities and connection_check, then read /state?observe_only=true, task, config and harness-contract. "
    "Call run_progress with the current generation; inspect source_health and checkpoints. "
    "Search phases and read phase_info before decisions. On reconnect, read command_receipt "
    "before retrying; preserve the exact payload and original key. Explicitly pause or finalize. "
    "Quiet logs do not prove agent or engine liveness. "
    "MCP Connected proves stdio only; use connection_check for live run reads. "
    "Client tool approval may still be required. Inspect isError/is_error, permission_denials and HTTP status; exit 0 is not an applied command receipt. "
    "Transport loss returns status=null. A write acknowledgement can also be unknown after 5xx, oversized or invalid JSON responses, even with HTTP 200. Inspect outcome/code and original receipts before any exact retry, never recover by inventing a new key. "
    "Typed progress/result/command reads verify the returned generation and command receipt ID; response_context_mismatch is unavailable evidence even at HTTP 200. Refresh state/original receipts before acting. "
    "Live operations/operation_schema discovery can also be unavailable. Check code/outcome before choosing routes; a failed catalog read is not an empty capability list. "
    "Follow enabled admission/finish obligations. A trainer exit is not terminal evaluation. "
    "For MCTS value reviews, retain the original expected_evidence_revision with estimates/action_id. Exact replay acknowledges the old batch; changing its revision is a conflict. Read the current complete batch and author a new action after reset. "
    "Exact decision/review retries restore original receipts, not current evidence approval. Refresh progress validity; superseded receipts require a new justified decision/review. HTTP 200 commands can be rejected: inspect receipt status/error. "
    "Incomplete decision/review sources refuse replay, writes and dependent obligations. Inspect progress source_health and ask the operator to recover the journal before retrying; the harness never repairs it or resumes work automatically. "
    "Hypothesis/selection reads and decision/review/hypothesis/verifier/value publications also require a healthy event prefix; incomplete/unavailable refusals name events.jsonl with available health diagnostics. Read progress for diagnostics, then resolve original requests explicitly after operator recovery. "
    "inject_node succeeded means admission, not training success. Inspect terminal status/results; read current-attempt logs before repairing a failure with a new child and command key. A failed parent has no measured score delta. "
    "After each terminal node and finalized run, call result_notices with the current generation and POST "
    "a brief interpretation in the user's language with receipt_id, evidence_token and a stable "
    "action_id; retry a lost response with the exact body. Scores come from LoopLab, not prose. "
    "Typed result pages also validate the version-1 envelope, paging and terminal receipt identities/numeric fields; invalid_result_page with HTTP 200 is unavailable, not empty results. Read again explicitly; no automatic repair/retry. On reconnect, follow result-notices.next_cursor for older receipts, preserving expected_generation; only publish missing current commentary. A changed cursor requires refreshing the latest page. "
    "Commentary executes no actions and never replaces checkpoints or report obligations. "
    "Keep original lesson/skill bodies and action IDs. Exact retries acknowledge stored actions without refreshing signatures, restoring retired support or granting promotion; fresh writes check current evidence. Shared/researcher/developer lesson roles are retained. Damaged event/knowledge sources and fresh completed knowledge reviews refuse with a named source. Inspect refusal health and request operator recovery; no automatic repair/resume. "
    "Typed command_receipt also verifies v1 status/terminal consistency, control event, sequence, error_code and retryable fields. Incomplete HTTP 200 means unavailable without body, not a command verdict. Read again explicitly; a terminal rejected/failed receipt or succeeded inject still does not prove completed training. "
    "Typed run_progress and connection_check validate critical progress fields, source completeness, explicit expansion/finish gates and pending counts. Missing fields are unavailable, not empty obligations. A structurally valid complete=false read retains source diagnostics; read success does not grant admission. Refresh explicitly; no automatic retry or work. "
    "The stdio client durably saves original command and supported semantic action POSTs before HTTP in its private client store. On reconnect use saved_commands/saved_command or saved_actions/saved_action, verify hashes, then read original server receipts and fresh progress/checkpoints/source_health before any explicit exact retry. Semantic actions include decisions/reviews, checkpoints, hypotheses, selection verify/values, lessons/skill-candidates, result commentary and upstream operations. Preserve all original action IDs and evidence revisions/tokens. Local records are unobserved intentions, not applied verdicts; an empty/missing client store proves no absence of server effects. Other API routes still require retaining originals yourself. Client storage failure returns not_sent for that invocation, without HTTP or automatic repair. "
    "A campaign of experiments stays in ONE run: submit_experiment pre-registers and injects; amend_protocol records experiment/task/files/budget changes with reason and diff (task/files need a paused, stopped engine); retry_node retries a failed setup as a new attempt; upload_per_query + compare_experiment give LoopLab's paired CIs and Holm — quote them; finish_run finalizes. Use campaign_supertask only when an incompatible task forces a new run. "
    "On an open UI connect without a credential; on a protected one use only the scoped harness credential. Owner-only workflows require the operator. "
    "To be woken while idle after `looplab agent-notify --codex`, report your Codex session once: PUT /api/runs/{run_id}/agent-notify {hook: codex, vars: {thread: <session id>}}. "
    "Between decisions, block on wait_for_next(after=<last id>) instead of polling: LoopLab "
    "derives node/stage/question/obligation/idle/GPU events itself. Order GPU work across runs "
    "with PUT /api/runs/{run_id}/gpu-gate (hold / start_after) instead of handoff scripts. "
    "Write code in the run, not in copies: code_worktree, edit and commit there, git merge "
    "nodes/n<id> to combine experiments, then submit_experiment(code_from={worktree}, parent_ids); "
    "a branch of your own goes in as code_from={git: {repo, ref}} (merged onto the run's base)."
)


def client_header() -> str:
    """`X-LoopLab-Client`: names the MCP client to the server. It is attribution, never a credential.

    The version comes from the installed metadata, not `looplab.__version__`: the harness package
    does not import the package root (`tests/test_package_layering.py`)."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return f"harness-mcp/{version('looplab')}"
    except PackageNotFoundError:     # a bare source tree on sys.path
        return "harness-mcp/0"


ANONYMOUS_401_MESSAGE = (
    "This LoopLab UI requires a credential (owner login is on), and harness-mcp runs without one. "
    "Ask the operator for a scoped LOOPLAB_HARNESS_TOKEN, set it in the MCP process environment "
    "and restart the MCP client. Never use LOOPLAB_UI_TOKEN here.")


class HarnessAPI:
    def __init__(self, url: str, token: str = "", *, transport=None, request_dir=None):
        self._stream_slots = threading.BoundedSemaphore(8)
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise ValueError("LOOPLAB_HARNESS_URL must be a valid HTTP(S) server URL") from None
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("LOOPLAB_HARNESS_URL must be an HTTP(S) server URL without credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("LOOPLAB_HARNESS_URL cannot contain query or fragment")
        try:
            self.client = httpx.Client(base_url=url.rstrip("/") + "/", timeout=30,
                                      follow_redirects=False, trust_env=False, transport=transport,
                                      headers={"X-LoopLab-Token": token, "X-LoopLab-Client": client_header()}
                                      if token else {"X-LoopLab-Client": client_header()})
        except httpx.InvalidURL:
            raise ValueError("LOOPLAB_HARNESS_URL must be a valid HTTP(S) server URL") from None
        # Anonymous: the open (default) UI needs no credential (doc 82 П1); a protected one answers 401.
        self.anonymous = not token
        # `run_stdio` sets these when no LOOPLAB_HARNESS_URL was given: `ensure_reachable` may then
        # start a private UI over `autostart_root` (doc 82 П3); the child is stopped with the MCP.
        self.autostart_root = None
        self.autostart_child = None
        self._request_dir = request_dir
        self.starts = None
        self.requests = None
        self.uploads = None
        if request_dir is not None:
            self._bind_stores(request_dir, uploads=True)

    def _bind_stores(self, request_dir, *, uploads: bool) -> None:
        """The client-side stores are scoped by server URL, so they follow the client's base URL.
        `uploads`: the per-query upload spool too (`run_stdio` has never bound it)."""
        from looplab.harness.client_requests import ClientRequests, ClientStarts
        from looplab.harness.upload_spool import UploadSpool
        self._request_dir = request_dir
        self.requests = ClientRequests(request_dir, str(self.client.base_url))
        self.uploads = UploadSpool(request_dir, str(self.client.base_url)) if uploads else None
        self.starts = ClientStarts(request_dir, str(self.client.base_url))

    def ensure_reachable(self) -> dict:
        """Is a LoopLab UI answering at the client's URL? If not and autostart is configured (no
        LOOPLAB_HARNESS_URL was given), start a private one over the agent's run root, preferring the
        default port, and rebind this client to it (doc 82 П3). Reads nothing of any run."""
        try:
            self._bounded_request("GET", "api/runs", timeout=2.5)
            return {"ok": True}
        except httpx.TransportError:
            pass
        if self.autostart_root is None:
            return {"ok": False, "status": None, "code": "api_unreachable", "outcome": "unavailable",
                    "message": "No LoopLab UI answers at LOOPLAB_HARNESS_URL. Start `looplab ui` there "
                               "or unset LOOPLAB_HARNESS_URL so harness-mcp starts its own."}
        # Deferred: `harness` reaches `serve` only inside a call (tests/test_package_layering.py).
        from looplab.serve.tui_api import ApiError
        from looplab.serve.tui_format import ensure_server
        try:
            url, child = ensure_server(None, str(self.autostart_root), prefer_default_port=True)
        except ApiError as exc:
            return {"ok": False, "status": None, "code": "server_autostart_failed",
                    "outcome": "unavailable", "message": str(exc)}
        self.autostart_child = child
        self.client.base_url = httpx.URL(url.rstrip("/") + "/")
        if self._request_dir is not None:
            self._bind_stores(self._request_dir, uploads=self.uploads is not None)
        return {"ok": True, "autostarted": url}

    @staticmethod
    def _path(path: str) -> str:
        parsed = urlsplit(path)
        decoded = unquote(parsed.path)
        if (parsed.scheme or parsed.netloc or parsed.fragment or not parsed.path.startswith("/api/")
                or "\\" in decoded or "//" in decoded
                or any(part in (".", "..") for part in decoded.split("/"))):
            raise ValueError("path must be a relative /api/... route without traversal or fragment")
        return path.lstrip("/")

    @staticmethod
    def _unknown_write(result: dict, reason: str) -> dict:
        return {**result, "code": "request_outcome_unknown", "outcome": "unknown",
                "reason": reason, "message": WRITE_RECOVERY_MESSAGE}

    @staticmethod
    def _checked_read(result: dict) -> dict:
        # Typed discovery reads cannot treat a login page or JSON null/list as evidence.
        # This checks the top-level envelope only; domain schemas and fences still apply.
        if result["status"] == 200 and not result.get("code") and not isinstance(result.get("body"), dict):
            return {"status": 200, "code": "response_incomplete", "outcome": "unavailable",
                    "reason": "invalid_response",
                    "message": "API read did not return a JSON object. Inspect the server and refresh this read; do not act on incomplete evidence."}
        return result

    @staticmethod
    def _read_refusal(reason: str, *, mismatch: bool = False) -> dict:
        return {"status": 200, "code": "response_context_mismatch" if mismatch else "response_incomplete",
                "outcome": "unavailable", "reason": reason,
                "message": "Run/command response did not match the requested identity. Refresh state and original receipts before acting; no retry or worker restart was made."}

    def _checked_generation(self, result: dict, expected: str) -> dict:
        result = self._checked_read(result)
        if result["status"] != 200 or result.get("code"):
            return result
        generation = result["body"].get("generation")
        if not isinstance(generation, str) or re.fullmatch(r"[a-fA-F0-9]{64}", generation) is None:
            return self._read_refusal("invalid_response")
        if generation.lower() != expected.lower():
            return self._read_refusal("generation_mismatch", mismatch=True)
        return result

    def _bounded_request(self, method, path, *, timeout=None, limit=None, **options):
        """Read at most the response cap, with a wall deadline even for a slow-drip peer."""
        timeout = MAX_RESPONSE_WALL_SECONDS if timeout is None else timeout
        limit = MAX_RESPONSE_BYTES if limit is None else limit
        deadline = time.monotonic() + timeout
        mailbox = queue.Queue(maxsize=1)
        slots = self._stream_slots
        if not slots.acquire(blocking=False):
            raise httpx.ReadTimeout("response reader capacity unavailable")

        def read():
            try:
                headers = {**(options.pop("headers", None) or {}), "Accept-Encoding": "identity"}
                with self.client.stream(method, path, headers=headers, timeout=timeout,
                                        **options) as response:
                    response_headers = response.headers.copy()
                    encoding = response_headers.pop("Content-Encoding", "identity")
                    body = bytearray()
                    if encoding.lower() != "identity":
                        raise httpx.ReadError("server did not honor identity encoding")
                    chunks = (response.content,) if response.is_stream_consumed else response.iter_raw()
                    for chunk in chunks:
                        if time.monotonic() >= deadline:
                            raise httpx.ReadTimeout("response wall deadline")
                        size = len(body) + len(chunk)
                        if size > limit:
                            body = None
                            break
                        body.extend(chunk)
                    result = httpx.Response(response.status_code, headers=response_headers,
                                            content=bytes(body) if body is not None else b"",
                                            extensions={"oversized_bytes": size} if body is None else {})
                mailbox.put(result)
            except Exception as exc:  # noqa: BLE001 — propagate the worker outcome to the caller
                mailbox.put(exc)
            finally:
                slots.release()

        threading.Thread(target=read, daemon=True).start()
        try:
            result = mailbox.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise httpx.ReadTimeout("response wall deadline") from None
        if isinstance(result, Exception):
            raise result
        return result

    def _result(self, response: httpx.Response, *, method: str = "GET",
                read_only: bool = False) -> dict:
        # Historical incident details omitted.
        write = method != "GET" and not read_only
        size = response.extensions.get("oversized_bytes", len(response.content))
        if size > MAX_RESPONSE_BYTES:
            result = {"status": response.status_code, "truncated": True, "bytes": size}
            if write and (200 <= response.status_code < 300 or response.status_code >= 500):
                return self._unknown_write(result, "response_too_large")
            return {**result, "code": "response_incomplete", "outcome": "unavailable",
                    "reason": "response_too_large", "message": "Use a narrower API query; do not act on a partial response."}
        try:
            # Typed reads already classify malformed numeric evidence using their domain schema.
            body = strict_json_loads(response.content) if write else response.json()
        except (ValueError, RecursionError):
            if write and 200 <= response.status_code < 300 and not (
                    response.status_code in (204, 205) and not response.content):
                return self._unknown_write({"status": response.status_code}, "invalid_json")
            body = response.text
        result = {"status": response.status_code, "body": body}
        if response.status_code == 401 and self.anonymous:
            # The one actionable refusal of the anonymous path: say what to configure, in fixed words.
            result = {**result, "code": "credential_required", "message": ANONYMOUS_401_MESSAGE}
        if write and response.status_code >= 500:
            return self._unknown_write(result, "server_error")
        return result

    def _openapi(self) -> tuple[dict | None, dict | None]:
        # Discovery reads the full live catalog, then narrows locally. Do not apply
        # the individual API-reply cap here: the real catalog spans many routes.
        # Refused/incomplete discovery must not masquerade as zero capabilities.
        try:
            response = self._bounded_request("GET", "openapi.json", limit=MAX_CATALOG_BYTES)
        except httpx.TransportError:
            return None, {"status": None, "code": "api_unreachable", "outcome": "unavailable", "at": "openapi",
                          "message": "Live OpenAPI response unavailable. Check the UI/server and explicitly repeat discovery; no retry or work was started."}
        if response.status_code != 200:
            return None, {"status": response.status_code, "code": "api_read_failed", "outcome": "unavailable", "at": "openapi",
                          "message": "Live OpenAPI read refused. Check the server/access before explicitly repeating discovery; no work was started."}
        invalid = {"status": 200, "code": "response_incomplete", "outcome": "unavailable",
                   "at": "openapi", "reason": "invalid_response",
                   "message": "Live OpenAPI catalog is incomplete. Inspect the server and repeat discovery before choosing routes; this is not an empty capability catalog."}
        try:
            spec = response.json()
        except ValueError:
            return None, invalid
        if not isinstance(spec, dict) or not isinstance(spec.get("paths"), dict):
            return None, invalid
        for methods in spec["paths"].values():
            if not isinstance(methods, dict) or any(
                    not isinstance(value, dict) for method, value in methods.items()
                    if method in ("get", "post", "put", "patch", "delete")):
                return None, invalid
        components = spec.get("components", {})
        if not isinstance(components, dict) or not isinstance(components.get("schemas", {}), dict):
            return None, invalid
        return spec, None

    def operations(self, query: str = "", limit: int = 50) -> dict:
        schema, error = self._openapi()
        if error is not None:
            return error
        matches = []
        needle = query.casefold().strip()
        for path, methods in (schema.get("paths") or {}).items():
            for method, spec in methods.items():
                if method not in ("get", "post", "put", "patch", "delete"):
                    continue
                row = {"method": method.upper(), "path": path,
                       "summary": spec.get("summary", ""), "operation_id": spec.get("operationId", "")}
                if needle and needle not in json.dumps(row, ensure_ascii=False).casefold():
                    continue
                matches.append(row)
        return {"matches": matches[:max(1, min(limit, 100))], "total": len(matches)}

    def schema(self, path: str) -> dict:
        route = "/" + self._path(path).split("?", 1)[0]
        spec, error = self._openapi()
        if error is not None:
            return error
        operations = (spec.get("paths") or {}).get(route)
        definitions = spec.get("components", {}).get("schemas", {})
        needed: dict = {}

        def collect(value):
            if isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, dict):
                ref = value.get("$ref", "")
                prefix = "#/components/schemas/"
                if isinstance(ref, str) and ref.startswith(prefix):
                    name = ref[len(prefix):]
                    if name in definitions and name not in needed:
                        needed[name] = definitions[name]
                        collect(needed[name])
                for item in value.values():
                    collect(item)

        collect(operations)
        return {"path": route, "operations": operations, "components": needed}

    def request(self, method: str, path: str, body: dict | None = None,
                idempotency_key: str = "", *, read_only: bool = False) -> dict:
        verb = method.upper()
        if verb not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise ValueError("unsupported HTTP method")
        if body is not None and (not isinstance(body, dict)
                                 or len(json.dumps(body).encode("utf-8")) > MAX_REQUEST_BYTES):
            raise ValueError("body must be a JSON object of at most 1 MiB")
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        route = self._path(path)
        saved = None
        parts = unquote(urlsplit(path).path).split("/")
        from looplab.harness.client_requests import ACTION_ROUTES, ClientActions, ClientRequestRefused
        suffix = "/".join(parts[4:])
        if (self.requests is not None and verb == "POST" and parts[1:3] == ["api", "runs"]
                and (suffix == "commands" or suffix in ACTION_ROUTES)):
            try:
                run_id = parts[3]  # Decode the HTTP route exactly once, including literal percent IDs.
                generation = body.get("expected_generation") if isinstance(body, dict) else None
                if str(self.client.base_url) != self.requests.server:
                    raise ValueError("client request server context changed")
                # Query aliases would not be the exact persisted HTTP request.
                canonical = f"/api/runs/{quote(run_id, safe='')}/{suffix}"
                if urlsplit(path).query or path not in (canonical, f"/api/runs/{run_id}/{suffix}"):
                    raise ValueError("noncanonical request path")
                credential = self.client.headers.get("X-LoopLab-Token", "")
                if suffix == "commands":
                    store = self.requests
                    row = store.save(run_id, generation, body, idempotency_key, credential=credential)
                else:
                    store = ClientActions(self.requests.root, self.requests.server)
                    row = store.save_action(run_id, generation, canonical, body, idempotency_key,
                                            credential=credential)
                saved = {"source": "client", store.identity_field: row[store.identity_field],
                         "request_sha256": row["request_sha256"], "server_effects": "unobserved"}
                body = row["request"]["body"]
                route = canonical.lstrip("/")  # Same encoded path HTTPX uses for literal Unicode IDs.
            except (OSError, ValueError, RecursionError, EventStoreLockError,
                    InterprocessLockContended) as exc:
                # Only this client-side preflight failed: no network write has begun.
                if isinstance(exc, ClientRequestRefused):
                    # The AUTHORED request was refused (identity conflict, missing key,
                    # embedded credential), not the store: say that, in fixed words.
                    return {"status": None, "code": exc.code, "outcome": "not_sent",
                            "message": exc.message}
                return {"status": None, "code": "client_request_unavailable", "outcome": "not_sent",
                        "message": "Original request could not be durably saved. Inspect the client request store and original key/action_id/body before sending; no HTTP request was made."}
        try:
            response = self._bounded_request(verb, route, json=body, headers=headers)
        except httpx.TransportError:
            # Never echo transport exception text: it may contain sensitive URLs.
            # Even a timeout after sending a write can hide an accepted command.
            if verb == "GET" or read_only:
                return {"status": None, "code": "api_unreachable", "outcome": "unavailable",
                        "message": "API read response unavailable. Check the UI/server and read again explicitly; missing evidence does not prove no action occurred."}
            result = self._unknown_write({"status": None}, "transport_error")
        else:
            result = self._result(response, method=verb, read_only=read_only)
            if (saved is not None and suffix in ACTION_ROUTES
                    and result.get("status") in (400, 422)):
                # A pure 400/422 validation or state-precondition refusal applied no server write:
                # retire the rejected local record so a same-key composite resume can send the fix.
                try:
                    if store.retire_rejected(
                        run_id, generation, saved["request_id"],
                        expected_request_hash=saved["request_sha256"],
                    ):
                        saved = {**saved, "server_effects": "rejected_retired"}
                except (OSError, ValueError, EventStoreLockError, InterprocessLockContended):
                    pass
        return {**result, "client_request": saved} if saved is not None else result

    def wait_for_next(self, after: int | None = None, timeout_s: float = 120.0,
                      run_id: str = "", kinds: str = "", limit: int = 50,
                      coalesce: bool = True) -> dict:
        """Long-poll the actionable outbox; coalesce a backlog behind the freshest direction."""
        if after is not None and (type(after) is not int or after < -1):
            raise ValueError("after must be an integer >= -1 (the last event id you processed)")
        if not isinstance(timeout_s, (int, float)) or not 0 <= timeout_s <= 600:
            raise ValueError("timeout_s must be within 0..600 seconds")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer from 1 to 500")
        query: dict = {"timeout": timeout_s, "limit": limit}
        if after is not None:
            query["after"] = after
        if run_id:
            query["run_id"] = run_id
        if kinds:
            query["kinds"] = kinds
        try:
            response = self._bounded_request("GET", f"api/agent-events?{urlencode(query)}",
                                           timeout=float(timeout_s) + 30.0)
        except httpx.TransportError:
            return {"status": None, "code": "api_unreachable", "outcome": "unavailable",
                    "message": "Agent-event read unavailable. Check the UI/server and call "
                               "wait_for_next again with the same after cursor; no event was lost."}
        result = self._result(response, method="GET")
        body = result.get("body")
        if not coalesce or result.get("status") != 200 or not isinstance(body, dict):
            return result
        pending = [row for row in (body.get("events") or []) if isinstance(row, dict)]
        if len(pending) < 2:
            return result
        priority = ("operator_direction", "agent_handoff", "run_paused", "run_finished",
                    "node_failed", "stage_failed", "monitor_question", "obligation_due",
                    "node_evaluated", "gpu_free", "run_idle")

        def key(row):
            kind = str(row.get("kind") or "")
            rank = priority.index(kind) if kind in priority else len(priority)
            return (-rank, int(row.get("id", -1)))

        # A cursor is global unless the caller filters by run. Never consume a
        # different run's actionable payload merely because this run has higher
        # priority. Within a run, the latest direction/stop supersedes older ones.
        authority = {"operator_direction", "agent_handoff", "run_paused", "run_finished"}
        groups = {}
        for row in pending:
            groups.setdefault(str(row.get("run_id") or ""), []).append(row)
        chosen_rows = []
        for rows in groups.values():
            directions = [row for row in rows if row.get("kind") in authority]
            chosen_rows.append(max(directions, key=lambda row: int(row.get("id", -1)))
                               if directions else max(rows, key=key))
        chosen_rows.sort(key=lambda row: int(row.get("id", -1)), reverse=True)
        selected_ids = {id(row) for row in chosen_rows}
        latest = max(int(row.get("id", -1)) for row in pending)
        body = dict(body)
        body["events"] = chosen_rows
        body["coalesced_count"] = len(pending) - len(chosen_rows)
        body["coalesced_history"] = [
            {"id": row.get("id"), "kind": row.get("kind"), "run_id": row.get("run_id"),
             "summary": str(row.get("summary") or "")[:300]}
            for row in sorted((row for row in pending if id(row) not in selected_ids),
                              key=lambda row: int(row.get("id", -1)))[-20:]]
        body["next_after"] = latest
        if run_id:
            state = self.request("GET", f"/api/runs/{run_id}/state?observe_only=true")
            generation = ((state.get("body") or {}).get("generation")
                          if state.get("status") == 200 and not state.get("code") else None)
            if generation:
                progress = self.run_progress(run_id, generation)
                if progress.get("status") == 200 and not progress.get("code"):
                    current = progress.get("body") or {}
                    body["fresh_progress"] = {key: current.get(key) for key in (
                        "recorded_lifecycle", "execution", "finish_pending_node_count",
                        "pending_checkpoint_count", "next_step", "execution_scope") if key in current}
                else:
                    body["fresh_progress_unavailable"] = progress.get("code") or "progress_unavailable"
            else:
                body["fresh_progress_unavailable"] = state.get("code") or "state_unavailable"
        return {**result, "body": body}

    def post_large(self, path: str, body: dict, *, max_bytes: int = 32_000_000,
                   spool: Optional[tuple] = None, source: str = "") -> dict:
        """POST one bounded binary-carrying body (a per-query upload, doc 81) past the 1 MiB
        general cap; the server bounds the same route at the same size. `spool=(run_id,
        action_id)` keeps the exact request bytes in the client's upload spool until a definite
        answer (`harness/upload_spool.py`), so `resume_per_query_upload` can resend them without
        the original file; the server is idempotent on the action_id."""
        payload = json.dumps(body).encode("utf-8")
        if len(payload) > max_bytes:
            raise ValueError(f"body must be at most {max_bytes} bytes")
        note = None
        if spool is not None:
            note = ("client upload spool disabled (no LOOPLAB_HARNESS_REQUEST_DIR)"
                    if self.uploads is None else self.uploads.save(*spool, payload, source=source))
        result = self._send_spoolable(path, payload, spool)
        if spool is not None:
            result["spool"] = {"spooled": note is None, **({"note": note} if note else {})}
        return result

    def _send_spoolable(self, path: str, payload: bytes, spool: Optional[tuple]) -> dict:
        try:
            response = self._bounded_request("POST", self._path(path), content=payload,
                                           headers={"Content-Type": "application/json"})
        except httpx.TransportError:
            return self._unknown_write({"status": None}, "transport_error")
        result = self._result(response, method="POST")
        if (spool is not None and self.uploads is not None
                and isinstance(result.get("status"), int) and result["status"] < 500):
            self.uploads.settle(*spool, http_status=result["status"])
        return result

    def resume_upload(self, path: str, run_id: str, action_id: str) -> Optional[dict]:
        """Resend a spooled upload body exactly; None when nothing is pending for it."""
        if self.uploads is None:
            return None
        payload = self.uploads.load(run_id, action_id)
        if payload is None:
            return None
        result = self._send_spoolable(path, payload, (run_id, action_id))
        result["spool"] = {"resumed": True}
        return result

    def saved_commands(self, run_id, expected_generation, offset=0, limit=20):
        """Private local records only; not a server receipt or an automatic recovery."""
        if self.requests is None:
            return {"source": "client", "outcome": "unavailable", "code": "client_requests_disabled"}
        try:
            return self.requests.listing(run_id, expected_generation, offset=offset, limit=limit)
        except (OSError, ValueError, RecursionError):
            return self._client_read_refusal()

    def saved_command(self, run_id, expected_generation, command_id, offset=0, limit=2048,
                      expected_request_hash=None):
        if self.requests is None:
            return {"source": "client", "outcome": "unavailable", "code": "client_requests_disabled"}
        try:
            return self.requests.page(run_id, expected_generation, command_id, offset=offset,
                                      limit=limit, expected_request_hash=expected_request_hash)
        except (OSError, ValueError, RecursionError):
            return self._client_read_refusal()

    def saved_actions(self, run_id, expected_generation, offset=0, limit=20):
        if self.requests is None:
            return {"source": "client", "outcome": "unavailable", "code": "client_requests_disabled"}
        from looplab.harness.client_requests import ClientActions
        try:
            return ClientActions(self.requests.root, self.requests.server).listing(
                run_id, expected_generation, offset=offset, limit=limit)
        except (OSError, ValueError, RecursionError):
            return self._client_read_refusal()

    def saved_action(self, run_id, expected_generation, request_id, offset=0, limit=2048,
                     expected_request_hash=None):
        if self.requests is None:
            return {"source": "client", "outcome": "unavailable", "code": "client_requests_disabled"}
        from looplab.harness.client_requests import ClientActions
        try:
            return ClientActions(self.requests.root, self.requests.server).page(
                run_id, expected_generation, request_id, offset=offset, limit=limit,
                expected_request_hash=expected_request_hash)
        except (OSError, ValueError, RecursionError):
            return self._client_read_refusal()

    @staticmethod
    def _client_read_refusal():
        return {"source": "client", "outcome": "unavailable", "code": "client_request_unavailable",
                "message": "Original client request is missing, invalid or unreadable. Inspect the client store and read server state/original receipts; no retry, repair or resume was made."}

    def run_progress(self, run_id: str, expected_generation: str, language: str = "en") -> dict:
        self._run_identity(run_id, expected_generation)
        if language not in ("en", "ru"):
            raise ValueError("language must be en or ru")
        result = self._checked_generation(self.request("GET", f"/api/runs/{quote(run_id, safe='')}/harness-progress"
                            f"?expected_generation={expected_generation}&brief=true"
                            + ("&language=ru" if language == "ru" else "")), expected_generation)
        if result["status"] == 200 and not result.get("code") and (not self._valid_progress(result["body"])
                or ("language" in result["body"]["next_step"]
                    and result["body"]["next_step"]["language"] != language)):
            return {"status": 200, "code": "response_incomplete", "outcome": "unavailable",
                    "reason": "invalid_progress",
                    "message": "Progress fields are incomplete or inconsistent. Read current state and refresh progress explicitly before deciding; missing gates are not empty obligations. No retry or work was started."}
        return result

    def work_claims(self, run_id: str, expected_generation: str, peers=None, max_bytes: int = 65536) -> dict:
        """Read caller-selected advisory declarations once; never acquire work or acknowledge on read."""
        self._run_identity(run_id, expected_generation)
        peers = [] if peers is None else peers
        if (not isinstance(peers, list) or len(peers) > 8
                or any(not isinstance(peer, str) or not peer or len(peer) > 256 for peer in peers)
                or type(max_bytes) is not int or not 4096 <= max_bytes <= 65536):
            raise ValueError("invalid bounded work-claims read")
        query = urlencode({"expected_generation": expected_generation, "peer": peers, "max_bytes": max_bytes}, doseq=True)
        result = self._checked_generation(self.request("GET", f"/api/runs/{quote(run_id, safe='')}/work-claims?{query}"), expected_generation)
        from looplab.harness.work_claim_contract import valid_snapshot
        if result["status"] == 200 and not result.get("code") and not valid_snapshot(result["body"], run_id, expected_generation):
            return self._read_refusal("invalid_work_claims")
        return result

    @staticmethod
    def _valid_progress(page: dict) -> bool:
        # Validate the critical compact observation, not the server's decision
        # policy. Incomplete sources remain useful diagnostics when explicitly
        # represented. Missing health/gates cannot silently mean no obligations.
        def count(value):
            return type(value) is int and value >= 0
        def strings(value):
            return isinstance(value, list) and all(isinstance(item, str) and item for item in value)
        health, step = page.get("source_health"), page.get("next_step")
        execution, lifecycle = page.get("execution"), page.get("recorded_lifecycle")
        requirements, blockers = page.get("candidate_requirements"), page.get("candidate_blockers_if_expanding")
        decisions = page.get("candidate_decisions_per_idea")
        if not (isinstance(page.get("run_uid"), str) and count(page.get("event_seq"))
                and count(page.get("at_node")) and isinstance(page.get("evidence_revision"), str)
                and re.fullmatch(r"[0-9a-fA-F]{64}", page["evidence_revision"]) is not None
                and type(page.get("complete")) is bool and isinstance(health, dict)
                and all(isinstance(health.get(name), dict) and type(health[name].get("read_complete")) is bool
                        for name in ("events", "decisions", "reviews", "checkpoints"))
                and all(isinstance(source, dict) and type(source.get("read_complete")) is bool
                        for source in health.values())
                and page["complete"] == all(source["read_complete"] for source in health.values())
                and isinstance(step, dict) and step.get("owner") == "external_agent"
                and ("language" not in step or step["language"] in ("en", "ru"))
                and all(isinstance(step.get(key), str) and step[key] for key in ("code", "title", "detail"))
                and strings(step.get("reads")) and all(key in step and
                    (step[key] is None or isinstance(step[key], str)) for key in ("action", "phase_id"))
                and isinstance(lifecycle, dict) and all(type(lifecycle.get(key)) is bool for key in
                                                      ("paused", "finished", "stop_requested"))
                and isinstance(execution, dict) and "engine_running" in execution
                and (execution["engine_running"] is None or type(execution["engine_running"]) is bool)
                and execution.get("agent_connection") == "not_measured"
                and isinstance(execution.get("recorded_node_counts"), dict)
                and all(count(execution["recorded_node_counts"].get(key)) for key in
                        ("building", "queued", "evaluating", "pending"))
                and isinstance(requirements, dict) and all(type(requirements.get(key)) is bool for key in
                                                          ("effective_concepts", "hypothesis_statement"))
                and isinstance(blockers, list) and all(isinstance(row, dict) and all(
                    isinstance(row.get(key), str) and row[key] for key in ("phase_id", "action")) for row in blockers)
                and isinstance(decisions, dict) and all(isinstance(key, str) and key and count(value)
                    and value > 0 for key, value in decisions.items()) and strings(page.get("finish_reviews_due"))
                and type(page.get("finish_report_due")) is bool):
            return False
        if "unreviewed_monitor_count" in page and not count(page["unreviewed_monitor_count"]):
            return False
        for field, total_key in (("finish_pending_nodes", "finish_pending_node_count"),
                                 ("pending_checkpoints", "pending_checkpoint_count")):
            rows, total, truncated = page.get(field), page.get(total_key), page.get(field + "_truncated")
            if not (isinstance(rows, list) and count(total) and len(rows) == min(total, 20)
                    and type(truncated) is bool and truncated == (total > len(rows))):
                return False
        return (all(count(nid) for nid in page["finish_pending_nodes"])
                and all(isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key]
                    for key in ("checkpoint_id", "phase_id")) and all(count(row.get(key)) for key in
                    ("node_id", "node_generation"))
                    # The server retains -1 for a recorded question with no
                    # invocation claim. This is an observation, not abort authority.
                    and type(row.get("claim_seq")) is int and row["claim_seq"] >= -1
                    for row in page["pending_checkpoints"]))

    def result_notices(self, run_id: str, expected_generation: str,
                       limit: int = 50, cursor: str | None = None) -> dict:
        self._run_identity(run_id, expected_generation)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer from 1 to 200")
        if cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= 256):
            raise ValueError("cursor must be the unchanged next_cursor, at most 256 characters")
        # Cursor is opaque client-side. The server binds its scope and anchor;
        # encoding a single query avoids hand-built URLs and follows no page itself.
        query = {"expected_generation": expected_generation, "limit": limit}
        if cursor is not None:
            query["cursor"] = cursor
        path = f"/api/runs/{quote(run_id, safe='')}/result-notices?{urlencode(query)}"
        result = self._checked_generation(self.request("GET", path), expected_generation)
        if result["status"] != 200 or result.get("code"):
            return result
        # Matching generation alone cannot turn missing results/paging or malformed
        # terminal identities into completion evidence. Keep unknown extra fields
        # for compatible server additions; never coerce, repair, page or retry here.
        page = result["body"]
        items = page.get("items")
        total = page.get("total")
        more = page.get("has_more")
        next_cursor = page.get("next_cursor")
        valid = (type(page.get("version")) is int and page["version"] == 1
                 and type(total) is int and total >= 0 and isinstance(items, list)
                 and len(items) <= min(limit, total) and type(more) is bool
                 and "next_cursor" in page
                 and ((more and isinstance(next_cursor, str) and 1 <= len(next_cursor) <= 256)
                      or (more is False and next_cursor is None))
                 and (not more or (bool(items) and total > len(items))))
        if valid and "cursor" not in query:
            valid = more == (total > len(items))
        identities = set()
        for row in items if valid else ():
            valid = isinstance(row, dict)
            if valid:
                rid, token = row.get("id"), row.get("evidence_token")
                valid = (isinstance(rid, str) and rid not in identities
                         and isinstance(token, str) and re.fullmatch(r"[0-9a-f]{64}", token) is not None
                         and ("commentary_source" not in row or row["commentary_source"] in
                              (None, "assistant", "external"))
                         and ("commentary_status" not in row or row["commentary_status"] in
                              ("none", "generating", "ready", "published", "failed", "interrupted",
                               "superseded", "unavailable"))
                         and all(key in row and (row[key] is None or
                             (type(row[key]) in (int, float)
                              and -float("inf") < row[key] < float("inf")))
                             for key in ("score", "confirmed_mean", "confirmed_std"))
                         and (row["confirmed_std"] is None or
                              row["confirmed_std"] >= 0 and row["confirmed_mean"] is not None))
            if valid and row.get("kind") == "node":
                from looplab.harness.result_receipts import valid_score_comparison, valid_trust_evidence
                nid, attempt = row.get("node_id"), row.get("attempt")
                valid = (type(nid) is int and nid >= 0 and type(attempt) is int and attempt >= 0
                         and rid == f"node:{nid}:{attempt}"
                         and row.get("status") in ("evaluated", "failed", "aborted")
                         and (row["status"] == "evaluated" or
                              (row["score"] is None and row["confirmed_mean"] is None and row["confirmed_std"] is None))
                         and valid_score_comparison(row) and valid_trust_evidence(row))
            elif valid:
                from looplab.harness.result_receipts import valid_run_result
                valid = (row.get("kind") == "run" and rid == "run" and row.get("status") == "finished"
                         and valid_run_result(row))
            if not valid:
                break
            identities.add(rid)
        if not valid:
            return {"status": 200, "code": "response_incomplete", "outcome": "unavailable",
                    "reason": "invalid_result_page",
                    "message": "Completion page is incomplete or inconsistent. Read it again explicitly before interpreting results; no paging, retry or engine work was made."}
        return result

    def upstream_request(self, run_id: str, expected_generation: str, proposal_id: str,
                         expected_request_hash: str, offset: int = 0, limit: int = 2048,
                         expected_content_hash: str | None = None) -> dict:
        self._run_identity(run_id, expected_generation)
        from looplab.engine.upstream_requests import validate_selector
        from looplab.harness.upstream_requests import valid_page
        validate_selector(proposal_id, expected_request_hash, offset, limit, expected_content_hash)
        query = {"expected_generation": expected_generation, "expected_request_hash": expected_request_hash,
                 "offset": offset, "limit": limit}
        if expected_content_hash is not None:
            query["expected_content_hash"] = expected_content_hash
        result = self._checked_generation(self.request("GET",
            f"/api/runs/{quote(run_id, safe='')}/upstream/requests/{proposal_id}?{urlencode(query)}"), expected_generation)
        if result.get("status") == 200 and not result.get("code") and not valid_page(
                result["body"], expected_generation, proposal_id, expected_request_hash, offset, limit, expected_content_hash):
            return self._read_refusal("invalid_upstream_request_page")
        return result

    def upstream_status(self, run_id: str, expected_generation: str, offset: int = 0, limit: int = 40,
                        source_node_id: int | None = None, candidate_offset: int = 0, candidate_limit: int = 200) -> dict:
        self._run_identity(run_id, expected_generation)
        if (type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100
                or type(candidate_offset) is not int or candidate_offset < 0
                or type(candidate_limit) is not int or not 1 <= candidate_limit <= 200
                or source_node_id is not None and (type(source_node_id) is not int or source_node_id < 0)):
            raise ValueError("Use nonnegative source/offsets, history limit 1..100 and candidate limit 1..200")
        query = f"expected_generation={expected_generation}&offset={offset}&limit={limit}&candidate_offset={candidate_offset}&candidate_limit={candidate_limit}"
        if source_node_id is not None:
            query += f"&source_node_id={source_node_id}"
        result = self._checked_generation(self.request("GET", f"/api/runs/{quote(run_id, safe='')}/upstream?{query}"), expected_generation)
        if result.get("status") == 200 and not result.get("code"):
            page = result["body"]
            active, candidates = page.get("active_base"), page.get("candidates")
            valid = (type(page.get("version")) is int and page["version"] == 1 and type(page.get("enabled")) is bool and type(page.get("engine_running")) is bool
                and page.get("source_health") == {"events": "complete"} and isinstance(page.get("history"), list)
                and len(page["history"]) <= limit and "next_offset" in page
                and (page["next_offset"] is None or type(page["next_offset"]) is int
                    and page["next_offset"] == offset + limit and len(page["history"]) == limit)
                and isinstance(active, dict) and isinstance(active.get("revision"), str)
                and re.fullmatch(r"[0-9a-f]{64}", active["revision"]) is not None
                and "selector" in active and "advance_seq" in active
                and isinstance(candidates, dict) and isinstance(candidates.get("rows"), list)
                and type(candidates.get("bounded")) is bool and type(candidates.get("limit")) is int
                and candidates["limit"] == candidate_limit
                and candidates.get("offset", 0) == candidate_offset
                and candidates.get("source_node_id") == source_node_id
                and (candidate_offset == 0 and candidate_limit == 200 and source_node_id is None
                     or {"offset", "next_offset", "source_node_id"} <= set(candidates)))
            from looplab.harness.upstream_receipts import page_detail
            if not valid or not page_detail(page):
                return self._read_refusal("invalid_upstream_page")
        return result

    def upstream_write(self, run_id: str, operation: str, body: dict) -> dict:
        if operation not in ("proposals", "check", "advance") or not isinstance(body, dict):
            raise ValueError("Use propose/check/advance and the retained exact request body")
        self._run_identity(run_id, body.get("expected_generation", ""))
        result = self.request("POST", f"/api/runs/{quote(run_id, safe='')}/upstream/{operation}", body)
        if result.get("status") == 200 and not result.get("code"):
            from looplab.engine.upstream_state import digest
            from looplab.engine.upstream_spec import normalize_request
            receipt = result.get("body")
            expected = {"proposals": {"upstream_proposed", "upstream_proposal_failed"},
                        "check": {"upstream_gate_finished", "upstream_gate_abandoned"}, "advance": {"base_advanced"}}[operation]
            valid = (isinstance(receipt, dict) and type(receipt.get("version")) is int and receipt["version"] == 1
                and receipt.get("action_id") == body.get("action_id") and receipt.get("request_hash") == digest(normalize_request("propose" if operation == "proposals" else operation, body))
                and receipt.get("event_type") in expected and receipt.get("status") in ("succeeded", "failed")
                and type(receipt.get("seq")) is int and receipt["seq"] >= 0
                and isinstance(receipt.get("proposal_id"), str) and re.fullmatch(r"up_[0-9a-f]{24}", receipt["proposal_id"]) is not None)
            if valid and operation == "check" and receipt["event_type"] == "upstream_gate_finished":
                measured = receipt.get("result")
                valid = (isinstance(measured, dict) and type(measured.get("passed")) is bool
                    and receipt["status"] == ("succeeded" if measured["passed"] else "failed")
                    and isinstance(measured.get("checks"), list) and isinstance(measured.get("executions"), list))
            # event validates numeric evidence and safely checks its canonical
            # hash. Never hash an untrusted result first: JSON 1e309 decodes to inf.
            from looplab.harness.upstream_receipts import event
            if valid:
                valid = event(receipt, receipt["event_type"]) and receipt["status"] == (
                    "failed" if receipt["event_type"] == "upstream_proposal_failed" or receipt["event_type"] == "upstream_gate_finished" and receipt["result"]["passed"] is False else "succeeded")
            if valid and operation != "proposals":
                valid = receipt["proposal_id"] == body.get("proposal_id")
            if valid and operation == "proposals":
                valid = receipt["proposal_id"] == "up_" + digest(body["action_id"])[:24]
                if valid and receipt["event_type"] == "upstream_proposed":
                    valid = (receipt["source_node_id"] == body.get("source_node_id")
                        and receipt["expected_base_revision"] == body.get("expected_base_revision")
                        and receipt["flag"] == body.get("flag") and receipt["critic"] == body.get("critic"))
            if valid and operation == "advance":
                valid = (receipt["from_revision"] == body.get("expected_base_revision")
                    and receipt["evidence_token"] == body.get("evidence_token"))
            if not valid:
                # Drop the untrusted server body, retain our durable client intent ID.
                context = {"status": result["status"]}
                if "client_request" in result:
                    context["client_request"] = result["client_request"]
                return self._unknown_write(context, "invalid_upstream_receipt")
        return result

    def connection_check(self, run_id: str, expected_generation: str = "") -> dict:
        """Explicit, read-only bootstrap check; never resumes a worker or probes a model.

        Successful MCP initialization alone does not test this API or credential. The
        bounded identity read discovers the generation; handoff/progress fence subsequent reads.
        An operator-supplied generation must match before reading the new incarnation.
        Errors use fixed messages rather than HTTP exception text, URLs or raw bodies.
        Success proves these reads, not agent liveness, credential scope or admission.
        """
        self._run_identity(run_id, expected_generation or "0" * 64)
        base = f"/api/runs/{quote(run_id, safe='')}"

        def read(suffix, phase):
            try:
                result = self.request("GET", base + suffix)
            except (httpx.HTTPError, httpx.InvalidURL):
                return {"ok": False, "status": None, "code": "api_unreachable", "at": phase,
                        "message": "UI/API request failed. Check the server URL, network and running UI."}
            status = result["status"]
            if status != 200:
                code, message = {
                    None: ("api_unreachable", "UI/API request failed. Check the server URL, network and running UI."),
                    401: (("credential_required", ANONYMOUS_401_MESSAGE) if self.anonymous else
                          ("credential_refused", "API rejected the credential. Ask the operator for the scoped token.")),
                    403: ("access_refused", "API refused this read. Check the credential and launched run mode."),
                    404: ("run_not_found", "Run not found on this server. Check the URL, run root and literal run ID."),
                    409: ("run_context_changed", "Run context changed or is unavailable. Read state and request fresh handoff."),
                    503: ("source_unavailable", "Run sources are unavailable. Inspect source health before acting."),
                }.get(status, ("api_read_failed", "API read failed. Inspect the server before acting."))
                if status == 404 and phase == "identity":
                    code = "connection_identity_unavailable"
                    message = "Run identity endpoint unavailable. Check the run ID and compatible server version; no broad-state fallback is used."
                return {"ok": False, "status": status, "code": code, "at": phase, "message": message}
            if result.get("truncated") or not isinstance(result.get("body"), dict):
                return {"ok": False, "status": status, "code": "invalid_response", "at": phase,
                        "message": "API returned incomplete connection evidence. Do not act on this check."}
            return {"ok": True, "body": result["body"]}

        identity = read("/harness-identity", "identity")
        if identity.get("ok") is False:
            return identity
        identity = identity["body"]
        generation = identity.get("generation")
        uid = identity.get("run_uid")
        if (type(identity.get("version")) is not int or identity["version"] != 1
                or identity.get("run_id") != run_id or identity.get("mode") != "external_harness"
                or not isinstance(uid, str) or not uid or len(uid) > 256
                or type(identity.get("event_seq")) is not int or identity["event_seq"] < 0
                or identity.get("source_complete") is not True
                or not isinstance(generation, str)
                or re.fullmatch(r"[a-fA-F0-9]{64}", generation) is None):
            return {"ok": False, "status": 200, "code": "invalid_response", "at": "identity",
                    "message": "Identity endpoint did not supply complete supported run identity. Request fresh connection context."}
        # Generation is a hex digest, not a case-sensitive human identifier.
        generation = generation.lower()
        if expected_generation and expected_generation.lower() != generation:
            return {"ok": False, "status": 409, "code": "generation_mismatch", "at": "identity",
                    "message": "This handoff belongs to another run generation. Request fresh context."}
        handoff = read(f"/harness-handoff?expected_generation={generation}", "handoff")
        if handoff.get("ok") is False:
            return handoff
        handoff = handoff["body"]
        # A server without a harness credential is the OPEN UI (doc 82 П1): the reads above already
        # succeeded without one, so the connection is anonymous, not refused.
        paths = handoff.get("server_paths")
        if (handoff.get("run_id") != run_id or handoff.get("run_uid") != uid
                or handoff.get("generation") != generation
                or handoff.get("mode") != "external_harness" or type(handoff.get("credential_configured")) is not bool
                or not isinstance(paths, dict)
                or any(not isinstance(paths.get(key), str) or not paths[key] for key in ("run_root", "run_dir"))
                or (handoff.get("engine_running") is not None and type(handoff["engine_running"]) is not bool)):
            return {"ok": False, "status": 200, "code": "invalid_response", "at": "handoff",
                    "message": "Handoff does not match this external run. Request fresh context before reading progress."}
        progress = read(f"/harness-progress?expected_generation={generation}&brief=true", "progress")
        if progress.get("ok") is False:
            return progress
        progress = progress["body"]
        if (progress.get("generation") != generation or progress.get("run_uid") != uid
                or not self._valid_progress(progress)):
            return {"ok": False, "status": 200, "code": "invalid_response", "at": "context",
                    "message": "Connection evidence does not match this external run. Request fresh context."}
        return {"ok": True, "status": 200, "code": "run_reads_succeeded", "run_id": run_id,
                "generation": generation, "server_paths": {key: paths[key] for key in ("run_root", "run_dir")},
                "credential": "harness_token" if handoff["credential_configured"] else "anonymous",
                "engine_running": handoff.get("engine_running"), "agent_connection": "not_measured",
                "evidence_complete": progress["complete"],
                "source_health": progress.get("source_health"), "next_step": progress.get("next_step"),
                "message": "Live run reads succeeded. Check source health, obligations and engine status before decisions; this check starts no work."}

    @staticmethod
    def _run_identity(run_id: str, expected_generation: str):
        if (not run_id or run_id in (".", "..")
                or any(char in run_id for char in "/\\")):
            raise ValueError("run_id must be one literal run identifier")
        if re.fullmatch(r"[a-fA-F0-9]{64}", expected_generation) is None:
            raise ValueError("expected_generation must be the SHA-256 token from /state")

    def command_receipt(self, run_id: str, expected_generation: str,
                        command_id: str = "", idempotency_key: str = "") -> dict:
        self._run_identity(run_id, expected_generation)
        if bool(command_id) == bool(idempotency_key):
            raise ValueError("Supply exactly one command_id or idempotency_key")
        if command_id and re.fullmatch(r"cmd_[0-9a-f]{32}", command_id) is None:
            raise ValueError("Invalid durable command ID")
        if idempotency_key and (len(idempotency_key) > 512
                                or any(ord(ch) < 32 or ord(ch) == 127 for ch in idempotency_key)):
            raise ValueError("Invalid idempotency key")
        path = f"/api/runs/{quote(run_id, safe='')}/command-receipt?expected_generation={expected_generation}"
        if command_id:
            path += f"&command_id={command_id}"
        result = self._checked_generation(self.request("GET", path, idempotency_key=idempotency_key), expected_generation)
        if result["status"] != 200 or result.get("code"):
            return result
        command = result["body"].get("command")
        if not isinstance(command, dict) or not isinstance(command.get("id"), str) or re.fullmatch(r"cmd_[0-9a-f]{32}", command["id"]) is None:
            return self._read_refusal("invalid_response")
        if idempotency_key:
            # Same pure derivation as server submission/observation, not a second hash rule.
            # Valid keys require no FastAPI import, so a remote MCP client needs no UI extra.
            from looplab.serve.command_identity import command_identity

            command_id = command_identity(idempotency_key)[0]
        if command["id"] != command_id:
            return self._read_refusal("command_mismatch", mismatch=True)
        # Share the UI-free wire constants with the server, not a client status
        # table or an import of its optional FastAPI command implementation.
        from looplab.serve.protocol import (COMMAND_STATUSES, COMMAND_TERMINAL_STATUSES,
                                           COMMAND_RECEIPT_ERROR_CAP, CONTROL_EVENTS)

        page = result["body"]
        status, event = command.get("status"), command.get("event_type")
        seq, error = command.get("event_seq"), command.get("error_code")
        if not (type(page.get("version")) is int and page["version"] == 1
                and type(page.get("terminal")) is bool
                and isinstance(status, str) and status in COMMAND_STATUSES
                and page["terminal"] == (status in COMMAND_TERMINAL_STATUSES)
                and isinstance(event, str) and event in CONTROL_EVENTS
                and "event_seq" in command and (seq is None or (type(seq) is int and seq >= 0))
                and isinstance(error, str) and len(error) <= COMMAND_RECEIPT_ERROR_CAP
                and type(command.get("retryable")) is bool):
            return {"status": 200, "code": "response_incomplete", "outcome": "unavailable",
                    "reason": "invalid_command_receipt",
                    "message": "Command receipt is incomplete or inconsistent. Read the original receipt and current state explicitly before choosing recovery; no worker restart or retry was made."}
        return result


def build_server(api: HarnessAPI):
    try:
        try:
            from mcp.server.mcpserver import MCPServer as FastMCP
        except ImportError:
            from mcp.server.fastmcp import FastMCP
        from mcp.types import ToolAnnotations
    except ImportError:
        from looplab.harness.stdlib_mcp import (
            StdlibMcpServer as FastMCP,
            StdlibToolAnnotations as ToolAnnotations,
        )

    mcp = FastMCP("looplab", instructions=MCP_INSTRUCTIONS)

    @mcp.tool()
    def capabilities() -> dict:
        """Discover LoopLab phases, backend support, limits and control interfaces."""
        return harness_manifest()

    from looplab.core.run_proposal import COMPOSABLE_TASK_GUIDE
    from looplab.harness import composite

    @mcp.tool(description=(
        "Create YOUR external run from a task and start its engine (doc 82): the user's goal in "
        "words becomes a composable `task`; you never write task.json or run `looplab run`. "
        "external_harness is always on; with no `settings` the run gets backend=toy and the "
        "agent-minimal profile (you owe a coded candidate; LoopLab measures). Returns run_id, "
        "generation, ui_url (give it to the user) and next_step. A refused task returns "
        "field_errors: fix and call again with the SAME key (nothing started). A repeat with the "
        "same key after a lost reply resends the saved launch; a new run needs a new key. "
        "dry_run=true validates only. If no LoopLab UI answers and LOOPLAB_HARNESS_URL is unset, "
        "harness-mcp starts one over ./runs (stopped when this MCP session ends; the engine "
        "keeps running).\n" + COMPOSABLE_TASK_GUIDE))
    def start_run(task: dict, key: str, run_id: str | None = None, settings: dict | None = None,
                  dry_run: bool = False, allow_run_id_normalization: bool = False) -> dict:
        return composite.start_run(api, task=task, key=key, run_id=run_id, settings=settings,
                                   dry_run=dry_run,
                                   allow_run_id_normalization=allow_run_id_normalization)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True,
                                         destructiveHint=False, openWorldHint=True))
    def connection_check(run_id: str, expected_generation: str = "") -> dict:
        """Check UI/API access to one launched external run, beyond MCP Connected status.

        Performs GET bounded identity, generation-fenced handoff and compact progress only. Pass
        the copied handoff generation to refuse a replaced run; otherwise discover it.
        Reports fixed diagnostics for refused access, missing run, stale context or
        unavailable API. Does not resume, submit, probe a model or certify agent liveness.
        Progress must include consistent health, obligations and pending counts;
        malformed evidence cannot produce ok=true. Valid incomplete-source diagnostics
        remain readable with evidence_complete=false, not permission to act.
        """
        return api.connection_check(run_id, expected_generation)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    def research_map(run_id: str, expected_generation: str, offset: int = 0, limit: int = 20,
                     collections: Optional[list[str]] = None, cursors: Optional[dict[str, str]] = None,
                     max_bytes: int = 65536, max_items: int = 40) -> dict:
        """Read a whole-response-bounded scientific map. Use each collection's next_cursor; changed collections refuse stale continuations. Declarations are not permissions."""
        api._run_identity(run_id, expected_generation)
        query = {"expected_generation": expected_generation, "offset": offset, "limit": limit,
                 "max_bytes": max_bytes, "max_items": max_items}
        if collections is not None:
            query["collections"] = collections
        if cursors is not None:
            query["cursors"] = json.dumps(cursors, separators=(",", ":"))
        return api._checked_generation(api.request("GET", f"/api/runs/{quote(run_id, safe='')}/research-map?"
            + urlencode(query, doseq=True)), expected_generation)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    def work_claims(run_id: str, expected_generation: str, peers: Optional[list[str]] = None,
                    max_bytes: int = 65536) -> dict:
        """Read optional native work declarations and explicit direction ACK receipts for at most eight selected same-task peers. Subjects are author-declared, overlaps are possible only, ACK is not comprehension. Whole omitted peers are named for an explicit narrower read. This never claims work, acknowledges a direction, grants approval or gates ML."""
        return api.work_claims(run_id, expected_generation, peers, max_bytes)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    def review_research_memo(run_id: str, expected_generation: str, purpose: Literal["scientific", "technical"], memo: dict) -> dict:
        """Preview advisory memo feedback; nothing is published or independently verified."""
        api._run_identity(run_id, expected_generation)
        return api._checked_generation(api.request("POST", f"/api/runs/{quote(run_id, safe='')}/research-memo-review",
            {"expected_generation": expected_generation, "purpose": purpose, "memo": memo}), expected_generation)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    def research_briefing(run_id: str, expected_generation: str, language: Literal["en", "ru"] = "en") -> dict:
        """Read current research, action and GPU context plus report_context. After meaningful outcomes, use its previous overview and the canonical workflow report rubric; refresh receipts before action."""
        api._run_identity(run_id, expected_generation)
        return api._checked_generation(api.request("GET", f"/api/runs/{quote(run_id, safe='')}/research-briefing"
            f"?expected_generation={expected_generation}&language={language}"), expected_generation)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    def readiness_bindings(run_id: str, expected_generation: str) -> dict:
        """Inspect existing late-binding receipts; manifest freshness and admission remain separate."""
        api._run_identity(run_id, expected_generation)
        return api._checked_generation(api.request("GET", f"/api/runs/{quote(run_id, safe='')}/readiness-bindings"
            f"?expected_generation={expected_generation}"), expected_generation)

    @mcp.tool()
    def bind_readiness(run_id: str, body: dict) -> dict:
        """Bind a producer manifest and optionally stream-verify an artifact against an unchanged scope.
        A receipt describes bytes at read time and does not grant execution."""
        api._run_identity(run_id, body.get("expected_generation", ""))
        return api.request("POST", f"/api/runs/{quote(run_id, safe='')}/readiness-bindings", body)

    @mcp.tool()
    def send_agent_handoff(run_id: str, expected_generation: str, action_id: str,
                           recipient_hook: str, reason: str, next_read: str,
                           urgency: Literal["normal", "high"] = "normal") -> dict:
        """Send a self-attested addressed event; it never authorizes or launches work."""
        api._run_identity(run_id, expected_generation)
        return api.request("POST", f"/api/runs/{quote(run_id, safe='')}/agent-handoff", {
            "expected_generation": expected_generation, "action_id": action_id,
            "recipient_hook": recipient_hook, "reason": reason, "next_read": next_read, "urgency": urgency})

    @mcp.tool()
    def acknowledge_agent_event(run_id: str, expected_generation: str, event_id: StrictInt,
                                recipient: str, action_id: str,
                                disposition: Literal["acknowledged", "resolved", "declined"] = "acknowledged") -> dict:
        """Record an optional self-attested event receipt, including operator directions; not comprehension, checkpoint resolution or work authority."""
        api._run_identity(run_id, expected_generation)
        return api.request("POST", f"/api/runs/{quote(run_id, safe='')}/agent-event-ack", {
            "expected_generation": expected_generation, "event_id": event_id,
            "recipient": recipient, "action_id": action_id, "disposition": disposition})

    @mcp.tool()
    def phases(query: str = "") -> list[dict]:
        """Find standard/external decision phases by name, entity or purpose.
        Each phase names the built-in owner and durable read/write surfaces.
        write_access marks owner-only setup actions. A command:TYPE write goes through the
        generation-fenced /api/runs/{run_id}/commands endpoint."""
        return phase_catalog(query)

    @mcp.tool()
    def phase_info(phase_id: str) -> dict:
        """Read a phase's entity, evidence, output actions and command field contracts.
        Local metadata uses the UI-free protocol shared with server validation;
        the remote client needs only [harness], not a local FastAPI server. Use
        matching client/server LoopLab versions and live operation_schema too."""
        phase = phase_detail(phase_id)
        if phase is None:
            return {"error": "unknown phase", "phase_id": phase_id}
        from looplab.serve.protocol import control_request_fields, control_server_fields
        phase["commands"] = {
            # Historical incident details omitted.
            name: {"request_fields": sorted(control_request_fields(name)),
                   "server_derived": sorted(control_server_fields(name))}
            for ref in phase["writes"] if ref.startswith("command:")
            for name in (ref.removeprefix("command:"),)
        }
        if phase_id in ("research", "proposal", "novelty", "implementation"):
            from looplab.core.models import Idea, ResearchMemo
            phase["entity_schema"] = (ResearchMemo if phase_id == "research"
                                      else Idea).model_json_schema()
        return phase

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    def upstream_request(run_id: str, expected_generation: str, proposal_id: str,
                         expected_request_hash: str, offset: int = 0, limit: int = 2048,
                         expected_content_hash: str | None = None) -> dict:
        """Read original proposal bytes, one diagnostic base64 page. Follow next_offset explicitly with content_sha256; assemble and verify all bytes before exact recovery. No work or retry starts."""
        return api.upstream_request(run_id, expected_generation, proposal_id, expected_request_hash,
                                    offset, limit, expected_content_hash)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    def upstream_status(run_id: str, expected_generation: str, offset: int = 0, limit: int = 40,
                        source_node_id: int | None = None, candidate_offset: int = 0, candidate_limit: int = 200) -> dict:
        """Read verified base and independently paged nominations/history. Filter source_node_id or follow candidates.next_offset; use small candidate_limit for narrow replies. No work starts."""
        return api.upstream_status(run_id, expected_generation, offset, limit,
                                   source_node_id, candidate_offset, candidate_limit)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
    def upstream_propose(run_id: str, body: dict) -> dict:
        """Submit Maintainer's generalized patch plus separate recipe, documented old-default flag and critic. Preserve exact body/action_id. Requires stopped engine."""
        return api.upstream_write(run_id, "proposals", body)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
    def upstream_check(run_id: str, body: dict) -> dict:
        """Buy explicit full-source equivalence and operator regression/repair-trigger checks. A lost response never implies a failed check; read history before exact retry."""
        return api.upstream_write(run_id, "check", body)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
    def upstream_advance(run_id: str, body: dict) -> dict:
        """Explicit stopped-engine CAS with current passing evidence_token and expected_base_revision. Only future lifecycles change. Resume separately."""
        return api.upstream_write(run_id, "advance", body)

    @mcp.tool()
    def settings_keys(query: str = "") -> dict:
        """Search all LoopLab Settings names, including advanced settings absent from the UI form."""
        from looplab.core.config import Settings
        names = sorted(name for name in Settings.model_fields
                       if query.casefold() in name.casefold())
        return {"matches": names[:100], "total": len(names)}

    @mcp.tool()
    def setting_info(name: str) -> dict:
        """Read one setting's actual JSON Schema, default and curated operator help."""
        manifest = harness_manifest(include_settings=True)
        schema = manifest["settings_schema"]
        field = schema.get("properties", {}).get(name)
        if field is None:
            return {"error": "unknown setting", "name": name}
        definitions = schema.get("$defs", {})
        needed = {}

        def collect(value):
            if isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, dict):
                ref = value.get("$ref", "")
                prefix = "#/$defs/"
                if isinstance(ref, str) and ref.startswith(prefix):
                    key = ref[len(prefix):]
                    if key in definitions and key not in needed:
                        needed[key] = definitions[key]
                        collect(needed[key])
                for item in value.values():
                    collect(item)

        collect(field)
        curated = next((row for group in manifest["settings_help"].get("groups", [])
                        for row in group.get("fields", []) if row.get("key") == name), None)
        return {"name": name, "schema": field, "definitions": needed,
                "operator_help": curated}

    @mcp.tool()
    def operations(query: str = "", limit: int = 50) -> dict:
        """Search the live LoopLab OpenAPI catalog for reads, settings and controls.
        One authenticated GET, no automatic retry/cache fallback. Check code/outcome:
        transport, HTTP or malformed catalog failures return unavailable evidence,
        not an empty matches list. Repeat discovery explicitly after recovery."""
        return api.operations(query, limit)

    @mcp.tool()
    def operation_schema(path: str) -> dict:
        """Get a route's input/output schema before calling it.
        One authenticated live catalog GET, no automatic retry/cache fallback.
        Check code/outcome before using operations/components: unavailable discovery
        is not evidence that a route is absent. Repeat explicitly after recovery."""
        return api.schema(path)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def run_progress(run_id: str, expected_generation: str, language: Literal["en", "ru"] = "en") -> dict:
        """Read the compact next step, continue/finish gates and source health.
        execution separates recorded node activity from the last-read engine lock
        probe; agent connection is unmeasured. Refresh even without new events.
        language=en|ru selects next-step wording only, with the same obligations
        and read/action references. Older servers may omit the language stamp.
        Use the current generation from /state. Read detail references and phase_info
        before deciding; refresh after events or answers. This performs one GET only,
        returns HTTP failures unchanged, and never retries or submits a candidate.
        Check code/outcome before body: even HTTP 200 can carry unavailable evidence
        when the reply is over cap, not a JSON object or lacks matching generation.
        A different generation returns response_context_mismatch without its body.
        Missing/inconsistent critical health, gates, lifecycle or pending counts return
        invalid_progress/unavailable without body. Valid complete=false diagnostics
        are retained; empty gates must be explicit, and advice grants no permission."""
        return api.run_progress(run_id, expected_generation, language)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def wait_for_next(after: int | None = None, timeout_s: float = 120.0, run_id: str = "",
                      kinds: str = "", limit: int = 50, coalesce: bool = True) -> dict:
        """Block until LoopLab records an actionable event for you, then return it.

        Events: node_evaluated, node_failed (with root exception / signals), stage_failed,
        monitor_question, obligation_due, run_idle (engine waits for your next experiment),
        run_paused, run_finished, gpu_free. Pass the last processed event id as `after`
        (omit it once to subscribe from now; -1 reads the retained history) and keep
        `next_after` for the next call. With coalesce=true a backlog becomes one packet:
        the newest operator direction/lifecycle action per run first, bounded coalesced_history,
        next_after at the newest id and fresh progress when run_id is supplied. coalesce=false
        preserves chronological one-event delivery. timeout_s (<=600) applies when no event
        arrives. Events are nudges, never renewed execution authority."""
        return api.wait_for_next(after, timeout_s, run_id, kinds, limit, coalesce)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def result_notices(run_id: str, expected_generation: str,
                       limit: int = 50, cursor: str | None = None) -> dict:
        """Read current terminal node/run evidence and existing chat interpretations.

        One generation-fenced GET; no automatic paging, retry, submit or resume.
        Pass next_cursor unchanged for older receipts; refresh the latest page after
        draining or changed cursor evidence. Limit 1..200, default 50; reduce it if
        the response exceeds the byte cap. Check status/code/outcome before body:
        malformed, incomplete-page or mismatched-generation HTTP 200 is unavailable,
        not zero results. The version-1 envelope, paging and terminal receipt
        identities/numeric fields are checked; extra fields are retained.
        POST missing interpretations via api_request using current receipt_id and
        evidence_token, a stable action_id and exact body for lost-response retries.
        Commentary never replaces checkpoints/reports or adds an engine wait.
        """
        return api.result_notices(run_id, expected_generation, limit, cursor)

    @mcp.tool()
    def api_request(method: str, path: str, body: dict | None = None,
                    idempotency_key: str = "") -> dict:
        """Call a live /api route using UI authorization and validation. Commands require
        a unique Idempotency-Key and the run's expected_generation in the JSON body;
        reuse the same key only for an exact lost-response retry. HTTP errors are returned
        with their status and body so the agent can handle stale state explicitly.
        Transport loss returns status=null: a write has outcome=unknown, not failed.
        A 5xx write response or incomplete 2xx acknowledgement also has outcome=unknown;
        the received HTTP status is preserved. Do not treat HTTP 200 alone as a receipt.
        The stdio client saves original command and supported run action POSTs locally
        before HTTP. saved_commands/saved_command and saved_actions/saved_action
        recover exact bodies, keys/action IDs and evidence after process loss. Inspect saved
        server receipts before an exact retry; this tool never retries itself."""
        return api.request(method, path, body, idempotency_key)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def command_receipt(run_id: str, expected_generation: str,
                        command_id: str = "", idempotency_key: str = "") -> dict:
        """Observe a saved command after disconnect or a lost POST response.
        Supply exactly one known command_id or the ORIGINAL Idempotency-Key.
        This performs one generation-fenced GET without reconciliation, worker
        restart, retry or resume. A missing/stale receipt does not prove no action
        occurred; read state, events and checkpoints before choosing recovery.
        Check code/outcome before body: a malformed/over-cap HTTP 200 reply is
        unavailable evidence, never proof that a receipt is absent.
        The returned generation and command ID must match the request, including
        the original key's durable ID; response_context_mismatch omits that body.
        Version-1 status/terminal, control event, sequence and error fields must
        be complete and consistent; invalid_command_receipt omits the body.
        Terminal includes rejected/failed, and succeeded inject proves admission,
        not completed training. Extra fields remain compatible.
        """
        return api.command_receipt(run_id, expected_generation, command_id, idempotency_key)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def saved_commands(run_id: str, expected_generation: str, offset: int = 0, limit: int = 20) -> dict:
        """List this MCP client's locally saved original commands after process loss.
        Scoped by server URL, run and generation. Pages 1..100; follow next_offset.
        No HTTP, replay, retry or resume. Empty records do not prove no server effects;
        inspect current state/progress and command_receipt before choosing recovery.
        """
        return api.saved_commands(run_id, expected_generation, offset, limit)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def saved_command(run_id: str, expected_generation: str, command_id: str,
                      offset: int = 0, limit: int = 2048,
                      expected_request_hash: str | None = None) -> dict:
        """Read original request bytes from this client's private command store.
        Assemble base64 chunks, verify chunk_sha256 and the complete request_sha256.
        Keep expected_request_hash across pages. The JSON contains method/path/body/key,
        never the transport credential. Not an applied receipt: read command_receipt
        and fresh progress/checkpoints before an explicit exact retry via api_request.
        No HTTP, automatic paging, retry, work, source repair or engine wait.
        """
        return api.saved_command(run_id, expected_generation, command_id, offset, limit,
                                 expected_request_hash)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def saved_actions(run_id: str, expected_generation: str, offset: int = 0, limit: int = 20) -> dict:
        """List this client's original semantic action requests after process loss.
        Covers decisions/reviews, checkpoints, hypotheses, selection verify/values,
        lessons/skill-candidates, result commentary and upstream operations. Scoped by
        server/run/generation; pages 1..100. Each request_id identifies local intent,
        not server approval. No HTTP, retry, resume or writer election. Check current
        progress, source health and original server receipts before choosing recovery.
        """
        return api.saved_actions(run_id, expected_generation, offset, limit)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def saved_action(run_id: str, expected_generation: str, request_id: str,
                     offset: int = 0, limit: int = 2048,
                     expected_request_hash: str | None = None) -> dict:
        """Read the exact original action request from this client's private store.
        Assemble base64 chunks and verify chunk_sha256/request_sha256, keeping
        expected_request_hash across pages. JSON retains method/path/body/key, action_id
        and original evidence revisions/tokens. Never replace evidence in a recovered
        request: exact retry acknowledges an old action, not current evidence approval.
        Read fresh server progress/receipts; choose any retry explicitly via api_request.
        No HTTP, automatic paging, retry, repair, resume or engine wait.
        """
        return api.saved_action(run_id, expected_generation, request_id, offset, limit,
                                expected_request_hash)

    _campaign_tools(mcp, api, ToolAnnotations)
    return mcp


def _campaign_tools(mcp, api, ToolAnnotations) -> None:
    """The campaign surface (doc 81): protocol amendments, per-query uploads, LoopLab-computed
    comparisons, super-task grouping, and the composite submit/finish/retry operations."""
    from looplab.harness import composite

    @mcp.tool()
    def amend_protocol(run_id: str, expected_generation: str,
                       kind: Literal["experiment", "task", "files", "budget", "evaluation_contract"],
                       reason: str, action_id: str, experiment: dict | None = None,
                       task: dict | None = None, files: list[dict] | None = None,
                       budget: dict | None = None, evaluation_contract: dict | None = None) -> dict:
        """Append to this run's protocol journal instead of starting a new run.
        kind=experiment pre-registers {experiment_id, hypothesis, arms, tests, metrics, contrasts,
        correction}; registrations are immutable (supersede with a new id). kind=task changes
        eval inputs / protect list / data mounts, or eval_command={expected:[argv],command:[argv]}
        for a CAS update of a direct command only (profiles, reader, inputs unchanged);
        kind=files changes base-repo files (protected
        ones included) with expected_sha256 CAS — both need a STOPPED engine (pause first) and
        record a diff. kind=budget adds nodes with a reason within the operator's cap.
        kind=evaluation_contract records a versioned declaration (action=declare with
        expected_version and contract), independent review or operator attestation in the
        same journal. Review and attestation require owner access.
        Every row names you as author. Exact retry with the same action_id replays."""
        body = {"expected_generation": expected_generation, "action_id": action_id, "kind": kind,
                "reason": reason}
        for name, value in (("experiment", experiment), ("task", task), ("files", files),
                            ("budget", budget), ("evaluation_contract", evaluation_contract)):
            if value is not None:
                body[name] = value
        return api.request("POST", f"/api/runs/{quote(run_id, safe='')}/protocol/amendments", body)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def run_protocol(run_id: str) -> dict:
        """Read the run's pre-registered experiments, amendment audit trail and operator policy."""
        return api.request("GET", f"/api/runs/{quote(run_id, safe='')}/protocol")

    @mcp.tool()
    def upload_per_query(run_id: str, expected_generation: str, node_id: int, path: str,
                         metrics: dict, action_id: str, test_label: str | None = None,
                         experiment_id: str | None = None, arm: str | None = None,
                         query_key: str = "keys", cluster_key: str | None = "users",
                         measured_check: dict | None = None, dry_run: bool = False) -> dict:
        """Metadata is checked before file read; dry_run checks only metadata. Send a TERMINAL node's per-query arrays (local .npz or .json, <=24 MB) so LoopLab can
        compare models itself. The request is spooled client-side until answered; an empty path
        resends the spooled body for this action_id. metrics: {name: {kind: mean, array, columns?} | {kind: ratio, num,
        den, columns?}}; columns selects 2-D columns before the row sum. LoopLab derives the shared
        test id from query ids + clusters (users), and measured_check={metric, node_metric?}
        compares the upload's mean with the metric LoopLab measured. experiment_id+arm binds the
        node to a registered experiment arm."""
        return composite.upload_per_query(
            api, run_id, expected_generation, node_id=node_id, path=path, metrics=metrics,
            action_id=action_id, test_label=test_label, experiment_id=experiment_id, arm=arm,
            query_key=query_key, cluster_key=cluster_key, measured_check=measured_check, dry_run=dry_run)

    @mcp.tool()
    def resume_per_query_upload(run_id: str, action_id: str) -> dict:
        """Resend a per-query upload this client spooled (the exact request bytes, kept until
        LoopLab answered) — after a transport error, a 5xx or a lost turn — without the file.
        LoopLab is idempotent on action_id: a body it already accepted returns its receipt."""
        return composite.resume_per_query_upload(api, run_id, action_id)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def pending_per_query_uploads(run_id: str = "") -> dict:
        """Per-query uploads this client spooled that have no definite answer yet."""
        if api.uploads is None:
            return {"source": "client", "outcome": "unavailable", "code": "client_requests_disabled"}
        return {"source": "client", "pending": api.uploads.pending(run_id or None)}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def compare_experiment(run_id: str, experiment_id: str, bootstrap: int | None = None) -> dict:
        """LoopLab's paired comparison for a registered experiment: per contrast delta, user-
        clustered 95% CI, p, Holm-adjusted p within its family, provenance and caveats. Quote
        these numbers; never compute your own in place of them."""
        query = f"?bootstrap={int(bootstrap)}" if bootstrap else ""
        return api.request("GET", f"/api/runs/{quote(run_id, safe='')}/experiments/"
                                  f"{quote(experiment_id, safe='')}/comparison{query}")

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def composite_gate(contract: dict, evidence: dict) -> dict:
        """Evaluate a versioned multi-cohort Composite Gate Contract with paired CIs and Holm.
        Returns PASS/FAIL/UNKNOWN and a deterministic verdict digest; never changes the champion."""
        return api.request("POST", "/api/composite-gate", {"contract": contract,
                                                            "evidence": evidence})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def shared_test_leaderboard(test_id: str, metric: str | None = None,
                                reference: str | None = None,
                                direction: str | None = None) -> dict:
        """Every node of every run under this root scored on one shared test id; reference=
        'run_id:node_id' adds paired deltas against that node. direction='min' ranks a
        lower-is-better metric (default: what the runs' experiments declare, else max)."""
        from urllib.parse import urlencode as _urlencode
        params = {k: v for k, v in (("metric", metric), ("reference", reference),
                                    ("direction", direction)) if v}
        return api.request("GET", f"/api/shared-tests/{quote(test_id, safe='')}"
                                  + (f"?{_urlencode(params)}" if params else ""))

    @mcp.tool()
    def campaign_supertask(name: str, run_ids: list[str], supertask_id: str | None = None) -> dict:
        """Group related runs into a super-task (created by name if absent). Use it when a
        campaign genuinely needs several runs (incompatible task or protected code); otherwise keep
        experiments in one run with amend_protocol."""
        return composite.campaign_supertask(api, name, run_ids, supertask_id)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def campaign_report(supertask_id: str) -> dict:
        """The super-task's campaign report: computed contrast tables, shared-test leaderboards and
        the current narrative revision (read it before publishing a new narrative)."""
        return api.request("GET", f"/api/supertasks/{quote(supertask_id, safe='')}/campaign")

    @mcp.tool()
    def publish_campaign_narrative(supertask_id: str, body_markdown: str, action_id: str,
                                   expected_revision: int, title: str | None = None,
                                   key_findings: list[str] | None = None, limitations: list[str] | None = None,
                                   next_steps: list[str] | None = None) -> dict:
        """Publish the campaign narrative (markdown; GFM tables allowed). Cite LoopLab's computed
        contrasts; the UI shows prose and computed tables apart. CAS on expected_revision."""
        return api.request("POST", f"/api/supertasks/{quote(supertask_id, safe='')}/campaign/narrative", {
            "action_id": action_id, "expected_revision": expected_revision, "title": title,
            "body_markdown": body_markdown, "key_findings": key_findings or [],
            **({"limitations": limitations} if limitations else {}),
            **({"next_steps": next_steps} if next_steps else {})})

    @mcp.tool()
    def submit_experiment(run_id: str, expected_generation: str, key: str, idea: dict,
                          files: dict | None = None, code: str | None = None,
                          deleted: list[str] | None = None, parent_id: int | None = None,
                          research_question: dict | None = None, experiment: dict | None = None,
                          experiment_reason: str = "", memo: dict | None = None,
                          decisions: dict | None = None, dry_run: bool = False,
                          code_from: dict | None = None, parent_ids: list[int] | None = None,
                          parent_generations: dict | None = None,
                          node_kind: str | None = None, uses: list[int] | None = None,
                          pre_stages: list[dict] | None = None, job_role: str | None = None,
                          expected_evaluator_digest: str | None = None) -> dict:
        """One call for the whole admission ceremony: pre-register `experiment` (protocol
        journal), add `research_question` {id, statement?, concepts?} and file the idea under it,
        publish `memo`, record `decisions` {phase: {reason, alternatives?}} the run requires,
        then inject the candidate (idea with concepts + its code). Code: code_from={"worktree":
        name} (the default: a code_worktree you edited/committed, `git merge nodes/n<id>` to
        combine experiments), {"patch": diff} or {"git": {"repo": abs path, "ref": branch}} (your
        own branch, merged onto the run's base; overlaps are named conflicts) — OR files/code.
        pre_stages declares preceding prep/train stages through the same server validator as
        looplab_stages.json; LoopLab still appends the operator's protected score and enforces the
        task's stage-manifest edit surface. code_from is previewed first, so a refusal writes nothing.
        parent_ids lists every merged node (exclusive with parent_id). node_kind="artifact" prepares
        unranked data; uses names evaluated nodes whose lifecycle-pinned workdirs this candidate reads.
        job_role declares prepare/profile/fit/score/recovery for UI and the operator's optimization-only
        execution fence. dry_run=true lists missing obligations, the plan and the changed paths without writing.
        Stops at the first failed step; repeat with the SAME key to resume — completed steps replay
        their receipts; a new candidate needs a new key."""
        return composite.submit_experiment(
            api, run_id, expected_generation, key=key, idea=idea, files=files, code=code,
            deleted=deleted, parent_id=parent_id, research_question=research_question,
            experiment=experiment, experiment_reason=experiment_reason, memo=memo,
            decisions=decisions, dry_run=dry_run, code_from=code_from, parent_ids=parent_ids,
            parent_generations=parent_generations, node_kind=node_kind, uses=uses,
            pre_stages=pre_stages, job_role=job_role,
            expected_evaluator_digest=expected_evaluator_digest)

    def _code_path(run_id: str, expected_generation: str, suffix: str) -> str:
        api._run_identity(run_id, expected_generation)
        return f"/api/runs/{quote(run_id, safe='')}/code/{suffix}"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                        idempotentHint=False, openWorldHint=False))
    def code_worktree(run_id: str, expected_generation: str, name: str, start: str = "base",
                      path: str | None = None) -> dict:
        """THE DEFAULT WAY TO WRITE CODE: a git worktree of the run's code (its private
        repository, never the operator's) at the active base, or start="node:<id>", on branch
        agent/<name>. Edit, run and commit there; `git merge nodes/n<id>` combines another
        experiment's change. Then submit_experiment(code_from={"worktree": name},
        parent_ids=[...every merged node]). path= puts it on persistent disk outside the run
        directory (tmpfs runs); never inside the operator's source tree. Returns path, branch,
        start_commit and a guide. A second call with the same name is refused (409)."""
        body = {"name": name, "start": start, "expected_generation": expected_generation}
        if path:
            body["path"] = path
        return api.request("POST", _code_path(run_id, expected_generation, "worktrees"), body)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def code_worktrees(run_id: str, expected_generation: str) -> dict:
        """List this run's agent worktrees: path, branch, start, HEAD now and stale_base (the run's
        base advanced since it was made: merge `base` into it or start a new one). Starts no work."""
        return api._checked_generation(api.request(
            "GET", _code_path(run_id, expected_generation, "worktrees")
            + f"?expected_generation={expected_generation}"), expected_generation)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                        idempotentHint=True, openWorldHint=False))
    def code_overlay(run_id: str, expected_generation: str, worktree: str | None = None,
                     patch: str | None = None, git: dict | None = None,
                     start: str = "base") -> dict:
        """Preview what a submission's code becomes — exactly one of worktree=name, patch=diff
        (against start) or git={"repo": abs path, "ref": branch|commit} (a foreign branch, e.g. a
        Claude Code worktree branch, fetched read-only and three-way merged onto the run's base;
        overlapping edits are a 409 naming the paths; git.repo must be the run's source repository
        or a worktree of it). Returns changed/deleted paths with sizes, stale_base and warnings.
        Refused like the submission: an empty change, a base advanced under changed paths (409
        code_from_stale_base: `git merge base`). Submits nothing; writes only run-private objects."""
        body: dict = {"expected_generation": expected_generation, "include_files": False}
        for field, value in (("worktree", worktree), ("patch", patch), ("git", git)):
            if value is not None:
                body[field] = value
        if patch is not None:
            body["start"] = start or "base"
        return api.request("POST", _code_path(run_id, expected_generation, "overlay"), body,
                           read_only=True)

    @mcp.tool()
    def finish_run(run_id: str, expected_generation: str, key: str, report: dict | None = None,
                   reviews: list[dict] | None = None, reason: str = "campaign complete",
                   dry_run: bool = False) -> dict:
        """Publish the final report (report_generated content), the run-end reviews
        ({phase_id, decision, reason, evidence?}) and finalize the run, after reading the finish
        gates. Before authoring, read research_briefing.report_context and the canonical workflow
        report rubric; update the cumulative overview with evidence and limitations. After publication,
        read the saved report and fresh briefing; review report_fields_empty, references and meaning.
        Explain inapplicability rather than inventing evidence. This guidance adds no gate. dry_run=true shows the gates and plan. Same-key repeat resumes."""
        return composite.finish_run(api, run_id, expected_generation, key=key, report=report,
                                    reviews=reviews, reason=reason, dry_run=dry_run)

    @mcp.tool()
    def stop_node(run_id: str, expected_generation: str, node_id: int, key: str,
                  reason: str, generation: int | None = None) -> dict:
        """Abort one exact active attempt, unlike pause (which only withholds new work).
        Returns the abort receipt, fresh node/engine/GPU observations and checkpoint=not_collected:
        abort never proves save-on-stop or that unsaved steps became a checkpoint."""
        return composite.stop_node(api, run_id, expected_generation, node_id=node_id,
                                   key=key, reason=reason, generation=generation)

    @mcp.tool()
    def retry_node(run_id: str, expected_generation: str, node_id: int, key: str,
                   from_stage: str = "eval", generation: int | None = None,
                   resume_inputs: list[dict] | None = None) -> dict:
        """Retry a failed node's setup/launch as a NEW ATTEMPT of the same node (node_reset from
        eval or a later stage) — not a new node, not a new run. Earlier attempts keep their
        terminal rows; their stage logs are archived under attempt_logs/. Declare optional
        resume_inputs=[{path, kind?, sha256?, source_attempt?, receipt_path?}] to verify external
        durable dependencies before rematerializing workdir. If the fix needs a protected
        file or input, amend_protocol (kind=files/task) first, with the engine paused."""
        return composite.retry_node(api, run_id, expected_generation, node_id=node_id, key=key,
                                    from_stage=from_stage, generation=generation,
                                    resume_inputs=resume_inputs)

    @mcp.tool()
    def upload_per_query_slices(
        run_id: str,
        expected_generation: str,
        node_id: int,
        action_id: str,
        metrics: dict,
        path: str | None = None,
        rows: list[dict] | None = None,
        query_key: str = "id",
        cluster_key: str | None = None,
        slice_key: str = "family",
        include_all: bool = True,
        experiment_id: str | None = None,
        arm: str | None = None,
        measured_check: dict | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Upload `all` plus every distinct `row[slice_key]` cohort from ONE CSV/JSONL/JSON table."""
        return composite.upload_per_query_slices(
            api,
            run_id,
            expected_generation,
            node_id=node_id,
            action_id=action_id,
            metrics=metrics,
            path=path,
            rows=rows,
            query_key=query_key,
            cluster_key=cluster_key,
            slice_key=slice_key,
            include_all=include_all,
            experiment_id=experiment_id,
            arm=arm,
            measured_check=measured_check,
            dry_run=dry_run,
        )

    @mcp.tool()
    def submit_eval_arms(
        run_id: str,
        expected_generation: str,
        key: str,
        arms: list[dict],
        experiment: dict | None = None,
        experiment_reason: str = "",
        decisions: dict | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Submit multiple ready-made evaluation arms in one call without a dummy `train` stage."""
        return composite.submit_eval_arms(
            api,
            run_id,
            expected_generation,
            key=key,
            arms=arms,
            experiment=experiment,
            experiment_reason=experiment_reason,
            decisions=decisions,
            dry_run=dry_run,
        )


def stdio_credential(token: str | None = None) -> str:
    """The credential `harness-mcp` sends: a scoped token, or "" for the anonymous (open UI) path.

    No token is the default (doc 82 П1): the UI's owner login is off unless configured, so the agent
    connects with nothing. Refused instead: an explicit but unusable token (never a fallback to the
    environment), a token equal to `LOOPLAB_UI_TOKEN`, and an environment that carries only
    `LOOPLAB_UI_TOKEN` — that server is protected, and the owner secret is never sent.
    """
    owner = os.environ.get("LOOPLAB_UI_TOKEN", "")
    if token is not None:
        credential = token
        if not credential.strip() or credential == "${LOOPLAB_HARNESS_TOKEN}":
            raise ConfigRefusal("The explicit harness credential is empty. Unset it to connect "
                                "anonymously to an open UI, or pass the scoped LOOPLAB_HARNESS_TOKEN.")
    else:
        credential = os.environ.get("LOOPLAB_HARNESS_TOKEN", "")
        if not credential.strip() or credential == "${LOOPLAB_HARNESS_TOKEN}":
            if owner.strip():
                raise ConfigRefusal("This MCP environment carries LOOPLAB_UI_TOKEN but no "
                                    "LOOPLAB_HARNESS_TOKEN: the UI is protected. Remove LOOPLAB_UI_TOKEN "
                                    "from the MCP process and set a distinct scoped LOOPLAB_HARNESS_TOKEN; "
                                    "harness-mcp never uses the owner credential.")
            return ""
    if any(ord(char) < 32 or ord(char) > 126 for char in credential):
        raise ConfigRefusal("LOOPLAB_HARNESS_TOKEN must be printable ASCII without control characters.")
    if credential == owner:
        raise ConfigRefusal("The harness credential must differ from LOOPLAB_UI_TOKEN.")
    return credential


def run_stdio(url: str | None = None, token: str | None = None) -> None:
    credential = stdio_credential(token)
    explicit = url or os.environ.get("LOOPLAB_HARNESS_URL", "")
    # The default address is the one `looplab ui` and the autostart below bind (LOOPLAB_UI_PORT).
    if not explicit:
        try:
            port = int(os.environ.get("LOOPLAB_UI_PORT") or 8765)
            if not 1 <= port <= 65535:
                raise ValueError("port out of range")
        except ValueError as exc:
            raise ConfigRefusal("LOOPLAB_UI_PORT must be an integer in 1..65535.") from exc
    api = HarnessAPI(explicit or f"http://127.0.0.1:{port}", credential)
    if not explicit and not credential:
        # The beginner's path (doc 82 П3): no URL, no token. `start_run` may start a private UI over
        # the agent's run root when none answers; a URL or a token means a server the operator runs.
        api.autostart_root = Path(os.environ.get("LOOPLAB_RUN_ROOT") or "runs").resolve()
    try:
        directory = os.environ.get("LOOPLAB_HARNESS_REQUEST_DIR") or Path.home() / ".looplab" / "harness-requests"
        api._bind_stores(directory, uploads=False)
        build_server(api).run(transport="stdio")
    finally:
        api.client.close()
        if api.autostart_child is not None:
            from looplab.serve.tui_format import stop_server
            stop_server(api.autostart_child)
