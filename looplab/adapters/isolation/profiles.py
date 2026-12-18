"""Capability-based isolation admission and operator-key envelope sealing."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, fields
from hashlib import sha256
import hmac
import json
from math import isfinite
import os
from pathlib import Path
import secrets
import shutil
import struct
import subprocess
import tempfile
from threading import RLock
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol

from looplab.core.policy import validate_isolation_capabilities
from looplab.protocol.commands import decode_value
from looplab.protocol.dto import (
    ActionKey, BoundaryPlan, BoundaryReceipt, BoundaryRef, ExecutionFence, IsolationAttestation,
    IsolationCapabilities, IsolationContour, IsolationRequest, TeardownReceipt, canonical_json,
    content_digest,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

if TYPE_CHECKING:
    from .blind_vault import ScoreReceipt


@dataclass(frozen=True, slots=True)
class CapabilityVector:
    label_confidentiality: bool = False
    scorer_integrity: bool = False
    journal_integrity: bool = False
    process_containment: bool = False
    device_exclusivity: bool = False
    network_containment: bool = False
    credential_isolation: bool = False
    durability: bool = False

    def verified(self) -> tuple[str, ...]:
        return tuple(field.name for field in fields(self) if getattr(self, field.name) is True)


_HOST_BOUNDARY = frozenset({
    "label_confidentiality", "scorer_integrity", "journal_integrity", "process_containment",
    "network_containment", "credential_isolation",
})
PROFILE_REQUIREMENTS = MappingProxyType({
    IsolationContour.L0: frozenset(),
    IsolationContour.L1: frozenset({"process_containment"}),
    IsolationContour.L1_SEALED: frozenset({"process_containment", "label_confidentiality"}),
    IsolationContour.L2_HOST: _HOST_BOUNDARY,
    IsolationContour.L2_CONTAINER: _HOST_BOUNDARY,
    IsolationContour.L2_BLIND_VAULT: frozenset({
        "label_confidentiality", "scorer_integrity", "journal_integrity", "credential_isolation", "durability",
    }),
})


@dataclass(frozen=True, slots=True)
class BoundaryEvidence:
    capabilities: CapabilityVector
    evidence_ref: str


class BoundaryBackend(Protocol):
    """Owner-installed physical enforcement and probe implementation for one profile.

    Probe from the actual worker identity, including negative read/write or escape
    checks. Prepare and destroy are idempotent by boundary ID and execution fence.
    Attest rechecks the prepared boundary for the supplied challenge before launch.
    Return no evidence when a check or the physical target is unavailable.
    """

    def probe(self, request: IsolationRequest) -> BoundaryEvidence | None: ...
    def prepare(self, plan: BoundaryPlan, boundary: BoundaryRef) -> None: ...
    def attest(self, plan: BoundaryPlan, boundary: BoundaryRef, nonce: str) -> BoundaryEvidence | None: ...
    def destroy(self, plan: BoundaryPlan, boundary: BoundaryRef) -> str | None: ...


@dataclass(slots=True)
class _Boundary:
    plan: BoundaryPlan
    receipt: BoundaryReceipt
    backend: BoundaryBackend
    prepared: bool = False
    teardown: TeardownReceipt | None = None
    busy: bool = False
    recovered: bool = False


def _fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class ProfileIsolationProvider:
    """Implement the frozen IsolationProvider with trusted, host-specific backends.

    The built-in L0 boundary is cooperative and claims no security capabilities.
    Configuring a stronger contour name, or passing flags in BoundaryPlan.parameters,
    cannot by itself advertise enforcement.
    """

    def __init__(
        self,
        backends: Mapping[IsolationContour, BoundaryBackend] | None = None,
        *,
        state_dir: str | Path | None = None,
    ) -> None:
        from .backends import L0CooperativeBoundary

        self._backends = {IsolationContour.L0: L0CooperativeBoundary(), **(backends or {})}
        self._boundaries: dict[BoundaryRef, _Boundary] = {}
        self._lock = RLock()
        resolved_dir: Path | None = Path(state_dir).absolute() if state_dir is not None else None
        if resolved_dir is None:
            for backend in self._backends.values():
                backend_root = getattr(backend, "_root", None)
                if isinstance(backend_root, Path):
                    resolved_dir = backend_root / ".boundaries"
                    break
        self._state_dir = resolved_dir

    def _record_path(self, ref: BoundaryRef) -> Path | None:
        if self._state_dir is None:
            return None
        return self._state_dir / f"{content_digest(ref)}.json"

    def _persist(
        self, ref: BoundaryRef, record: _Boundary, *, error_code: ErrorCode = ErrorCode.EXECUTION_UNKNOWN,
    ) -> None:
        target = self._record_path(ref)
        if target is None:
            return
        try:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            workspaces = getattr(record.backend, "_workspaces", None)
            workspace = str(workspaces[ref]) if isinstance(workspaces, dict) and ref in workspaces else None
            unconfirmed_payload: dict[str, object] | None = None
            unconfirmed_map = getattr(record.backend, "_unconfirmed", None)
            if isinstance(unconfirmed_map, dict) and ref in unconfirmed_map:
                entry = unconfirmed_map[ref]
                if isinstance(entry, str):
                    unconfirmed_payload = {"kind": "unit", "name": entry}
                elif isinstance(entry, tuple) and len(entry) == 2:
                    unconfirmed_payload = {
                        "kind": "container",
                        "name": str(entry[0]),
                        "possible_late_create": bool(entry[1]),
                    }
            payload = {
                "boundary_id": ref.boundary_id,
                "nonce": record.receipt.nonce,
                "plan": record.plan,
                "prepared": record.prepared,
                "busy": record.busy,
                "teardown": record.teardown,
                "workspace": workspace,
                "unconfirmed": unconfirmed_payload,
            }
            fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".bnd-")
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(canonical_json(payload))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, target)
                _fsync_directory(target.parent)
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(tmp)
        except OSError as exc:
            raise ProtocolError(
                error_code, f"Could not durably persist boundary custody record: {exc}",
            ) from None

    def _lookup_boundary(self, ref: BoundaryRef) -> _Boundary | None:
        record = self._boundaries.get(ref)
        if record is not None:
            return record
        target = self._record_path(ref)
        if target is None or not target.is_file():
            return None
        try:
            raw = json.loads(target.read_bytes())
            if not isinstance(raw, Mapping) or raw.get("boundary_id") != ref.boundary_id:
                return None
            plan = decode_value(BoundaryPlan, raw["plan"])
            backend = self._backends.get(plan.request.contour)
            if backend is None:
                return None
            teardown = decode_value(TeardownReceipt, raw["teardown"]) if raw.get("teardown") else None
            receipt = BoundaryReceipt(ref, str(raw["nonce"]))
            prepared = bool(raw.get("prepared"))
            busy = bool(raw.get("busy"))
            if prepared and teardown is None:
                ws = raw.get("workspace")
                workspaces = getattr(backend, "_workspaces", None)
                if ws is not None:
                    if not isinstance(ws, str) or not ws or not isinstance(workspaces, dict):
                        return None
                    backend_root = getattr(backend, "_root", None)
                    if not isinstance(backend_root, Path):
                        return None
                    ws_path = Path(ws)
                    resolved_root = backend_root.resolve(strict=False)
                    resolved_ws = ws_path.resolve(strict=False)
                    if (
                        ws_path.is_symlink()
                        or resolved_ws == resolved_root
                        or not resolved_ws.is_relative_to(resolved_root)
                    ):
                        return None
                    workspaces.setdefault(ref, ws_path)
                active = getattr(backend, "_active", None)
                if isinstance(active, dict):
                    active.setdefault(ref, plan)
                unconfirmed_raw = raw.get("unconfirmed")
                unconfirmed_map = getattr(backend, "_unconfirmed", None)
                if isinstance(unconfirmed_raw, Mapping) and isinstance(unconfirmed_map, dict):
                    kind = unconfirmed_raw.get("kind")
                    name = unconfirmed_raw.get("name")
                    if kind == "unit" and isinstance(name, str) and name:
                        unconfirmed_map.setdefault(ref, name)
                    elif kind == "container" and isinstance(name, str) and name:
                        unconfirmed_map.setdefault(ref, (name, bool(unconfirmed_raw.get("possible_late_create"))))
            loaded = _Boundary(plan, receipt, backend, prepared=prepared, teardown=teardown, busy=busy, recovered=True)
            self._boundaries[ref] = loaded
            return loaded
        except (OSError, ValueError, KeyError, TypeError, ProtocolError):
            return None

    @staticmethod
    def _required(request: IsolationRequest) -> frozenset[str]:
        extra = set(request.required_capabilities)
        validate_isolation_capabilities(request.required_capabilities)
        if request.resources.exclusive or (
            request.resources.accelerator_count > 0
            and request.contour in {IsolationContour.L2_HOST, IsolationContour.L2_CONTAINER}
        ):
            extra.add("device_exclusivity")
        return PROFILE_REQUIREMENTS[request.contour] | extra

    @staticmethod
    def _claims(contour: IsolationContour, evidence: BoundaryEvidence | None) -> tuple[str, ...]:
        if evidence is None or not evidence.evidence_ref or contour == IsolationContour.L0:
            return ()
        caps = evidence.capabilities.verified()
        if contour == IsolationContour.L1:
            return tuple(cap for cap in caps if cap != "label_confidentiality")
        return caps

    def probe(self, request: IsolationRequest) -> IsolationCapabilities:
        required = self._required(request)
        backend = self._backends.get(request.contour)
        evidence = None
        if backend is not None:
            try:
                evidence = backend.probe(request)
            except OSError:
                return IsolationCapabilities()
        claims = self._claims(request.contour, evidence)
        supported = evidence is not None and required.issubset(claims)
        return IsolationCapabilities((request.contour,) if supported else (), claims)

    def require_launch(self, request: IsolationRequest) -> IsolationCapabilities:
        supported = self.probe(request)
        if request.contour not in supported.contours or not self._required(request).issubset(supported.capabilities):
            raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "Required isolation capabilities are unavailable")
        return supported

    def prepare(self, plan: BoundaryPlan, key: ActionKey) -> BoundaryReceipt:
        if not key.action_id or not plan.invocation_key or not plan.fence.store_incarnation_id or (
            plan.fence.execution_fence < 1
        ):
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST, "A boundary requires an action, invocation, and execution fence",
            )
        ref = BoundaryRef("isolation:" + content_digest(key))
        with self._lock:
            boundary = self._lookup_boundary(ref)
            if boundary is not None:
                if boundary.plan != plan:
                    raise ProtocolError(
                        ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Boundary action already binds another plan",
                    )
                if boundary.teardown is not None:
                    raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Boundary has already been destroyed")
                if boundary.prepared:
                    return boundary.receipt
            self.require_launch(plan.request)
            if boundary is None:
                backend = self._backends[plan.request.contour]
                boundary = _Boundary(plan, BoundaryReceipt(ref, secrets.token_urlsafe(24)), backend)
                self._boundaries[ref] = boundary
            try:
                boundary.backend.prepare(plan, ref)
            except OSError:
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "Physical boundary preparation failed") from None
            boundary.prepared = True
            try:
                self._persist(ref, boundary, error_code=ErrorCode.ISOLATION_UNENFORCEABLE)
            except ProtocolError:
                boundary.prepared = False
                with suppress(OSError, ProtocolError):
                    boundary.backend.destroy(plan, ref)
                self._boundaries.pop(ref, None)
                raise
            return boundary.receipt

    def attest(self, boundary: BoundaryRef, nonce: str) -> IsolationAttestation:
        with self._lock:
            record = self._lookup_boundary(boundary)
            if (record is None or not record.prepared or record.teardown is not None
                    or not isinstance(nonce, str) or not nonce.isascii()
                    or not hmac.compare_digest(record.receipt.nonce, nonce)):
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "Boundary challenge is unavailable")
            request = record.plan.request
            try:
                evidence = record.backend.attest(record.plan, boundary, nonce)
            except OSError:
                evidence = None
            claims = self._claims(request.contour, evidence)
            if evidence is None or not self._required(request).issubset(claims):
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "Physical boundary lacks required attestation")
            reference = "isolation:" + content_digest((boundary, record.plan, nonce, evidence.evidence_ref, claims))
            return IsolationAttestation(request.contour, nonce=nonce, evidence_ref=reference,
                                        **dict.fromkeys(claims, True))

    def run(
        self, boundary: BoundaryRef, nonce: str, argv: tuple[str, ...], *,
        input: bytes | None = None, timeout_s: float = 300,
    ) -> subprocess.CompletedProcess[bytes]:
        """Run an argv through the prepared boundary's launcher.

        Trusted runner integration must use this entry point for command backends.
        There is no fall back to an unrestricted subprocess.
        """
        if (type(argv) is not tuple or not argv or not argv[0]
                or not all(isinstance(arg, str) and "\x00" not in arg for arg in argv)
                or type(timeout_s) not in (int, float) or not isfinite(timeout_s) or timeout_s <= 0
                or (input is not None and type(input) is not bytes)):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "An executable and finite positive deadline are required")
        with self._operation(boundary, nonce) as record:
            execute = getattr(record.backend, "run", None)
            if execute is None:
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "This boundary does not accept commands")
            try:
                return execute(record.plan, boundary, argv, input=input, timeout_s=timeout_s)
            except OSError:
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "Physical boundary execution failed") from None

    def score_predictions(
        self, boundary: BoundaryRef, nonce: str, token: str, ticket_id: str, predictions: bytes,
    ) -> ScoreReceipt:
        """Send only prediction bytes to the prepared vault."""
        if type(predictions) is not bytes:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Expected data-only Parquet bytes")
        with self._operation(boundary, nonce) as record:
            score = getattr(record.backend, "score_predictions", None)
            if score is None:
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "This boundary does not accept vault scoring")
            return score(record.plan, boundary, token, ticket_id, predictions)

    @contextmanager
    def _operation(self, boundary: BoundaryRef, nonce: str) -> Iterator[_Boundary]:
        with self._lock:
            record = self._lookup_boundary(boundary)
            if record is not None and record.busy:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The boundary already has an active execution")
            self.attest(boundary, nonce)
            if record is None:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The boundary record is unavailable")
            record.busy = True
            try:
                self._persist(boundary, record, error_code=ErrorCode.EXECUTION_UNKNOWN)
            except ProtocolError:
                record.busy = False
                raise
        try:
            yield record
        finally:
            with self._lock:
                record.busy = False
                try:
                    self._persist(boundary, record, error_code=ErrorCode.EXECUTION_UNKNOWN)
                except ProtocolError:
                    record.busy = True
                    raise

    def destroy(self, boundary: BoundaryRef, fence: ExecutionFence) -> TeardownReceipt:
        with self._lock:
            record = self._lookup_boundary(boundary)
            if record is None or record.plan.fence != fence:
                raise ProtocolError(
                    ErrorCode.EXECUTION_UNKNOWN, "Boundary custody could not be verified for this fence",
                )
            if record.busy:
                recover = getattr(record.backend, "recover_crashed", None) if record.recovered else None
                recovered_ok = False
                if callable(recover):
                    try:
                        recovered_ok = bool(recover(record.plan, boundary))
                    except OSError:
                        recovered_ok = False
                if not recovered_ok:
                    raise ProtocolError(
                        ErrorCode.EXECUTION_UNKNOWN, "Boundary custody could not be verified for this fence",
                    )
                record.busy = False
                self._persist(boundary, record, error_code=ErrorCode.EXECUTION_UNKNOWN)
            if record.teardown is not None:
                return record.teardown
            try:
                evidence = record.backend.destroy(record.plan, boundary)
            except OSError:
                evidence = None
            if not evidence:
                self._persist(boundary, record, error_code=ErrorCode.EXECUTION_UNKNOWN)
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Physical boundary teardown could not be verified")
            reference = "isolation:" + content_digest((boundary, fence, evidence))
            record.teardown = TeardownReceipt(boundary, True, reference)
            target = self._record_path(boundary)
            if target is not None:
                try:
                    target.unlink(missing_ok=True)
                    _fsync_directory(target.parent)
                except OSError as exc:
                    raise ProtocolError(
                        ErrorCode.EXECUTION_UNKNOWN, f"Could not durably remove destroyed boundary record: {exc}",
                    ) from None
            return record.teardown


# RSA-OAEP wraps a random secret. OpenSSL encrypts the payload with AES-256-CTR,
# and a separately derived HMAC authenticates the envelope before any decryption.
_SEAL_MAGIC = b"LL-SEAL\x01"
_MAX_SEALED_BYTES = 64 * 1024 * 1024
_TAG_BYTES = sha256().digest_size
_MAX_ENVELOPE_BYTES = _MAX_SEALED_BYTES + len(_SEAL_MAGIC) + 2 + 1024 + 16 + _TAG_BYTES


class SealingError(ValueError):
    """The configured operation could not produce or open an authenticated envelope."""


class _OpenSSL:
    def __init__(self, binary: str | Path | None) -> None:
        target = os.fspath(binary) if binary is not None else shutil.which("openssl", path=os.defpath)
        if target is None or not Path(target).is_absolute():
            raise SealingError("Configure a trusted OpenSSL executable")
        self.binary = target

    def run(self, args: list[str], data: bytes, *, secret: bytes | None = None) -> bytes:
        read_fd = -1
        try:
            if secret is not None:
                read_fd, write_fd = os.pipe()
                try:
                    os.write(write_fd, secret.hex().encode("ascii") + b"\n")
                finally:
                    os.close(write_fd)
                args = [*args, "-pass", f"fd:{read_fd}"]
            return subprocess.run(
                [self.binary, *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={"LC_ALL": "C"}, check=True, timeout=30,
                pass_fds=(read_fd,) if read_fd >= 0 else (),
            ).stdout
        except (OSError, subprocess.SubprocessError):
            raise SealingError("Envelope cryptographic operation failed") from None
        finally:
            if read_fd >= 0:
                os.close(read_fd)

    def wrap(self, key: Path, data: bytes, *, decrypt: bool) -> bytes:
        operation = ["-decrypt"] if decrypt else ["-encrypt", "-pubin"]
        return self.run([
            "pkeyutl", *operation, "-inkey", str(key), "-pkeyopt", "rsa_padding_mode:oaep",
            "-pkeyopt", "rsa_oaep_md:sha256", "-pkeyopt", "rsa_mgf1_md:sha256",
        ], data)

    def crypt(self, data: bytes, secret: bytes, *, decrypt: bool) -> bytes:
        args = ["enc", "-aes-256-ctr", "-pbkdf2", "-iter", "10000", "-md", "sha256"]
        if decrypt:
            args.append("-d")
        return self.run(args, data, secret=hmac.digest(secret, b"looplab-envelope-v1/encryption", "sha256"))


def _seal_tag(secret: bytes, envelope: bytes, context: bytes) -> bytes:
    key = hmac.digest(secret, b"looplab-envelope-v1/authentication", "sha256")
    mac = hmac.new(key, struct.pack("!I", len(context)), "sha256")
    mac.update(context)
    mac.update(envelope)
    return mac.digest()


class PublicKeySealer:
    """Produce authenticated envelopes on a host holding only the operator's RSA public key."""

    def __init__(self, public_key: str | Path, *, openssl: str | Path | None = None) -> None:
        self._key = Path(public_key).absolute()
        self._crypto = _OpenSSL(openssl)

    def seal(self, plaintext: bytes, *, context: bytes = b"") -> bytes:
        if len(plaintext) > _MAX_SEALED_BYTES or len(context) > 4096:
            raise SealingError("Envelope input exceeds its size limit")
        secret = secrets.token_bytes(32)
        wrapped = self._crypto.wrap(self._key, secret, decrypt=False)
        if not 256 <= len(wrapped) <= 1024:
            raise SealingError("Expected an RSA public key between 2048 and 8192 bits")
        encrypted = self._crypto.crypt(plaintext, secret, decrypt=False)
        envelope = _SEAL_MAGIC + struct.pack("!H", len(wrapped)) + wrapped + encrypted
        return envelope + _seal_tag(secret, envelope, context)

    def check_recipient(self) -> None:
        """Check that the configured file contains exactly a public recipient key."""
        try:
            with self._key.open("rb") as stream:
                data = stream.read(16385).strip()
        except OSError:
            raise SealingError("Envelope recipient is unavailable") from None
        if len(data) > 16384 or data.count(b"-----BEGIN ") != 1 or data.count(b"-----END ") != 1 or not any(
            data.startswith(b"-----BEGIN " + kind + b"-----") and data.endswith(b"-----END " + kind + b"-----")
            for kind in (b"PUBLIC KEY", b"RSA PUBLIC KEY")
        ):
            raise SealingError("Expected a public recipient key")
        self.seal(b"")


