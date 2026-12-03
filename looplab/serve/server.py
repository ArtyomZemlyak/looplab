"""Live UI server (opt-in `[ui]` extra) — a SEPARATE read/control process, never imported by the
engine or the offline test suite (ADR-18: the engine is a process, not a server). It tails each
run's append-only `events.jsonl`, folds it with `replay.fold`, streams the current state to the
browser over SSE, serves the built React assets, and turns UI actions into APPENDED control
events (`EventStore.append`, the same files-as-truth primitive as `LoopLab approve`). It also
spawns/resumes engine runs as subprocesses so a browser can drive a live run end-to-end.

Reuses the canonical projections: `replay.fold`, `eventstore.iter_event_jsonl`,
`traceview.build_trace_view`,
`Settings.masked_snapshot`. No new source of truth lives here.

Run it via `LoopLab ui --run-root runs/` (the CLI lazily imports this so the core stays zero-dep).

BACKLOG §4: `make_app` is still the SOLE public factory, but its former 2,600-line closure is split
across `serve/appstate.py` (shared state + canonical read helpers), `serve/engine_proc.py`,
`serve/jobs.py`, `serve/settings_store.py`, `serve/llm_context.py`, `serve/artifacts.py` and the
route modules under `serve/routers/`. This module keeps the app assembly (middleware, router
include ORDER, static/auth) and the historical re-exports (`looplab.server.<name>` import paths and
the `looplab.server.make_llm_client` monkeypatch point keep working).
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import subprocess  # noqa: F401 — kept as a module attribute: tests patch `looplab.server.subprocess.Popen`
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import anyio

# The wire-protocol names this server shares with the TUI + React UI live in `serve/protocol.py`.
# CONTROL_EVENTS and POLL_SECONDS are re-exported here (imported, not aliased) so the historical
# `looplab.serve.server.CONTROL_EVENTS` import path keeps working for tests and callers.
from looplab.serve.protocol import CONTROL_EVENTS, POLL_SECONDS  # noqa: F401 — re-exports
# The LLM client factory is re-exported as a module attribute ON PURPOSE: tests (and operator
# tooling) monkeypatch `looplab.server.make_llm_client`, and every router resolves it late through
# this module (`AppState.make_llm_client`), so the single historical patch point still covers them.
from looplab.adapters.tasks import make_llm_client  # noqa: F401 — patchable re-export
from looplab.core.errors import EnvironmentRefusal
from looplab.serve.engine_proc import (  # noqa: F401 — _engine_alive/_kill_process_tree re-exported
    _engine_alive, _kill_process_tree, _on_shared_hub, install_reap_hooks,
    install_resume_reconcile_hooks, sweep_stale_lifecycle_locks)
from looplab.serve.principal import (ANONYMOUS_PRINCIPAL, LOCAL_PRINCIPAL, OWNER_PRINCIPAL,
                                     review_principal, stamp as _stamp_principal,
                                     declared_agent_client, stamp_agent_client,
                                     stamp_agent_token)
from looplab.serve.owner_token import (
    log_owner_token_decision, on_shared_origin, resolve_owner_token)
from looplab.serve.projects import ProjectStore
from looplab.serve.reviews import REVIEW_HEADER, ReviewError, ReviewStore, review_request_allowed
from looplab.serve.schemas import _GenesisSpec  # noqa: F401 — historical pure-model re-export
from looplab.serve.settings_store import SettingsStore

_log = logging.getLogger("looplab.server")

# These imports require the [ui] extra; importing this module without it raises a clear error.
try:
    from fastapi import FastAPI, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.middleware.gzip import GZipMiddleware
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles
except ModuleNotFoundError as e:  # allow importing pure re-exports without the [ui] extra
    if e.name != "fastapi":
        raise
    FastAPI = Request = CORSMiddleware = GZipMiddleware = FileResponse = HTMLResponse = JSONResponse = StaticFiles = None  # type: ignore[assignment,misc]

# Historical `looplab.server.<name>` import paths for the boss/genesis models + mappers (tests and
# operator tooling import these from here; the definitions moved with their routes).
from looplab.serve.routers.boss import (  # noqa: E402, F401 — re-exports after optional UI probe
    _Action, _Plan, _action_to_control, _plan_to_actions)
# Per-theme rollup for the cross-run map: {theme: {count, best_metric}}. Now lives in `digest` so the
# Researcher's working-set digest and this UI endpoint share one definition.
from looplab.events.digest import theme_rollup as _theme_rollup  # noqa: E402, F401 — re-export


def _ui_dist() -> Path:
    """Built React assets. Override with LOOPLAB_UI_DIST; default <repo>/ui/dist.

    Single source of truth shared with `uibuild` (the on-launch auto-builder)."""
    from looplab.serve.uibuild import ui_dist_dir
    return ui_dist_dir()


_IMMUTABLE_ASSET_CACHE = "public, max-age=31536000, immutable"
_REVALIDATE_ASSET_CACHE = "no-cache"
_CONTENT_HASHED_ASSET = re.compile(r"-[A-Za-z0-9_-]{8,}\.[^/]+$")
_API_REQUEST_BODY_MAX = 2_000_000
# The ONE route that carries a binary payload: a node's per-query evaluation arrays (doc 81), base64
# in JSON. A 40k-query `.npz` of four arrays is ~2 MB before encoding, so the general bound refused
# every real upload; this route alone gets a larger envelope, and only for that path shape.
_API_REQUEST_BODY_ROUTE_MAX = ((re.compile(r"/api/runs/[^/]+/per-query"), 32_000_000),)


def _route_body_limit(path: str, default: int) -> int:
    for pattern, limit in _API_REQUEST_BODY_ROUTE_MAX:
        if pattern.fullmatch(path):
            return max(default, limit)
    return default


def _is_live_sse_path(path: str) -> bool:
    """The two streaming routes that must bypass compression on every supported Starlette version."""
    parts = str(path or "").strip("/").split("/")
    # Match an exact route suffix so deployments that leave a proxy/root-path prefix in
    # ``scope["path"]`` retain the same no-buffering contract without accepting lookalike routes.
    return ((len(parts) >= 4 and parts[-4:-2] == ["api", "runs"] and parts[-1] == "events")
            or (len(parts) >= 5 and parts[-5:-2] == ["api", "assistant", "sessions"]
                and parts[-1] == "message_stream"))


def _scope_route_path(scope) -> str:
    """Return the route-local path for stripping and non-stripping ASGI ``root_path`` setups."""
    path = str(scope.get("path") or "")
    root_path = str(scope.get("root_path") or "").rstrip("/")
    if root_path and (path == root_path or path.startswith(root_path + "/")):
        return path[len(root_path):] or "/"
    return path


class _SSESafeGZipMiddleware:
    """Use Starlette gzip while guaranteeing known live streams never enter its responder.

    Current Starlette also excludes ``text/event-stream`` by content type. The route guard keeps the
    no-buffering invariant true on the project's older supported FastAPI/Starlette combinations too.
    """

    def __init__(self, app, *, minimum_size: int = 500, compresslevel: int = 6):
        self.app = app
        self.compressed = GZipMiddleware(
            app, minimum_size=minimum_size, compresslevel=compresslevel)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and _is_live_sse_path(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        await self.compressed(scope, receive, send)


class _RequestFoldMemoMiddleware:
    """One `fold(events.jsonl)` per (run, file identity) for the duration of one request.

    Measured on the routers: two folds per `GET .../config`, three plus a full read per PUT, two per
    artifact read and two per 4 s metrics poll — each re-reading and re-folding a whole log whose
    `node_created` rows embed full file sets. The memo itself and the argument for its safety live in
    `appstate.py::AppState.state`; this class is only where the scope is installed.

    PURE ASGI, deliberately NOT `@app.middleware("http")`. That decorator is Starlette's
    `BaseHTTPMiddleware`, which spawns a task group and a memory-stream pair PER REQUEST — a real
    cost, and a documented hazard around streaming responses, which this app serves (SSE). A read
    optimization must not add either. The plain ASGI shape wraps the handler with a `ContextVar`
    set/reset and nothing else; `anyio`/Starlette copy the context into the threadpool, so a sync
    route handler sees the memo, and the value is a dict MUTATED IN PLACE for that reason — a
    `set()` inside the worker thread would not propagate back.

    RELEASED WHEN A RESPONSE STARTS STREAMING. Unlike the decorator form, a pure-ASGI wrapper stays
    active for the whole response body, so an SSE connection open for hours would otherwise hold up
    to `_REQUEST_FOLD_MEMO_MAX` folded states for that long. Clearing at the first chunk keeps the
    win where the repeat folds actually are (the handler, before it answers) and gives the generator
    the uncached behaviour it had.
    """

    def __init__(self, app):
        self.app = app
        # DEFERRED, like `make_app`'s own `AppState` import and for the same reason: `server.py` must
        # stay importable WITHOUT the `[ui]` extra — the CLI imports it for its re-exports, and
        # `appstate` imports `fastapi` at module scope. `tests/test_event_types.py::
        # test_server_reexports_and_cli_stay_friendly_without_ui_extra` is what says so, and a
        # top-level import here failed it. Once per app rather than once per request: this class is
        # constructed inside `make_app`, where the extra is present by definition.
        from looplab.serve.appstate import request_fold_scope
        self._scope = request_fold_scope

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        with self._scope() as memo:
            async def _send(message):
                if message.get("type") == "http.response.body" and message.get("more_body"):
                    memo.clear()
                await send(message)

            await self.app(scope, receive, _send)


class _APIRequestBodyLimitMiddleware:
    """Bound every API request body, including chunked requests without Content-Length.

    The UI has no binary upload endpoint; its largest legitimate payloads are authoring text and
    structured launch/chat requests. Buffering at most two megabytes before dispatch gives every
    router the same hard memory envelope and prevents a handler that calls ``request.json()`` or
    ``request.body()`` from allocating an attacker-controlled body first. Static assets and HTML do
    not pass through this path.
    """

    def __init__(self, app, *, max_bytes: int = _API_REQUEST_BODY_MAX):
        self.app = app
        self.max_bytes = max(1, int(max_bytes))

    async def _reject(self, send, status: int, detail: str) -> None:
        body = json.dumps({"detail": detail}, separators=(",", ":")).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not _scope_route_path(scope).startswith("/api/"):
            await self.app(scope, receive, send)
            return

        limit = _route_body_limit(_scope_route_path(scope), self.max_bytes)
        headers = {bytes(k).lower(): bytes(v) for k, v in scope.get("headers", [])}
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                declared = int(raw_length)
            except (TypeError, ValueError):
                await self._reject(send, 400, "invalid Content-Length")
                return
            if declared < 0:
                await self._reject(send, 400, "invalid Content-Length")
                return
            if declared > limit:
                await self._reject(send, 413, "API request body is too large")
                return

        buffered = bytearray()
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                # Preserve the disconnect for the downstream request object; no response is fabricated.
                async def disconnected():
                    return {"type": "http.disconnect"}
                await self.app(scope, disconnected, send)
                return
            if message.get("type") != "http.request":
                continue
            chunk = message.get("body") or b""
            # Reject before copying an attacker-sized ASGI chunk. Extending first
            # defeats the advertised memory envelope even though the eventual response is 413.
            if len(chunk) > limit - len(buffered):
                await self._reject(send, 413, "API request body is too large")
                return
            buffered.extend(chunk)
            if not message.get("more_body", False):
                break

        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(buffered), "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


def _vite_manifest_assets(directory: Path) -> set[str]:
    """Return asset-relative paths that Vite's build manifest marks as versioned outputs."""
    manifest_path = directory.parent / ".vite" / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(manifest, dict):
        return set()

    assets: set[str] = set()
    for entry in manifest.values():
        if not isinstance(entry, dict):
            continue
        candidates = [entry.get("file")]
        for key in ("css", "assets"):
            values = entry.get(key)
            if isinstance(values, list):
                candidates.extend(values)
        for candidate in candidates:
            if not isinstance(candidate, str):
                continue
            normalized = candidate.replace("\\", "/")
            while normalized.startswith("./"):
                normalized = normalized[2:]
            normalized = normalized.lstrip("/")
            if normalized.startswith("assets/"):
                relative = normalized[len("assets/"):]
                # Manifest membership proves the file belongs to this build, but a custom Vite output
                # can still emit a stable URL such as assets/runtime.js. A one-year immutable policy is
                # safe only when the URL itself also carries Vite's content fingerprint.
                if _CONTENT_HASHED_ASSET.search(relative):
                    assets.add(relative)
    return assets


