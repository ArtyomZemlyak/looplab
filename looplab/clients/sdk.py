"""Python client for the canonical commands, using an in-process or HTTP endpoint."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from http import client as http_client
import json
import socket
from threading import RLock
from time import sleep
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4

from looplab.protocol import commands as cmd
from looplab.protocol.dto import AccessContext, CommandReceipt, FrozenDTO, canonical_json, to_wire
from looplab.protocol.errors import ErrorCode, ProtocolError

if TYPE_CHECKING:
    from looplab.core.service import KernelService

OWNER_HEADER = "X-LoopLab-Owner"
WORKER_HEADER = "X-LoopLab-Worker"
MAX_COMMAND_BYTES = 2 * 1024 * 1024


def wire_verb(verb: str) -> str:
    cmd.verb_spec(verb)
    return "next" if verb == "wait" else verb


def json_object(raw: bytes | str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            canonical_json(value)
            return value
    except (ValueError, TypeError, RecursionError):
        # The decoder may include submitted data in its error text.
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Expected a JSON object") from None
    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Expected a JSON object")


@dataclass(frozen=True, slots=True)
class Reply:
    status: int
    body: dict[str, Any]

    @classmethod
    def refusal(cls, error: ProtocolError) -> Reply:
        return cls(error.http_status, to_wire(error.detail))

    def error(self) -> ProtocolError | None:
        if self.status < 400:
            return None
        detail = self.body.get("error", self.body)
        try:
            message, retryable = detail["message"], detail["retryable"]
            if not isinstance(message, str) or type(retryable) is not bool:
                raise ValueError("Invalid refusal fields")
            fields = {name: detail.get(name) for name in ("guard_id", "evidence_ref", "owner_override")}
            if any(value is not None and not isinstance(value, str) for value in fields.values()):
                raise ValueError("Invalid refusal references")
            return ProtocolError(
                ErrorCode(detail["code"]), message, retryable=retryable, **fields,
            )
        except (KeyError, ValueError, TypeError, AttributeError):
            return ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The control plane returned an invalid refusal",
                                 retryable=self.status in {502, 503, 504})



def _validate_reply(verb: str, arguments: Mapping, reply: Reply) -> Reply:
    body = reply.body
    problem = ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The command reply is incomplete or inconsistent",
                            retryable=True)
    if "key" in body:
        key = body["key"]
        digest = body.get("request_digest")
        seq = body.get("committed_seq")
        if (not isinstance(key, Mapping) or not all(isinstance(key.get(name), str) and key[name]
                for name in ("principal_id", "scope_id", "command_id"))
                or arguments.get("idempotency_key") not in (None, key["command_id"])
                or not isinstance(digest, str) or len(digest) != 64
                or type(seq) is not int or seq < 0 or body.get("http_status") != reply.status
                or not isinstance(body.get("response"), dict) or (body.get("error") is None) != (reply.status < 400)):
            return Reply.refusal(problem)
    elif 200 <= reply.status < 300:
        if verb == "status":
            valid = ("cursor" in body and isinstance(body.get("studies"), list)
                     if arguments.get("detail") == "full" else
                     "study" in body and ("state" in body or body["study"] is None))
        elif verb == "next" and any(key in arguments for key in ("targets", "mode", "on_stage", "after_cursor")):
            valid = type(body.get("timed_out")) is bool and isinstance(body.get("pending"), list) and "cursor" in body
        elif verb == "next":
            valid = "obligation" in body and "cursor" in body
        else:
            valid = False
        if not valid:
            return Reply.refusal(problem)
    return reply

def dispatch(service: KernelService, access: AccessContext, verb: str, arguments: Mapping) -> Reply:
    """Preserve both committed refusal receipts and pre-dispatch protocol errors."""
    try:
        # Validate the alias before it is folded into the wire verb.
        wire_args = arguments
        if verb == "wait":
            parsed = cmd.parse_command(verb, arguments)
            if isinstance(parsed, cmd.WaitCommand) and not any(
                key in arguments for key in ("targets", "mode", "on_stage", "after_cursor")
            ):
                wire_args = {**arguments, "mode": parsed.mode}
        result = service.dispatch(wire_verb(verb), wire_args, access)
    except ProtocolError as error:
        return Reply.refusal(error)
    return Reply(result.http_status if isinstance(result, CommandReceipt) else 200, to_wire(result))


class _UnixConnection(http_client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self) -> None:
        with ExitStack() as cleanup:
            sock = socket.socket(socket.AF_UNIX)
            cleanup.callback(sock.close)
            sock.settimeout(self.timeout)
            sock.connect(self.path)
            self.sock = sock
            cleanup.pop_all()


class HTTPTransport:
    def __init__(
        self, url: str = "http://127.0.0.1:8765", *, unix_socket: str | None = None,
        owner_token: str | None = None, worker_token: str | None = None, timeout: float = 10,
    ) -> None:
        endpoint = urlsplit(url)
        if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username
            or endpoint.password or endpoint.query or endpoint.fragment):
            raise ValueError("Use an HTTP(S) endpoint without embedded credentials")
        if owner_token is not None and worker_token is not None:
            raise ValueError("Provide one control-plane credential")
        self.endpoint = endpoint
        self.unix_socket = unix_socket
        self.timeout = timeout
        self.headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if owner_token is not None:
            self.headers[OWNER_HEADER] = owner_token
        if worker_token is not None:
            self.headers[WORKER_HEADER] = worker_token

    def request(
        self, method: str, path: str, arguments: Mapping | None = None, *, allow_empty: bool = False,
        data: bytes | None = None,
    ) -> Reply:
        if arguments is not None and data is not None:
            raise ValueError("Provide either JSON arguments or a raw body")
        requested = arguments.get("timeout_s", 0) if arguments else 0
        timeout = self.timeout + (max(0, min(requested, 3600)) if type(requested) in {int, float} else 0)
        if self.unix_socket:
            conn = _UnixConnection(self.unix_socket, timeout)
        else:
            connection = http_client.HTTPSConnection if self.endpoint.scheme == "https" else http_client.HTTPConnection
            conn = connection(self.endpoint.hostname, self.endpoint.port, timeout=timeout)
        try:
            body = canonical_json(arguments) if arguments is not None else data
            headers = self.headers if data is None else {**self.headers, "Content-Type": "application/octet-stream"}
            conn.request(method, self.endpoint.path.rstrip("/") + path, body=body, headers=headers)
            with conn.getresponse() as response:
                status, raw = response.status, response.read()
            if allow_empty and 200 <= status < 300 and not raw:
                return Reply(status, {})
            if status >= 500 and not raw:
                raise OSError("Control plane unavailable")
            try:
                value = json_object(raw)
            except ProtocolError:
                if status in {502, 503, 504}:
                    raise OSError("Control plane unavailable") from None
                raise ProtocolError(
                    ErrorCode.EXECUTION_UNKNOWN, "The control plane returned an invalid response",
                ) from None
            if status < 200 or 300 <= status < 400:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The control plane returned an unexpected status")
            return Reply(status, value)
        finally:
            conn.close()

    def __call__(self, verb: str, arguments: Mapping) -> Reply:
        return self.request("POST", f"/v1/{wire_verb(verb)}", arguments)


class LoopLabClient:
    """Reuse a client for a driver session. Explicit fences always take precedence."""

    def __init__(
        self, service: KernelService | None = None, access: AccessContext | None = None, *,
        url: str = "http://127.0.0.1:8765", unix_socket: str | None = None,
        owner_token: str | None = None, worker_token: str | None = None,
        transport: Callable[[str, Mapping], Reply] | None = None, retries: int = 2,
        backoff_s: float = 0.05, key_factory: Callable[[], str] | None = None,
    ) -> None:
        if retries < 0 or backoff_s < 0:
            raise ValueError("Retry count and delay must be nonnegative")
        if (service is not None) != (access is not None) or service is not None and transport is not None:
            raise ValueError("Provide a kernel and access together, or a transport")
        self.http: HTTPTransport | None = None
        self._service = service
        self._access = access
        if service is not None and access is not None:
            self._transport = lambda verb, args: dispatch(service, access, verb, args)
        elif transport is not None:
            self._transport = transport
        else:
            self.http = HTTPTransport(url, unix_socket=unix_socket, owner_token=owner_token, worker_token=worker_token)
            self._transport = self.http
        self._retries = retries
        self._backoff = backoff_s
        self._new_key = key_factory or (lambda: uuid4().hex)
        self._fences: dict[str, tuple[int, int]] = {}
        self._prepared: OrderedDict[tuple, dict] = OrderedDict()
        self._lock = RLock()

    def _send(self, verb: str, arguments: Mapping, *, safe_to_retry: bool) -> Reply:
        retries = self._retries if safe_to_retry else 0
        for index in range(retries + 1):
            try:
                reply = self._transport(verb, arguments)
            except (OSError, http_client.HTTPException):
                reply = Reply.refusal(ProtocolError(
                    ErrorCode.EXECUTION_UNKNOWN, "No reply arrived from the control plane", retryable=True,
                ))
            reply = _validate_reply(verb, arguments, reply)
            error = reply.error()
            # A committed refusal is a final verdict for its key.
            if index == retries or error is None or not error.detail.retryable or "key" in reply.body:
                return reply
            sleep(self._backoff * 2**index)
        raise AssertionError("Retry loop did not run")

    def _study_fence(self, study_id: str) -> tuple[int, int]:
        with self._lock:
            cached = self._fences.get(study_id)
        if cached is not None:
            return cached
        result = self._send("status", {"study_id": study_id, "detail": "full"}, safe_to_retry=True)
        if error := result.error():
            raise error
        for study in result.body.get("studies", []):
            if study["study_id"] == study_id:
                with self._lock:
                    return self._fences.setdefault(study_id, (study["protocol_rev"], study["driver_term"]))
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The study fence is unavailable")

    def _prepare(self, verb: str, arguments: dict, write: bool) -> dict:
        if not write:
            return arguments
        key = arguments.get("idempotency_key")
        if key is None:
            arguments["idempotency_key"] = self._new_key()
        # Retain exactly the fences used by an explicitly retried call in this session.
        identity = (verb, canonical_json(arguments)) if key is not None else None
        if identity:
            with self._lock:
                if saved := self._prepared.get(identity):
                    self._prepared.move_to_end(identity)
                    return saved.copy()
        needs_fence = verb in {"submit", "finish"} and (
            arguments.get("protocol_rev") is None or arguments.get("driver_term") is None
        )
        if needs_fence:
            revision, term = self._study_fence(arguments["study_id"])
            if arguments.get("protocol_rev") is None:
                arguments["protocol_rev"] = revision
            if arguments.get("driver_term") is None:
                arguments["driver_term"] = term
        if identity:
            with self._lock:
                arguments = self._prepared.setdefault(identity, arguments.copy()).copy()
                if len(self._prepared) > 1024:
                    self._prepared.popitem(last=False)
        return arguments

    def _remember_fence(self, verb: str, arguments: Mapping, reply: Reply) -> None:
        if reply.status >= 400 or verb not in {"start", "submit"}:
            return
        response = reply.body.get("response", {})
        with self._lock:
            if verb == "start" and (study := response.get("study")):
                new = (study["protocol_rev"], study["driver_term"])
                current = self._fences.get(study["study_id"], new)
                # Replayed receipts can arrive out of order.
                self._fences[study["study_id"]] = (max(current[0], new[0]), max(current[1], new[1]))
            elif verb == "submit" and arguments.get("kind") == "amend" and (protocol := response.get("protocol")):
                study_id = protocol["study_id"]
                if study_id in self._fences:
                    revision, term = self._fences[study_id]
                    self._fences[study_id] = (max(revision, protocol["protocol_rev"]), term)

    def invoke(self, verb: str, arguments: Mapping | FrozenDTO, *, prepare: bool = True) -> Reply:
        """Return the raw protocol reply, including a durable refusal if one exists."""
        try:
            arguments = to_wire(arguments)
            request = cmd.parse_command(verb, arguments)
            wire = wire_verb(verb)
            write = cmd.COMMANDS[wire].writes or isinstance(request, cmd.NextCommand) and request.claim
            outgoing = self._prepare(wire, arguments, write) if prepare else arguments
            if isinstance(request, cmd.WaitCommand):
                # Ensure wire 'next' dispatches to WaitCommand and carries explicit wait timeout.
                extra: dict[str, Any] = {}
                if "timeout_s" not in outgoing:
                    extra["timeout_s"] = request.timeout_s
                if not any(key in outgoing for key in ("targets", "mode", "on_stage", "after_cursor")):
                    extra["mode"] = request.mode
                if extra:
                    outgoing = {**outgoing, **extra}
            reply = self._send(wire, outgoing, safe_to_retry=not write or bool(outgoing.get("idempotency_key")))
            if prepare:
                self._remember_fence(wire, outgoing, reply)
        except ProtocolError as error:
            return Reply.refusal(error)
        return reply

    def renew_driver(self, study_id: str) -> dict[str, Any]:
        return self.call("start", study_id=study_id, takeover=False)

    def cancel(
        self,
        study_id: str,
        target_id: str,
        *,
        kind: str = "attempt",
        reason: str = "Operator requested cancellation",
        protocol_rev: int | None = None,
        driver_term: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel a queued, parked, or live attempt or stage via a revision-fenced plan amendment."""
        if kind not in {"attempt", "stage"} or not target_id.strip() or not reason.strip():
            raise ValueError("cancel requires study_id, target_id, kind in {'attempt','stage'}, and reason")
        bucket = "stages" if kind == "stage" else "attempts"
        plan = {bucket: {target_id: {"action": "cancel"}}}
        arguments: dict[str, Any] = {
            "study_id": study_id,
            "kind": "amend",
            "payload": {"reason": reason, "plan": plan},
        }
        if protocol_rev is not None:
            arguments["protocol_rev"] = protocol_rev
        if driver_term is not None:
            arguments["driver_term"] = driver_term
        if idempotency_key is not None:
            arguments["idempotency_key"] = idempotency_key
        return self.call("submit", **arguments)

    def call(self, verb: str, **arguments: Any) -> dict[str, Any]:
        reply = self.invoke(verb, arguments)
        if error := reply.error():
            raise error
        return reply.body


def _command_method(verb: str) -> Callable[..., dict[str, Any]]:
    def command(
        self: LoopLabClient, request: Mapping | FrozenDTO | None = None, /, **arguments: Any,
    ) -> dict[str, Any]:
        if request is not None:
            if arguments:
                raise TypeError("Pass a request object or keyword arguments")
            reply = self.invoke(verb, request)
            if error := reply.error():
                raise error
            return reply.body
        return self.call(verb, **arguments)

    command.__name__ = verb
    command.__doc__ = cmd.verb_spec(verb).description
    return command


for _verb in (*cmd.COMMANDS, "wait"):
    setattr(LoopLabClient, _verb, _command_method(_verb))
