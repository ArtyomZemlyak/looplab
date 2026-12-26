"""Local FastAPI control plane. Command routes and OpenAPI come from the protocol."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from hmac import compare_digest
from ipaddress import ip_address
import errno
import fcntl
import os
import stat
from pathlib import Path
import signal
import socket
import sys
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
from looplab.protocol.commands import COMMANDS
from looplab.protocol.dto import AccessContext, Cursor, canonical_json
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.protocol.schema_gen import openapi_schema

if TYPE_CHECKING:
    from looplab.core.service import KernelService


_READONLY_EXACT_PATHS = frozenset({
    "/api/overview", "/api/pipeline", "/api/health", "/api/approvals", "/api/knowledge",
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
        try:
            from importlib.metadata import version as pkg_version
            ll_version = pkg_version("looplab")
        except Exception:  # noqa: BLE001
            ll_version = "2.4.0"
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
        return json_response(body)

    @app.get("/api/events", include_in_schema=False)
    def events(request: Request, after: int = 0, limit: int = 100) -> Response:
        access = app.state.auth(request)
        if access.role != "owner" and "read_events" not in access.capabilities:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "This principal cannot read the event feed")
        if after < 0 or not 1 <= limit <= 500:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Use a nonnegative cursor and a page size between 1 and 500")
        return json_response(service.authority.events(Cursor(after), limit, access))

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
