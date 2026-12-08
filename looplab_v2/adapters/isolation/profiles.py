"""Capability-based isolation admission and operator-key envelope sealing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from hashlib import sha256
import hmac
import os
from pathlib import Path
import secrets
import shutil
import struct
import subprocess
from threading import RLock
from types import MappingProxyType
from typing import Protocol

from looplab_v2.core.policy import validate_isolation_capabilities
from looplab_v2.protocol.dto import (
    ActionKey, BoundaryPlan, BoundaryReceipt, BoundaryRef, ExecutionFence, IsolationAttestation,
    IsolationCapabilities, IsolationContour, IsolationRequest, TeardownReceipt, content_digest,
)
from looplab_v2.protocol.errors import ErrorCode, ProtocolError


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
    backend: BoundaryBackend | None
    prepared: bool = False
    teardown: TeardownReceipt | None = None


class ProfileIsolationProvider:
    """Implement the frozen IsolationProvider with trusted, host-specific backends.

    The built-in L0 boundary is cooperative and claims no security capabilities.
    Configuring a stronger contour name, or passing flags in BoundaryPlan.parameters,
    cannot by itself advertise enforcement.
    """

    def __init__(self, backends: Mapping[IsolationContour, BoundaryBackend] | None = None) -> None:
        self._backends = dict(backends or {})
        self._boundaries: dict[BoundaryRef, _Boundary] = {}
        self._lock = RLock()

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
        if request.contour == IsolationContour.L0:
            return IsolationCapabilities((IsolationContour.L0,), ())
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
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "A boundary requires an action, invocation, and execution fence")
        ref = BoundaryRef("isolation:" + content_digest(key))
        with self._lock:
            boundary = self._boundaries.get(ref)
            if boundary is not None:
                if boundary.plan != plan:
                    raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Boundary action already binds another plan")
                if boundary.teardown is not None:
                    raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Boundary has already been destroyed")
                if boundary.prepared:
                    return boundary.receipt
            self.require_launch(plan.request)
            if boundary is None:
                backend = None if plan.request.contour == IsolationContour.L0 else self._backends[plan.request.contour]
                boundary = _Boundary(plan, BoundaryReceipt(ref, secrets.token_urlsafe(24)), backend)
                self._boundaries[ref] = boundary
            if boundary.backend is not None:
                try:
                    boundary.backend.prepare(plan, ref)
                except OSError:
                    raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "Physical boundary preparation failed") from None
            boundary.prepared = True
            return boundary.receipt

    def attest(self, boundary: BoundaryRef, nonce: str) -> IsolationAttestation:
        with self._lock:
            record = self._boundaries.get(boundary)
            if record is None or not record.prepared or record.teardown is not None or record.receipt.nonce != nonce:
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "Boundary challenge is unavailable")
            request = record.plan.request
            try:
                evidence = (record.backend.attest(record.plan, boundary, nonce) if record.backend is not None
                            else BoundaryEvidence(CapabilityVector(), "cooperative-l0"))
            except OSError:
                evidence = None
            claims = self._claims(request.contour, evidence)
            if evidence is None or not self._required(request).issubset(claims):
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "Physical boundary lacks required attestation")
            reference = "isolation:" + content_digest((boundary, record.plan, nonce, evidence.evidence_ref, claims))
            return IsolationAttestation(request.contour, nonce=nonce, evidence_ref=reference,
                                        **dict.fromkeys(claims, True))

    def destroy(self, boundary: BoundaryRef, fence: ExecutionFence) -> TeardownReceipt:
        with self._lock:
            record = self._boundaries.get(boundary)
            if record is None or record.plan.fence != fence:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Boundary custody could not be verified for this fence")
            if record.teardown is not None:
                return record.teardown
            try:
                evidence = (record.backend.destroy(record.plan, boundary) if record.backend is not None
                            else "cooperative-l0")
            except OSError:
                evidence = None
            if not evidence:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Physical boundary teardown could not be verified")
            reference = "isolation:" + content_digest((boundary, fence, evidence))
            record.teardown = TeardownReceipt(boundary, True, reference)
            return record.teardown


# RSA-OAEP wraps a random secret. OpenSSL encrypts the payload with AES-256-CTR,
# and a separately derived HMAC authenticates the envelope before any decryption.
_SEAL_MAGIC = b"LL-SEAL\x01"
_MAX_SEALED_BYTES = 64 * 1024 * 1024
_TAG_BYTES = sha256().digest_size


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


class OperatorKeyUnsealer:
    """Open envelopes wherever the operator keeps the corresponding private key."""

    def __init__(self, private_key: str | Path, *, openssl: str | Path | None = None) -> None:
        self._key = Path(private_key).absolute()
        self._crypto = _OpenSSL(openssl)

    def unseal(self, data: bytes, *, context: bytes = b"") -> bytes:
        start = len(_SEAL_MAGIC) + 2
        if not data.startswith(_SEAL_MAGIC) or len(data) < start + 256 + 16 + _TAG_BYTES or (
            len(data) > _MAX_SEALED_BYTES + start + 1024 + 16 + _TAG_BYTES or len(context) > 4096
        ):
            raise SealingError("Invalid envelope")
        size = struct.unpack_from("!H", data, len(_SEAL_MAGIC))[0]
        if not 256 <= size <= 1024 or len(data) < start + size + 16 + _TAG_BYTES:
            raise SealingError("Invalid envelope")
        envelope, tag = data[:-_TAG_BYTES], data[-_TAG_BYTES:]
        secret = self._crypto.wrap(self._key, envelope[start:start + size], decrypt=True)
        if len(secret) != 32 or not hmac.compare_digest(_seal_tag(secret, envelope, context), tag):
            raise SealingError("Envelope authentication failed")
        encrypted = envelope[start + size:]
        if len(encrypted) > _MAX_SEALED_BYTES + 16:
            raise SealingError("Envelope input exceeds its size limit")
        return self._crypto.crypt(encrypted, secret, decrypt=True)
