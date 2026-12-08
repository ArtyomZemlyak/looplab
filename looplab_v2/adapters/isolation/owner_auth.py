"""Convert verified transport credentials into the kernel's trusted access context."""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterable, Mapping
import ctypes
from dataclasses import dataclass
from enum import StrEnum
import hmac
import json
import re
import secrets
import socket
import struct
import time

from looplab_v2.protocol.dto import AccessContext, JSONMap, canonical_json
from looplab_v2.protocol.errors import ErrorCode, ProtocolError


class PrincipalKind(StrEnum):
    OWNER = "owner"
    WORKER = "worker"


WORKER_CAPABILITIES = frozenset({
    "read", "read_events", "drive", "claim", "ack", "ack:publish", "claim:compute", "claim:wave",
    "compute:place", "compute:observe", "compute:score", "vault:score",
})
_DEFAULT_AUDIENCE = "looplab-api"
_MAX_WORKER_TTL = 300
_MAX_OWNER_TTL = 3600
_MAX_TOKEN_LENGTH = 4096
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}")
_IDENTITY_FIELDS = frozenset({
    "access", "actor", "authorization", "capabilities", "is_owner", "namespace_id", "owner",
    "principal", "principal_id", "principal_kind", "role", "session_id",
})


def _unauthenticated() -> ProtocolError:
    return ProtocolError(ErrorCode.UNAUTHENTICATED, "A valid transport credential is required")


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode(data: str) -> bytes:
    raw = base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)
    if _encode(raw) != data:
        raise ValueError("Noncanonical token encoding")
    return raw


@dataclass(frozen=True, slots=True)
class AuthenticatedPrincipal:
    kind: PrincipalKind
    access: AccessContext
    expires_at: int | None = None