def _immutable_static_files(directory: Path):
    """StaticFiles with immutable caching only for outputs named by Vite's build manifest."""
    if StaticFiles is None:  # pragma: no cover - make_app rejects the missing UI extra first
        raise _ui_extra_error("fastapi")
    immutable_paths = _vite_manifest_assets(directory)

    class _ImmutableStaticFiles(StaticFiles):
        async def get_response(self, path, scope):
            response = await super().get_response(path, scope)
            # Preserve the policy on conditional hits too; a 304 updates the cached representation's
            # metadata and must not silently downgrade it to heuristic browser caching.
            if response.status_code in (200, 304):
                normalized = str(path).replace("\\", "/").lstrip("/")
                response.headers["Cache-Control"] = (
                    _IMMUTABLE_ASSET_CACHE
                    if normalized in immutable_paths
                    else _REVALIDATE_ASSET_CACHE
                )
            return response

    return _ImmutableStaticFiles(directory=str(directory))


# P1-3 default-deny route scoping: when a UI token is set, EVERY /api/ request needs it (reads too,
# not just mutations + an enumerated sensitive list — a new sensitive route that wasn't added to that
# list used to leak; deny-default closes that whole class). The ONLY exceptions are the light,
# non-sensitive routes an untokened monitor legitimately needs — kept to zero-model liveness. The
# authenticated UI attaches the token to every request (ui/src/api.js::_authHeaders), so this never
# affects it, only an untokened same-origin caller. (The old `_RAW_GET_*` sensitive enumeration is now
# subsumed by deny-default; kept below only as documentation of the raw surface.)
_SAFE_UNAUTH_API = (
    "/api/health",
    # The tokenless owner shell must learn whether it needs to show the unlock gate. This endpoint
    # exposes only two booleans and performs no model/disk work.
    "/api/auth/status",
)


