"""Local FastAPI control plane. Command routes and OpenAPI come from the protocol."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from hmac import compare_digest
from ipaddress import ip_address
import errno
import fcntl
import os
import stat
from pathlib import Path
import signal
import socket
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


class HeaderAuth:
    """Resolve server-configured credentials to immutable, scoped principals."""

    def __init__(
        self, *, owners: Mapping[str, AccessContext] | None = None, workers: Mapping[str, AccessContext] | None = None,
        unix_owners: Mapping[int, AccessContext] | None = None,
    ) -> None:
        self.owners = tuple((token.encode(), access) for token, access in (owners or {}).items())
        self.workers = tuple((token.encode(), access) for token, access in (workers or {}).items())
        self.unix_owners = dict(unix_owners or {})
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
        if not owner and not worker:
            peer_uid = request.scope.get("looplab.peer_uid")
            if type(peer_uid) is int and peer_uid in self.unix_owners:
                return self.unix_owners[peer_uid]
        if len(owner) + len(worker) == 1:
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

    def bind(verb: str) -> Callable[[Request], Awaitable[Response]]:
        async def route(request: Request) -> Response:
            access = app.state.auth(request)
            arguments = await read_arguments(request)
            reply = await run_in_threadpool(dispatch, service, access, verb, arguments)
            return json_response(reply.body, reply.status)

        return route

    for verb in COMMANDS:
        app.add_api_route(f"/v1/{verb}", bind(verb), methods=["POST"], name=verb)

    @app.get("/api/events", include_in_schema=False)
    def events(request: Request, after: int = 0, limit: int = 100) -> Response:
        access = app.state.auth(request)
        if access.role != "owner" and "read_events" not in access.capabilities:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "This principal cannot read the event feed")
        if after < 0 or not 1 <= limit <= 500:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Use a nonnegative cursor and a page size between 1 and 500")
        return json_response(service.authority.events(Cursor(after), limit, access))

    return app


def serve(
    app: FastAPI, *, host: str = "127.0.0.1", port: int = 8765, unix_socket: str | None = None,
    certificate: str | None = None, private_key: str | None = None,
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

    if bool(certificate) != bool(private_key):
        raise ValueError("TLS requires both a certificate and a private key")
    if not unix_socket:
        if not ip_address(host).is_loopback:
            raise ValueError("The control plane only binds to loopback or a Unix socket")
        if certificate is None:
            raise ValueError("A TCP listener requires TLS. Use a Unix socket for local connections.")
        config = uvicorn.Config(app, host=host, port=port, ssl_certfile=certificate, ssl_keyfile=private_key)
        ControlPlaneServer(config).run()
        return
    if certificate:
        raise ValueError("Use TLS with the loopback listener")
    from uvicorn.protocols.http.h11_impl import H11Protocol

    if not hasattr(socket, "SO_PEERCRED"):
        raise ValueError("This host does not support Unix peer credentials")

    server_uid = os.getuid()

    class OwnerPeerProtocol(H11Protocol):
        _peer_authorized = False

        def connection_made(self, transport) -> None:
            peer = transport.get_extra_info("socket")
            try:
                uid = _peer_uid(peer) if peer is not None else -1
            except OSError:
                transport.close()
                return
            if uid != server_uid:
                transport.close()
                return
            self._peer_authorized = True
            super().connection_made(transport)

        def data_received(self, data: bytes) -> None:
            if not self._peer_authorized:
                return
            super().data_received(data)

    async def peer_authenticated_app(scope, receive, send) -> None:
        if scope.get("type") in {"http", "websocket"}:
            scope = {**scope, "looplab.peer_uid": server_uid}
        await app(scope, receive, send)

    path = Path(unix_socket)
    with _socket_lock(path), socket.socket(socket.AF_UNIX) as listener:
        # Bind with restrictive permissions from the first moment the path is visible.
        previous = os.umask(0o177)
        try:
            listener.bind(str(path))
        finally:
            os.umask(previous)
        identity = path.lstat()
        try:
            listener.listen(128)
            config = uvicorn.Config(
                peer_authenticated_app, host=host, port=port, loop="asyncio", http=OwnerPeerProtocol,
            )
            ControlPlaneServer(config).run(sockets=[listener])
        finally:
            _unlink_socket(path, identity)


@contextmanager
def _socket_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