class PrincipalAuthenticator:
    """Authority-only issuer and verifier. A worker receives only its bearer token.

    Pass a connected socket only at a trusted local listener. A Unix owner UID must
    be separate from any untrusted worker UID if that worker can reach the listener.
    """

    def __init__(
        self, *, owner_key: bytes | None = None, worker_key: bytes,
        unix_owners: Mapping[tuple[int, str], str] | None = None,
        worker_capabilities: Iterable[str] = WORKER_CAPABILITIES,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if len(worker_key) < 32 or owner_key is not None and (
            len(owner_key) < 32 or hmac.compare_digest(worker_key, owner_key)
        ):
            raise ValueError("Signing keys must be distinct and at least 32 bytes")
        self._keys = {PrincipalKind.OWNER: owner_key, PrincipalKind.WORKER: worker_key}
        self._unix_owners = dict(unix_owners or {})
        if any(not _identifier(namespace) or not _identifier(subject)
               for (_, namespace), subject in self._unix_owners.items()):
            raise ValueError("Invalid Unix owner identity")
        self._worker_capabilities = frozenset(worker_capabilities)
        if not self._worker_capabilities <= WORKER_CAPABILITIES:
            raise ValueError("Unknown worker capability")
        self._clock = clock

    def issue_owner(self, subject: str, namespace: str, *, ttl_s: int = 900) -> str:
        return self._issue(PrincipalKind.OWNER, subject, namespace, (), _DEFAULT_AUDIENCE, None, ttl_s)

    def issue_worker(
        self, subject: str, namespace: str, capabilities: Iterable[str], *, ttl_s: int = 120,
        audience: str = _DEFAULT_AUDIENCE, scope: str | None = None,
    ) -> str:
        scopes = tuple(sorted(set(capabilities)))
        if not scopes or not set(scopes) <= self._worker_capabilities:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Invalid worker capability grant")
        if (audience != _DEFAULT_AUDIENCE and scope is None) or (
            "vault:score" in scopes and (audience != "looplab-blind-vault" or scopes != ("vault:score",))
        ):
            raise ValueError("Workload credentials require a dedicated audience and resource scope")
        return self._issue(PrincipalKind.WORKER, subject, namespace, scopes, audience, scope, ttl_s)

    def _issue(
        self, kind: PrincipalKind, subject: str, namespace: str, capabilities: tuple[str, ...],
        audience: str, scope: str | None, ttl_s: int,
    ) -> str:
        key = self._keys[kind]
        if key is None:
            raise ValueError("Owner session issuance is disabled")
        if not all(map(_identifier, (subject, namespace, audience))) or (
            scope is not None and not _identifier(scope)
        ) or type(ttl_s) is not int or not 1 <= ttl_s <= self._max_ttl(kind):
            raise ValueError("Invalid credential identity, scope, or lifetime")
        now = int(self._clock())
        claims = canonical_json({
            "subject": subject, "namespace": namespace, "session": secrets.token_hex(16),
            "capabilities": capabilities, "audience": audience, "scope": scope,
            "issued": now, "expires": now + ttl_s,
        })
        signed = f"ll-{kind}-v1.{_encode(claims)}"
        return f"{signed}.{_encode(hmac.digest(key, signed.encode('ascii'), 'sha256'))}"

    @staticmethod
    def _max_ttl(kind: PrincipalKind) -> int:
        return _MAX_OWNER_TTL if kind == PrincipalKind.OWNER else _MAX_WORKER_TTL

    def credential_time(self) -> float:
        return self._clock()

    def verify_token(
        self, token: str, *, namespace: str | None = None, audience: str = _DEFAULT_AUDIENCE,
        scope: str | None = None,
    ) -> AuthenticatedPrincipal:
        if not isinstance(token, str) or len(token) > _MAX_TOKEN_LENGTH:
            raise _unauthenticated()
        try:
            prefix, payload, signature = token.split(".")
            kind = {f"ll-{kind}-v1": kind for kind in PrincipalKind}[prefix]
            key = self._keys[kind]
            signed = f"{prefix}.{payload}".encode("ascii")
            if key is None or not hmac.compare_digest(hmac.digest(key, signed, "sha256"), _decode(signature)):
                raise _unauthenticated()
            claims = json.loads(_decode(payload))
            issued, expires = claims["issued"], claims["expires"]
            if not all(_identifier(claims[field]) for field in ("subject", "namespace", "session", "audience")):
                raise _unauthenticated()
            if type(issued) is not int or type(expires) is not int or (
                not 0 < expires - issued <= self._max_ttl(kind) or not issued <= self._clock() < expires
            ):
                raise _unauthenticated()
            if not isinstance(claims["capabilities"], list) or not (
                claims["scope"] is None or _identifier(claims["scope"])
            ):
                raise _unauthenticated()
            capabilities = tuple(claims["capabilities"])
            permitted = (
                set(capabilities) <= self._worker_capabilities if kind == PrincipalKind.WORKER else not capabilities
            )
            if not permitted:
                raise _unauthenticated()
        except (ValueError, KeyError, TypeError, RecursionError):
            raise _unauthenticated() from None
        if (namespace is not None and claims["namespace"] != namespace) or (
            claims["audience"] != audience or claims["scope"] != scope
        ):
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Credential scope does not match the request")
        access = AccessContext(
            f"{kind}:{claims['subject']}", claims["namespace"], claims["session"], kind, capabilities,
        )
        return AuthenticatedPrincipal(kind, access, expires)

    def authenticate_unix(self, connection: socket.socket, namespace: str) -> AuthenticatedPrincipal:
        try:
            uid = _peer_uid(connection)
            subject = self._unix_owners[uid, namespace]
        except (OSError, KeyError):
            raise _unauthenticated() from None
        access = AccessContext(f"owner:{subject}", namespace, f"unix:{uid}", PrincipalKind.OWNER)
        return AuthenticatedPrincipal(PrincipalKind.OWNER, access)

    def authenticate_request(
        self, headers: Mapping[str, str], body: JSONMap, *, namespace: str,
        unix_connection: socket.socket | None = None,
    ) -> AuthenticatedPrincipal:
        normalized = []
        for name, value in headers.items():
            name = name.lower().replace("-", "_")
            if name == "authorization":
                normalized.append(value)
            elif name.removeprefix("x_").removeprefix("looplab_") in _IDENTITY_FIELDS:
                raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Request headers cannot assert identity")
        if _IDENTITY_FIELDS.intersection(body):
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Command arguments cannot assert identity")
        if normalized:
            if len(normalized) != 1:
                raise _unauthenticated()
            scheme, _, token = normalized[0].partition(" ")
            if scheme.lower() != "bearer" or not token:
                raise _unauthenticated()
            return self.verify_token(token, namespace=namespace)
        if unix_connection is not None:
            return self.authenticate_unix(unix_connection, namespace)
        raise _unauthenticated()


def _peer_uid(connection: socket.socket) -> int:
    if connection.family != socket.AF_UNIX:
        raise OSError("Expected Unix connection")
    connection.getpeername()
    if hasattr(socket, "SO_PEERCRED"):
        size = struct.calcsize("=iII")
        return struct.unpack("=iII", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))[1]
    libc = ctypes.CDLL(None, use_errno=True)
    getpeereid = getattr(libc, "getpeereid", None)
    if getpeereid is None:
        raise OSError("Unix peer credentials unavailable")
    getpeereid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
    getpeereid.restype = ctypes.c_int
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if getpeereid(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
        raise OSError(ctypes.get_errno(), "Unix peer credentials unavailable")
    return uid.value