def _unauth_api_ok(p: str) -> bool:
    """Whether an /api/ path is safe to serve WITHOUT the UI token.

    Run-state SSE is intentionally not exempt: even its redacted projection is private portfolio state,
    and the React client now consumes it through authenticated fetch-SSE rather than headerless
    ``EventSource``.
    """
    return (p in _SAFE_UNAUTH_API
            # The share route (routers/assistant.py::assistant_shared_header) is INTENTIONALLY untokened and returns
            # only the read-only, separately-redacted transcript (_shared_message / _shared_text) — so a
            # share link works for a non-token holder. Default-deny would otherwise 401 it (F21).
            or p == "/api/assistant/shared"
            or p.startswith("/api/assistant/shared/"))
_RAW_GET_SUFFIX = ("/artifact", "/artifacts", "/log", "/log-page", "/logs", "/agents_md", "/chat-log",
                   "/conversation", "/assistant/permissions", "/assistant/progress")
_RAW_GET_EXACT = ("/api/prompts", "/api/skills", "/api/knowledge", "/api/memory")


def _ui_extra_error(missing: str) -> ModuleNotFoundError:
    return ModuleNotFoundError(
        "The LoopLab UI server needs the [ui] extra: pip install 'looplab[ui]' "
        "(fastapi + uvicorn).",
        name=missing,
    )


def _origin_tuple(value: str | None):
    """Canonical (scheme, host, port) for an HTTP Origin/target, or None when malformed."""
    if not value:
        return None
    try:
        p = urlsplit(value)
        if p.scheme not in ("http", "https") or not p.hostname:
            return None
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        return None
    return p.scheme, p.hostname.lower(), port


def _host_name(value: str | None) -> str | None:
    """Canonical hostname from an HTTP Host header/config entry, rejecting ambiguous syntax."""
    if not value or any(c in value for c in ("/", "\\", "@")) or any(c.isspace() for c in value):
        return None
    try:
        parsed = urlsplit("//" + value)
        _ = parsed.port                       # validate a supplied port rather than silently ignoring it
        host = parsed.hostname
    except ValueError:
        return None
    return host.lower().rstrip(".") if host else None


def _warm_route_matching(app: "FastAPI") -> None:
    """Build FastAPI's lazy route-matching tables ONCE, single-threaded, before serving.

    `include_router` does not flatten its routes any more (FastAPI 0.13x): each include leaves an
    `_IncludedRouter` placeholder that materializes its candidate list on the FIRST request that
    walks it, and memoizes it keyed by a routes-version counter. That build is NOT thread-safe —
    it publishes into `self._effective_candidates` incrementally and only sets the version at the
    end, so two requests arriving before the table is warm both see a stale version, both reset the
    list, and one of them matches against a HALF-BUILT candidate set.

    The failure is silent and looks like a client error: a legitimate `PUT /api/settings` whose GET
    sibling had been appended but whose PUT route had not comes back `405 Method Not Allowed`
    (`allow: GET`) — a partial path match with no full match. This server is exactly the shape that
    hits it: the UI opens several requests at once against a freshly started process, and the
    settings PUT test that races two writers reproduced it roughly one run in twenty under load.

    Warming here costs one traversal at construction and removes the window entirely. Written
    defensively against the FastAPI internals it touches: an older or newer version without these
    methods simply has nothing to warm, and a build error is not worth failing startup over —
    the app still works, it just keeps the race.
    """
    def _warm(routes) -> None:
        for route in routes:
            for builder in ("effective_candidates", "effective_low_priority_routes"):
                build = getattr(route, builder, None)
                if callable(build):
                    try:
                        _warm(build())      # nested includes memoize their own tables
                    except Exception:       # noqa: BLE001 — an accelerator, never a startup gate
                        continue

    _warm(app.routes)


def agent_write_refused(method: str, p: str, *, external_launch: bool = False) -> bool:
    """Is this write outside the external agent's scope? The ONE deny list (doc 82 П5), applied to
    the scoped harness token and, on the open UI, to a request that declares itself the agent
    (`X-LoopLab-Client: harness-mcp/...`) — a guard for an honest agent there, not protection:
    any caller can send or omit the header.

    `external_launch`: the open-UI agent may launch its OWN external run (MCP `start_run`) —
    `/api/start` and `/api/start/preflight`; the route then refuses a launch whose effective
    settings are not `external_harness=true` (`serve/routers/control.py`). Genesis stays refused
    (it spends LoopLab's model), and so does a token's launch (doc 82 Р3)."""
    if method not in ("POST", "PUT", "PATCH", "DELETE"):
        return False
    if external_launch and p in ("/api/start", "/api/start/preflight"):
        return False
    return bool(
        p.startswith("/api/settings") or p == "/api/genesis"
        or p == "/api/start" or p.startswith("/api/start/")
        or p.startswith("/api/assistant/")
        # These owner workflows invoke LoopLab's own model. An external
        # agent must author the equivalent domain decisions itself.
        or p in ("/api/research", "/api/llm/health",
                 "/api/cross-run/concept-steward",
                 "/api/cross-run/claim-steward")
        # The concept lens is a paid `derive_lens` call (critic crit_v60 F2). The
        # chat log holds the pending actions the owner's TUI replays with the
        # owner's token (critic crit_v62 F1, driven: a forged row became a fork,
        # a resume and a paid report refresh).
        or re.fullmatch(r"/api/runs/[^/]+/(chat|chat-log|suggest|command"
                        r"|report_refresh|concepts/lens)", p)
        # Destructive recovery and cleanup of the owner's work (crit_v62 F5,
        # driven: `memory-purge` emptied the lesson store of a live run).
        or re.fullmatch(r"/api/runs/[^/]+/(memory-purge|resolve-activity-claims"
                        r"|concepts/lens/abandon|concepts/lens/recovery/abandon"
                        r"|nodes/[^/]+/clear_trace)", p)
        or re.fullmatch(r"/api/scope-report-actions/[^/]+/abandon", p)
        or (p.startswith("/api/scope-report/") and p.endswith("/generate"))
        or re.fullmatch(r"/api/runs/[^/]+/(reset|deletions)", p)
        # The operator's limits on what the agent may amend or add (doc 81): an
        # agent that could write them would set its own ceiling.
        or re.fullmatch(r"/api/runs/[^/]+/harness-policy", p)
        # The owner's prompts, skills and knowledge: every live internal run
        # re-reads them (critic crit_v61 M2, driven: a PUT answered 200).
        or re.fullmatch(r"/api/(prompts|skills|knowledge)/.+", p)
        # Deleting a run, revoking the owner's share link, deleting a project or
        # a super-task (the last three: critic crit_v63, incidental).
        or (method == "DELETE"
            and re.fullmatch(r"/api/(runs/[^/]+|runs/[^/]+/reviews/[^/]+"
                             r"|projects/[^/]+|supertasks/[^/]+)", p)))