def _envelope_parts(data: bytes) -> tuple[bytes, bytes, bytes, bytes]:
    start = len(_SEAL_MAGIC) + 2
    if not data.startswith(_SEAL_MAGIC) or not start + 256 + 16 + _TAG_BYTES <= len(data) <= _MAX_ENVELOPE_BYTES:
        raise SealingError("Invalid envelope")
    size = struct.unpack_from("!H", data, len(_SEAL_MAGIC))[0]
    envelope, tag = data[:-_TAG_BYTES], data[-_TAG_BYTES:]
    encrypted = envelope[start + size:]
    if not 256 <= size <= 1024 or not 16 <= len(encrypted) <= _MAX_SEALED_BYTES + 16:
        raise SealingError("Invalid envelope")
    return envelope, tag, envelope[start:start + size], encrypted


class OperatorKeyUnsealer:
    """Open envelopes wherever the operator keeps the corresponding private key."""

    def __init__(self, private_key: str | Path, *, openssl: str | Path | None = None) -> None:
        self._key = Path(private_key).absolute()
        self._crypto = _OpenSSL(openssl)

    def unseal(self, data: bytes, *, context: bytes = b"") -> bytes:
        if len(context) > 4096:
            raise SealingError("Invalid envelope")
        envelope, tag, wrapped, encrypted = _envelope_parts(data)
        secret = self._crypto.wrap(self._key, wrapped, decrypt=True)
        if len(secret) != 32 or not hmac.compare_digest(_seal_tag(secret, envelope, context), tag):
            raise SealingError("Envelope authentication failed")
        return self._crypto.crypt(encrypted, secret, decrypt=True)