def make_app(run_root: str | os.PathLike, *, bind_host: Optional[str] = None) -> "FastAPI":
    """Build the ASGI app. `bind_host` is the address this app is about to be PUBLISHED on.

    It exists for exactly one decision — `owner_token.on_shared_origin`, i.e. whether an unset
    `LOOPLAB_UI_TOKEN` means "unauthenticated" — and it is a keyword with a None default so every
    embedded caller (the suite, an in-process mount) keeps the behaviour it had: no bind, no claim
    about exposure, private. `serve()` below is the one caller that knows the answer and passes it.
    """
    if FastAPI is None:
        raise _ui_extra_error("fastapi")
    from looplab.serve.appstate import AppState
    from looplab.serve.jobs import JobRegistry
    from looplab.serve.lifecycle import ServerLifecycle
    from looplab.serve.router_wiring import mount_routers

    root = Path(run_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    # ONE lifespan owns every startup/shutdown step, in the order they are registered below
    # (review 2026-09-22, SRV1-06). `@app.on_event` is not an alternative to mix in: FastAPI never
    # runs one on an app that was given `lifespan=`, and says nothing about it.
    lifecycle = ServerLifecycle()
    app = FastAPI(title="LoopLab UI", version="0.1.0", lifespan=lifecycle.lifespan)
    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.exceptions import RequestValidationError

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        try:
            return await request_validation_exception_handler(request, exc)
        except (ValueError, RecursionError):
            # The invalid input echoed by FastAPI can itself be unencodable (NaN,
            # lone surrogates, etc.). Keep the field locations and error types.
            errors = []
            for error in exc.errors():
                location = [part.encode("utf-8", "backslashreplace").decode("utf-8")
                            if isinstance(part, str) else part for part in error["loc"]]
                errors.append({"loc": location, "type": error["type"], "msg": "Invalid input"})
            return JSONResponse(status_code=422, content={"detail": errors})

    app.state.lifecycle = lifecycle
    # CORS governs browser response reads, independently of the opt-in mutation Origin guard.
    # Production UI is same-origin; localhost defaults support the Vite dev server.
    # Override with LOOPLAB_UI_CORS (comma-separated) for other cross-origin readers.
    cors = os.environ.get("LOOPLAB_UI_CORS")
    origins = ([o.strip() for o in cors.split(",") if o.strip()] if cors else
               ["http://localhost:5173", "http://127.0.0.1:5173"])
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"],
                       allow_headers=["*"])
    app.add_middleware(_APIRequestBodyLimitMiddleware, max_bytes=_API_REQUEST_BODY_MAX)
    # Added AFTER the body limit, so it wraps it: Starlette applies middleware in reverse order of
    # registration. Nothing about the memo depends on where in the stack it sits — only that it
    # wraps the route handler — but wrapping the body limit means a rejected oversized request never
    # installs one.
    app.add_middleware(_RequestFoldMemoMiddleware)
    # Enforce the same compressed-transfer contract the manifest bundle gate measures while keeping live
    # EventSource and assistant token streams unbuffered across every supported Starlette version.
    app.add_middleware(_SSESafeGZipMiddleware, minimum_size=500, compresslevel=6)
    reviews = ReviewStore(root / ".reviews")
    # Owner auth is entered through the SPA unlock gate and never embedded in public HTML.
    allowed_origins = {v for o in origins if (v := _origin_tuple(o)) is not None}

    # Opt-in Host validation closes DNS rebinding: deriving the target origin from request.base_url alone
    # trusts the attacker-controlled Host header, so Origin=Host=evil.example would look same-origin
    # after evil.example is rebound to 127.0.0.1. Local names are safe defaults; a deliberate remote
    # deployment lists its public hostnames in LOOPLAB_UI_HOSTS (comma-separated, optional ports).
    configured_hosts = {
        host for raw in os.environ.get("LOOPLAB_UI_HOSTS", "").split(",")
        if (host := _host_name(raw.strip())) is not None
    }
    allowed_hosts = {"localhost", "127.0.0.1", "::1"} | configured_hosts
    check_origin = str(os.environ.get("LOOPLAB_UI_CHECK_ORIGIN", "")).strip().lower() in {
        "1", "true", "yes", "on"}

    # A host trusted for the Host header (LOOPLAB_UI_HOSTS) is ALSO trusted as a same-site mutation
    # Origin. Without this, a proxied deployment (e.g. jupyter-server-proxy) that correctly set
    # LOOPLAB_UI_HOSTS still 403s every POST/PUT/DELETE: the UI is same-origin from the BROWSER's view
    # (page + API both under https://<public-host>/…/proxy/<port>/), but behind the proxy the server's
    # request.base_url is the internal http://127.0.0.1:<port>, so target != the browser's Origin and the
    # cross-origin-mutation guard rejected it. Trust ONLY the HTTPS origin on the default port — adding
    # the plaintext http:80 origin would let any co-hosted http content (an http->https redirect vhost, a
    # legacy app, a reflected injection) forge cross-origin mutations, weakening CSRF on the exact surface
    # this guards. A genuinely-http or non-standard-port deployment lists its origin in LOOPLAB_UI_CORS.
    for _h in configured_hosts:
        allowed_origins.add(("https", _h, 443))

    @app.middleware("http")
    async def _reject_untrusted_host(request: "Request", call_next):
        host = _host_name(request.headers.get("host"))
        # Starlette's in-process TestClient uses testserver/testclient; it is not a network-reachable
        # production exception and keeps the HTTP contract tests representative without weakening Host.
        in_process_test = (host == "testserver" and request.client is not None
                           and request.client.host == "testclient")
        if check_origin and host not in allowed_hosts and not in_process_test:
            # THE REFUSAL NAMES ITS REMEDY. `{"detail": "untrusted Host header"}` was the whole
            # answer, and an operator who reaches it behind a reverse proxy — the ONLY way to reach
            # it, since a local browser sends a name already on the list — learns from it neither
            # which host was rejected nor that a variable exists to accept it. That is the same
            # spent-remedy defect `tools/log_tools.py` rule 3 exists for, on the one surface where
            # the reader cannot read the source: it is a JSON body in a browser.
            #
            # The rejected host is echoed back deliberately. It is a value the CLIENT just sent, so
            # returning it discloses nothing it does not already know, and without it the operator
            # cannot tell a proxy hostname from a typo, an IPv6 literal or a stray port.
            #
            # `allowed` is deliberately NOT echoed, and that asymmetry is the whole point: this
            # middleware runs FIRST, before the cross-origin guard and before any owner-token gate,
            # so anything in this body is readable by any peer that can reach the port with a
            # `Host:` header. The rejected host is the caller's own; `allowed_hosts` is the
            # operator's CONFIGURATION — on a real deployment, every internal and public name they
            # listed in LOOPLAB_UI_HOSTS — and one unauthenticated request would enumerate the set.
            # The remedy below already names the variable and the value to put in it, so the list
            # buys the operator nothing it does not already tell them.
            return JSONResponse(
                {"detail": "untrusted Host header",
                 "host": host or "(absent or unparseable)",
                 "remedy": ("This server only trusts local names by default, which is what closes "
                            "DNS rebinding. To serve it behind a reverse proxy, restart with "
                            "LOOPLAB_UI_HOSTS=" + (host or "<your-public-hostname>")
                            + " (comma-separated for several).")},
                status_code=421)
        return await call_next(request)

    @app.middleware("http")
    async def _reject_cross_origin_mutation(request: "Request", call_next):
        """CORS controls whether browser JS may READ a response; it does not stop a simple cross-site
        POST from EXECUTING. When enabled, reject browser-originated mutations server-side. Requests without Origin
        remain valid for CLI/TUI clients, while same-origin SPA calls and configured Vite origins work."""
        route_path = _scope_route_path(request.scope)
        if (check_origin and request.method in ("POST", "PUT", "PATCH", "DELETE")
                and route_path.startswith("/api/")):
            origin = request.headers.get("origin")
            if origin:
                target = _origin_tuple(str(request.base_url))
                supplied = _origin_tuple(origin)
                if supplied is None or (supplied != target and supplied not in allowed_origins):
                    return JSONResponse({"detail": "cross-origin mutation rejected"}, status_code=403)
        elif (request.method in ("POST", "PUT", "PATCH", "DELETE") and route_path.startswith("/api/")
              and request.headers.get("sec-fetch-site", "").lower() not in ("", "same-origin", "none")
              and _origin_tuple(request.headers.get("origin") or "") not in allowed_origins):
            # THE CONFIGURATION-FREE FLOOR UNDER THE OPEN QUICK START. With the opt-in guard off,
            # any page the operator visits could send a no-preflight `text/plain` POST to
            # `/api/start` and launch shell-executing experiments. The BROWSER's own
            # `Sec-Fetch-Site` (unforgeable by page script) names exactly that request and needs no
            # proxied-URL setup: a proxied same-origin SPA reads `same-origin` whatever Host the
            # proxy forwards, CLI/TUI clients send no such header, and the configured cross-origin
            # dev readers (LOOPLAB_UI_CORS) stay allowed. `same-site` is refused too: any other
            # port on this host (another local dev server) is same-site, and was the same attack.
            return JSONResponse({"detail": "cross-origin browser mutation rejected"}, status_code=403)
        return await call_next(request)
    # Owner auth: when a token is resolved, default-deny every owner API request unless it carries
    # a matching X-LoopLab-Token; only the explicit zero-model/status and review-share
    # exceptions above remain open. The token is never embedded in HTML: the owner enters it through
    # the SPA unlock gate and it remains in that tab's sessionStorage. NOTE: a shared origin (notably
    # jupyter-server-proxy paths under one host) is still one browser principal, so this static token is
    # a per-DEPLOYMENT credential rather than user identity or RBAC. See the deployment guide.
    # Quick start is open unless the operator supplies a token or opts into generated-token login.
    # A scoped harness credential can coexist with open UI; presenting it still restricts that request.
    ui_token, ui_token_source = resolve_owner_token(bind_host)
    harness_token = os.environ.get("LOOPLAB_HARNESS_TOKEN", "")
    if harness_token and ui_token and hmac.compare_digest(harness_token, ui_token):
        raise ValueError("LOOPLAB_HARNESS_TOKEN must differ from LOOPLAB_UI_TOKEN")

    def _owner_authenticated(request: "Request") -> bool:
        supplied = request.headers.get("X-LoopLab-Token", "")
        # A presented scoped/invalid credential never silently becomes the open UI owner.
        return (not ui_token and not supplied) or bool(ui_token) and hmac.compare_digest(supplied, ui_token)

    def _harness_authenticated(request: "Request") -> bool:
        supplied = request.headers.get("X-LoopLab-Token", "")
        return bool(harness_token) and hmac.compare_digest(supplied, harness_token)

    _AGENT_RUN_PATH = re.compile(r"/api/runs/([^/]+)(?:/([^/]+))?.*")

    async def _observe_agent_request(method: str, path: str) -> None:
        """Count one SUCCESSFUL harness-credential request to a run as agent activity.

        Any run route counts, read or write (`serve/agent_activity.py`): before this only the two
        progress/checkpoint GETs did, so an agent publishing a report looked silent. The
        generation is the first-event token (`run_commands.py::run_generation`, a one-line read,
        off the event loop); a log with no generation records nothing."""
        from fastapi import HTTPException
        match = _AGENT_RUN_PATH.fullmatch(path)
        if match is None:
            return

        def observe():
            rd = srv.run_dir(match.group(1))
            generation = srv.commands.run_generation(rd)
            if generation:
                srv.agent_activity.observe(rd, generation, read_kind=match.group(2) or "run",
                                           write=method not in ("GET", "HEAD"))
        try:
            await anyio.to_thread.run_sync(observe)
        except (HTTPException, OSError, ValueError):
            # An activity observation must never fail the answered request: an unknown/deleted run
            # (404/410) or an unreadable log simply records nothing.
            pass

    def _review_denial(detail: str, kind: str, status_code: int) -> "JSONResponse":
        """A review denial is capability-specific and must never be reused for another bearer.

        In particular, an early revoked/expired response used to bypass the success-path header
        hardening below.  Browsers could then cache that 410 for the shared `/api/review/state` URL
        and replay it after the owner created a fresh link.  `no-store` is authoritative; `Vary` is
        defense in depth for intermediaries that key their caches before applying that directive.
        """
        return JSONResponse(
            {"detail": detail, "kind": kind}, status_code=status_code,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Vary": REVIEW_HEADER,
            },
        )

    # Minted credentials need the startup instruction even on an explicitly protected local bind.
    if on_shared_origin(bind_host) or ui_token_source in {"minted", "file"}:
        log_owner_token_decision(ui_token, ui_token_source, bind_host)
    if ui_token or harness_token:
        @app.middleware("http")
        async def _require_token(request: "Request", call_next):
            # A non-stripping reverse proxy leaves its mount prefix in scope.path while Starlette
            # routes against root_path-relative URLs. Security policy must use that same identity.
            p = _scope_route_path(request.scope)
            review_token = request.headers.get(REVIEW_HEADER, "")
            if review_token:
                try:
                    # A file read per review-token request (`ReviewStore.resolve`): on a worker, not
                    # the loop every SSE stream shares (review 2026-09-22, on-loop filesystem census).
                    review = await anyio.to_thread.run_sync(reviews.resolve, review_token)
                except ReviewError as exc:
                    code = 410 if exc.kind in {"expired", "revoked", "generation"} else 401
                    return _review_denial(str(exc), exc.kind, code)
                if not review_request_allowed(review, request.method, p):
                    return _review_denial(
                        "read-only review capability does not permit this request",
                        "review_read_only", 403)
                # A review identity is independently scoped even if an owner header is also present:
                # bearer composition must never promote a read-only link into the owner plane.
                _stamp_principal(request, review_principal(review))
                response = await call_next(request)
                response.headers["Cache-Control"] = "no-store"
                response.headers["Referrer-Policy"] = "no-referrer"
                response.headers["Vary"] = REVIEW_HEADER
                return response

            # Default-deny every owner API request except the tiny explicit unauthenticated surface.
            # OPTIONS is a side-effect-free CORS preflight and must reach CORSMiddleware.
            harness_auth = _harness_authenticated(request)
            if (request.method != "OPTIONS" and p.startswith("/api/")
                    and not _unauth_api_ok(p)
                    and not _owner_authenticated(request) and not harness_auth):
                return JSONResponse({"detail": "unauthorized (missing/invalid UI token)"},
                                    status_code=401)
            if harness_auth and agent_write_refused(request.method, p):
                return JSONResponse({"detail": "harness token cannot change operator defaults (settings, prompts, skills, knowledge), launch, reset, purge or delete a run, set a run's harness policy, write a run's chat log, clear or abandon the owner's work (a trace, an activity claim, a lens, a scope action, a share link, a project or super-task), or invoke an internal model workflow; ask the operator"},
                                    status_code=403)
            # Protected mode uses the owner principal; open UI uses the local principal.
            # The scoped harness remains agent-stamped; unauthenticated protected reads are anonymous.
            _stamp_principal(request, (OWNER_PRINCIPAL if ui_token or harness_auth else LOCAL_PRINCIPAL)
                             if (_owner_authenticated(request) or harness_auth)
                             else ANONYMOUS_PRINCIPAL)
            if harness_auth:
                # …and WHICH credential made it the owner: the agent token may not queue an intent
                # LoopLab's own model fulfils on an internal run (doc 70 70.8).
                stamp_agent_token(request)
            response = await call_next(request)
            if harness_auth and response.status_code < 400:
                await _observe_agent_request(request.method, p)
            # Keep authenticated API responses out of shared/browser caches, but do not defeat the
            # immutable cache policy of Vite's content-hashed /assets.  The owner and review HTML
            # shells already carry their own stricter headers in the handlers below.
            if p.startswith("/api/"):
                # Preserve only a successful schema handler's explicit validator policy. A numeric
                # but unknown version (or an exception before the handler) must remain no-store.
                schema_revalidation = (
                    bool(re.fullmatch(r"/api/settings/schema/\d+", p))
                    and response.status_code in {200, 304}
                    and response.headers.get("Cache-Control")
                    == "private, no-cache, max-age=0, must-revalidate"
                    and bool(response.headers.get("ETag"))
                    and bool(response.headers.get("X-LoopLab-Schema-Version"))
                )
                if not schema_revalidation:
                    response.headers["Cache-Control"] = "no-store"
                response.headers["Referrer-Policy"] = "no-referrer"
            return response
    else:
        # Even on the default local/open control plane, a request that presents a review identity is
        # capability-scoped and read-only.  This protects the actual review UI from accidental writes;
        # deployment auth is still required if unrelated anonymous callers can reach the owner API.
        @app.middleware("http")
        async def _scope_review_capability(request: "Request", call_next):
            review_token = request.headers.get(REVIEW_HEADER, "")
            if not review_token:
                # No token resolved: the historical single-user plane, named `local` so the
                # portfolio decision (`serve/principal.py`) can tell it from a review link.
                _stamp_principal(request, LOCAL_PRINCIPAL)
                p = _scope_route_path(request.scope)
                if not declared_agent_client(request):
                    return await call_next(request)
                # THE OPEN-UI AGENT (doc 82 П5, Р5): `harness-mcp` names itself. Its requests are
                # attributed to the agent (commands, checkpoint answers, uploads, activity) and
                # held to the scoped token's deny list, except its own external launch.
                if agent_write_refused(request.method, p, external_launch=True):
                    return JSONResponse({"detail": "the external agent cannot change operator defaults (settings, prompts, skills, knowledge), reset, purge or delete a run, set a run's harness policy, write a run's chat log, clear or abandon the owner's work, or invoke an internal model workflow; ask the operator",
                                         "code": "agent_scope_refused"}, status_code=403)
                stamp_agent_client(request)
                response = await call_next(request)
                if response.status_code < 400 and p.startswith("/api/"):
                    await _observe_agent_request(request.method, p)
                return response
            try:
                review = await anyio.to_thread.run_sync(reviews.resolve, review_token)
            except ReviewError as exc:
                code = 410 if exc.kind in {"expired", "revoked", "generation"} else 401
                return _review_denial(str(exc), exc.kind, code)
            if not review_request_allowed(
                    review, request.method, _scope_route_path(request.scope)):
                return _review_denial(
                    "read-only review capability does not permit this request",
                    "review_read_only", 403)
            _stamp_principal(request, review_principal(review))
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Vary"] = REVIEW_HEADER
            return response

    @app.middleware("http")
    async def _volatile_api_no_store(request: "Request", call_next):
        """Never cache lifecycle observations, paid probes or generation-bound pages, including errors.

        Route-injected headers only cover successful handler returns: FastAPI replaces that Response
        for HTTPException, and the owner-auth middleware can return before routing.  Keeping this
        middleware outermost makes accepted/executing, 4xx, and early 401 responses share one cache
        contract, so polling cannot be frozen by a browser or intermediary.
        """
        response = await call_next(request)
        route_path = _scope_route_path(request.scope)
        parts = route_path.split("/")
        is_command = (len(parts) >= 5 and parts[1] == "api" and parts[2] == "runs"
                      and parts[4] == "commands")
        is_start_status = (len(parts) == 5 and parts[1] == "api" and parts[2] == "start"
                           and parts[4] == "status")
        is_log_page = (len(parts) == 5 and parts[1] == "api" and parts[2] == "runs"
                       and parts[4] == "log-page")
        # File inventory/content are live generation/attempt-bound workspace observations.  The
        # query fence prevents cross-generation reuse, while no-store also prevents a same-generation
        # node reset or host-workspace edit from being hidden behind an intermediary cache.
        is_artifact = (len(parts) == 5 and parts[1] == "api" and parts[2] == "runs"
                       and parts[4] in {"artifact", "artifacts"})
        is_report_refresh = (len(parts) == 5 and parts[1] == "api" and parts[2] == "runs"
                             and parts[4] == "report_refresh")
        # scope reports are live, membership-bound observations. A cached GET or paid
        # generation result can claim authority for a scope snapshot that no longer exists.
        is_scope_report = (route_path == "/api/scope-report"
                           or route_path.startswith("/api/scope-report/"))
        is_scope_report_action = (
            route_path == "/api/scope-report-actions"
            or route_path.startswith("/api/scope-report-actions/")
        )
        is_job = len(parts) == 4 and parts[1] == "api" and parts[2] == "jobs"
        is_comments = (route_path == "/api/review/comments"
                       or (len(parts) >= 5 and parts[1] == "api" and parts[2] == "runs"
                           and parts[4] == "comments"))
        # ConceptFrames are generation/sequence-bound live projections. Apply this in
        # middleware, not only in the handler, so unknown lenses/runs, auth denials and validation errors
        # cannot be cached as if they described a later generation.
        is_concepts = (len(parts) >= 5 and parts[1] == "api" and parts[2] == "runs"
                       and parts[4] == "concepts")
        is_attention = route_path in {"/api/attention", "/api/assistant/permissions"}
        is_llm_health = route_path == "/api/llm/health"
        is_assistant_share = (
            route_path == "/api/assistant/shared"
            or route_path.startswith("/api/assistant/shared/")
        )
        if (is_command or is_start_status or is_log_page or is_artifact or is_report_refresh or is_scope_report
                or is_scope_report_action or is_job or is_comments or is_concepts or is_attention
                or is_llm_health or is_assistant_share):
            response.headers["Cache-Control"] = "no-store"
            if is_assistant_share:
                response.headers["Referrer-Policy"] = "no-referrer"
            vary = {item.strip() for item in response.headers.get("Vary", "").split(",") if item.strip()}
            vary.update({"X-LoopLab-Token", "Authorization"})
            if is_assistant_share:
                vary.add("X-LoopLab-Share")
            elif is_log_page or is_comments:
                vary.add(REVIEW_HEADER)
            elif is_attention:
                vary.update({"X-LoopLab-Token", REVIEW_HEADER})
            elif not is_job:
                vary.add("Idempotency-Key")
            response.headers["Vary"] = ", ".join(sorted(vary, key=str.lower))
        return response
    projects = ProjectStore(root / "projects.json")   # ClearML-style run organization (UI-only)
    settings_store = SettingsStore(root)
    settings_store.prime_env()   # compatibility hook; stored credential pairs stay process-local
    # JupyterHub reaper hooks (ASGI shutdown + atexit backstop).
    sweep_stale_lifecycle_locks(root)   # F22: GC orphaned per-run lifecycle lock files at startup
    resume_cancel = install_resume_reconcile_hooks(
        lifecycle, root, launch_env=settings_store.launch_env_for_run,
        # The lease half of the launch-in-flight handshake (SRV1-09), read through `srv` at CALL
        # time: these hooks run at startup, after `srv` below exists, and `srv.commands` is a
        # replaceable dependency, so a bound method captured here would read a stale service.
        spawn_inflight=lambda rd: srv.commands.spawn_inflight(rd))
    # Shutdown steps run in registration order. Cancel/join resume timers + tail waiters first,
    # then reap every child that was registered before cancellation won the spawn gate.
    install_reap_hooks(lifecycle)

    srv = AppState(root=root, projects=projects, settings=settings_store, jobs=JobRegistry(),
                   reviews=reviews, resume_cancel=resume_cancel)
    srv.owner_auth_enabled = bool(ui_token)
    srv.harness_auth_configured = bool(harness_token)
    # Explicit app-state handle for lifecycle integrations/tests; routers still close over the same
    # AppState instance, so replacing a dependency such as srv.commands is immediately observed.
    app.state.looplab = srv

    def _recover_restart_command_workers():
        # A process can die after publishing an accepted restart record but before its worker appends
        # the folded restart intent. Once appended, install_resume_reconcile_hooks is independently
        # sufficient; this hook closes the earlier reserve->append window without any browser poll.
        srv.commands.recover_pending_restarts()

    # After the resume scan (registered above), exactly where the `on_event` hook it replaces ran.
    lifecycle.on_startup("recover_restart_command_workers", _recover_restart_command_workers)

    from looplab.serve.result_commentary import ResultCommentaryService
    srv.result_commentary = ResultCommentaryService(srv)
    lifecycle.on_startup("result_commentary", srv.result_commentary.start)
    lifecycle.on_shutdown("result_commentary", srv.result_commentary.stop)

    # The external agent's wake-up source (doc 78): derives actionable events from every external
    # run's own record into the run root's outbox and delivers the operator's notification hook.
    from looplab.serve.agent_events import AgentEventPump
    srv.agent_events = AgentEventPump(srv)
    lifecycle.on_startup("agent_events", srv.agent_events.start)
    lifecycle.on_shutdown("agent_events", srv.agent_events.stop)

    # The run mirror (doc 82 П6): only with a destination the operator chose (Р7: no default), as
    # a supervised child process — a hung FUSE call can then hold up the mirror alone.
    from looplab.serve.mirror_supervisor import MIRROR_DST_ENV, MirrorSupervisor
    srv.run_mirror = None
    if os.environ.get(MIRROR_DST_ENV):
        srv.run_mirror = MirrorSupervisor(root, os.environ[MIRROR_DST_ENV])
        lifecycle.on_startup("run_mirror", srv.run_mirror.start)
        lifecycle.on_shutdown("run_mirror", srv.run_mirror.stop)

    @app.get("/api/auth/status")
    def auth_status(request: Request):
        return {"required": bool(ui_token),
                "authenticated": _owner_authenticated(request)}

    @app.post("/api/auth/verify")
    def auth_verify(request: Request):
        # When auth is enabled the middleware has already validated the owner header.
        if not _owner_authenticated(request):
            return JSONResponse({"detail": "owner access required"}, status_code=403)
        return {"ok": True, "required": bool(ui_token)}

    # The mount ORDER (load-bearing for the overlapping patterns) and the registry of late-bound
    # router-produced callables both live in `serve/router_wiring.py` (doc 25 XP-05), which mounts
    # and then REFUSES an app that does not satisfy it. A producing router dropped from the list
    # used to surface at REQUEST time — a 500 on one endpoint naming the consumer rather than the
    # missing router, or, for the three consumers that probe `getattr`, no signal at all.
    mount_routers(app, srv)
    _warm_route_matching(app)

    # ------------------------------------------------------------------ static React app
    dist = _ui_dist()

    def _index_response(request: "Optional[Request]" = None):
        # Never inject the owner secret into HTML.  The SPA asks the operator to unlock the owner
        # control plane and keeps the token only for this browser tab (sessionStorage).
        html_path = dist / "index.html"
        if not ui_token:
            # `no-cache` = the browser MUST revalidate index.html every load (it's tiny). Without it a
            # shared cache / the jupyter-server-proxy can pin a stale index that references an OLD hashed
            # bundle, so rebuilt UI never loads. The hashed /assets are immutable and stay cacheable.
            return FileResponse(str(html_path), headers={"Cache-Control": "no-cache"})
        html = html_path.read_text(encoding="utf-8")
        headers = {
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "frame-ancestors 'none'",
            "Cache-Control": "no-store",
            "Referrer-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
        }
        return HTMLResponse(html, headers=headers)

    def _review_index_response(*, trailing_slash: bool = False):
        """Serve a review SPA without ever embedding the owner UI token.

        Canonical ``<mount>/review`` already resolves Vite's ``./assets`` and the root icon sprite
        against ``<mount>/``. Inserting ``../`` there would escape one level of a Jupyter/reverse-
        proxy mount. Only the explicit trailing-slash form is directory-like and needs ``../``.
        Referrers are disabled because the bearer lives in the fragment.
        """
        html = (dist / "index.html").read_text(encoding="utf-8")
        if trailing_slash:
            # Use a file-like review base. Assets still resolve from the mount root, while a
            # fragment-only application link remains under /review instead of escaping to owner UI.
            html = html.replace("<head>", '<head><base href="../review">', 1)
        return HTMLResponse(html, headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff",
        })

    # THE UI DELIVERY ROUTES ARE NOT API, and they are out of the schema for that reason AND because
    # they exist only when the React bundle is built: in the schema they made the generated
    # `docs/guide/api-reference.md` a function of the box (137 routes without `ui/dist`, 140 with),
    # so `tests/test_api_reference.py` was red on every developer machine where `looplab ui` had
    # auto-built the dist and green in CI, which never builds it (review 2026-09-22). The API is
    # `/api/*`; these serve a page.
    if dist.exists():
        app.mount("/assets", _immutable_static_files(dist / "assets"), name="assets")

        @app.get("/", include_in_schema=False)
        def index(request: Request):
            return _index_response(request)

        @app.get("/review", include_in_schema=False)
        def review_spa():
            # Credential validity is rendered by GET /api/review so expired/revoked links get the
            # product's accessible error state rather than a bare server error page.
            return _review_index_response()

        @app.get("/review/", include_in_schema=False)
        def review_spa_trailing_slash():
            # Keep an explicitly shared trailing-slash URL functional without relying on a redirect
            # to preserve its fragment bearer.
            return _review_index_response(trailing_slash=True)

        # (The glyph sprite is no longer served as an external asset: WebKit/Safari refuses to resolve an
        # external-document `<use href="sprite.svg#id">`, so the UI now bundles the sprite and injects it
        # into the document, referencing same-document `#id` fragments. There is nothing left to serve.)

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str, request: Request):
            # SPA fallback for client-side routes; never shadow /api. Resolve-guard the path so a
            # traversal (`/..%2f..%2fwin.ini`) can't read a file outside the built assets dir — the
            # other file routes guard, this one used to serve any readable file (review C3).
            if path in ("", "index.html"):
                # Keep /index.html and the bare root on the same tokenless owner shell.
                return _index_response(request)
            if path == "api" or path.startswith("api/"):
                # Unknown API paths are protocol errors, never client-side routes. In particular an
                # allowed review bearer must not turn `/api/review/typo` into a misleading 200 SPA.
                return JSONResponse({"detail": "no such API route"}, status_code=404)
            base = dist.resolve()
            target = (dist / path).resolve()
            if (target == base or base in target.parents) and target.is_file():
                return FileResponse(str(target))
            return _index_response(request)
    else:
        @app.get("/", include_in_schema=False)
        def index_placeholder():
            return JSONResponse({
                "looplab_ui": "backend up; the React app is not built yet",
                "build": "looplab build-ui   (or: cd ui && npm ci && npm run build)",
                "note": "`looplab ui` auto-builds the bundle when Node/npm are on PATH.",
                "api": ["/api/runs", "/api/runs/{id}/state", "/api/runs/{id}/events (SSE)"],
            })

    return app


def serve(run_root: str | os.PathLike, host: str = "127.0.0.1", port: int = 8765,
          root_path: str = "") -> None:
    if FastAPI is None:
        raise _ui_extra_error("fastapi")
    try:
        import uvicorn
    except ModuleNotFoundError as e:
        if e.name != "uvicorn":
            raise
        raise _ui_extra_error("uvicorn") from e
    # root_path: ASGI mount prefix for a NON-stripping proxy (JupyterHub non-strip / reverse-proxy
    # subpath). Empty for local + the common prefix-stripping jupyter-server-proxy (the SPA derives
    # its own prefix from the page path), so this is a no-op there.
    # `host` travels INTO the app, not only into uvicorn: it is the fact that decides whether an
    # unset owner token may mean "unauthenticated" (`serve/owner_token.py::on_shared_origin`).
    # Long-lived SSE and agent long polls otherwise keep Uvicorn in its connection drain
    # indefinitely (its default graceful timeout is None). Give in-flight requests time
    # to finish, then let Uvicorn cancel outstanding ASGI tasks and run lifespan shutdown.
    # This is not a hard process deadline for a blocked filesystem call or shutdown hook.
    uvicorn.run(make_app(run_root, bind_host=host), host=host, port=port, root_path=root_path,
                log_level="info", timeout_graceful_shutdown=10)
