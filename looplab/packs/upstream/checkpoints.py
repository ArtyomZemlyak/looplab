"""Cooperative, fenced checkpoint registration with immutable CAS history."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat

from looplab.core.leases import require_execution_fence
from looplab.core.ports import ArtifactStore, AuthorityStore, AuthorityView
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError


DURABILITY_LEVELS = (
    "LOCAL_WRITTEN", "COPY_RETURNED", "MOUNT_READBACK_OK",
    "REMOTE_OBJECT_CONFIRMED", "RESTORE_VERIFIED",
)
EXTERNAL_CHUNK_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ExternalArtifactPin(d.FrozenDTO):
    path: str
    sha256: str
    st_dev: int
    st_ino: int
    st_size: int
    st_mtime_ns: int
    durability: str = "LOCAL_WRITTEN"

    def __post_init__(self) -> None:
        if (not Path(self.path).is_absolute() or self.durability not in DURABILITY_LEVELS
            or len(self.sha256) != 64 or set(self.sha256) - set("0123456789abcdef")
            or any(type(value) is not int or value < 0
                   for value in (self.st_dev, self.st_ino, self.st_size))
            or type(self.st_mtime_ns) is not int):
            raise ValueError("Invalid external artifact pin")

    @property
    def identity(self) -> tuple[int, int, int, int]:
        return self.st_dev, self.st_ino, self.st_size, self.st_mtime_ns


def _external_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _external_path(path: str | os.PathLike[str]) -> Path:
    raw = Path(path)
    if ".." in raw.parts:
        raise ValueError("External artifact paths cannot contain parent traversal")
    path = raw.absolute()
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("External artifact paths cannot traverse symlinks")
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("External artifact must be a regular file")
    return path


def register_external(
    path: str | os.PathLike[str], *, durability: str = "LOCAL_WRITTEN",
) -> ExternalArtifactPin:
    """Hash a stable external file with one reusable four-MiB buffer."""
    if durability not in DURABILITY_LEVELS:
        raise ValueError("Unknown durability level")
    target = _external_path(path)
    from looplab.runtime.workspace import secure_regular

    initial = target.lstat()
    with secure_regular(target) as stream:
        start = os.fstat(stream.fileno())
        if not stat.S_ISREG(start.st_mode) or _external_identity(initial) != _external_identity(start):
            raise ValueError("External file changed before hashing")
        digest = sha256()
        buffer = bytearray(EXTERNAL_CHUNK_BYTES)
        view = memoryview(buffer)
        total = 0
        while True:
            size = stream.readinto(buffer)
            if not size:
                break
            total += size
            if total > start.st_size:
                raise ValueError("External artifact grew while being hashed")
            digest.update(view[:size])
        end = os.fstat(stream.fileno())
    final = _external_path(target).lstat()
    if (total != start.st_size or _external_identity(start) != _external_identity(end)
        or _external_identity(start) != _external_identity(final)
        or start.st_ctime_ns != end.st_ctime_ns or end.st_ctime_ns != final.st_ctime_ns):
        raise ValueError("External artifact changed while being hashed")
    return ExternalArtifactPin(str(target), digest.hexdigest(), *_external_identity(start), durability)


def verify_external(pin: ExternalArtifactPin) -> dict:
    """Return evidence without mutating the pin or the historical checkpoint chain."""
    if not isinstance(pin, ExternalArtifactPin):
        raise TypeError("Expected ExternalArtifactPin")
    try:
        current = register_external(pin.path, durability=pin.durability)
    except FileNotFoundError:
        return {"status": "EXTERNAL_OBJECT_MISSING", "verified": False}
    except (OSError, ValueError):
        return {"status": "EXTERNAL_OBJECT_UNREADABLE", "verified": False}
    if current.identity != pin.identity:
        return {"status": "EXTERNAL_OBJECT_CHANGED", "verified": False}
    if current.sha256 != pin.sha256:
        return {"status": "EXTERNAL_DIGEST_MISMATCH", "verified": False}
    return {"status": "VERIFIED", "verified": True, "durability": "LOCAL_WRITTEN",
            "declared_durability": pin.durability, "size_bytes": pin.st_size, "sha256": pin.sha256}


@dataclass(frozen=True, slots=True)
class CheckpointFile:
    path: str
    artifact: d.ArtifactRef
    size_bytes: int


@dataclass(frozen=True, slots=True)
class CheckpointManifest(d.FrozenDTO):
    invocation_key: str
    attempt_id: str
    step: int
    files: tuple[CheckpointFile, ...]
    previous: d.ArtifactRef | None
    metadata: d.JSONMap


def _safe_path(path: str) -> bool:
    posix, windows = PurePosixPath(path), PureWindowsPath(path)
    return (
        bool(posix.parts) and not posix.is_absolute() and not windows.drive and "\\" not in path
        and path == posix.as_posix() and not any(part in {"..", ".git"} for part in posix.parts)
        and "\x00" not in path
    )


def _put(artifacts: ArtifactStore, data: bytes, access: d.AccessContext, media_type: str) -> d.ArtifactRef:
    digest = sha256(data).hexdigest()
    receipt = artifacts.put(d.BlobPut(media_type, len(data), digest), (data,), access)
    if receipt.ref.sha256 != digest or receipt.size_bytes != len(data) or not receipt.verified:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Checkpoint artifact write was not verified")
    return receipt.ref


class CheckpointHistory:
    def __init__(
        self, authority: AuthorityStore, artifacts: ArtifactStore, *,
        verify_durability: Callable[[ExternalArtifactPin, str, d.AccessContext], bool] | None = None,
    ) -> None:
        self._authority, self._artifacts = authority, artifacts
        self._verify_durability = verify_durability

    verify_external = staticmethod(verify_external)

    def register_external(
        self, access: d.AccessContext, action: d.ActionKey, invocation_key: str,
        fence: d.ExecutionFence, step: int, path: str | os.PathLike[str], *,
        durability: str = "LOCAL_WRITTEN", proof_ref: str | None = None,
    ) -> d.CommandReceipt:
        """Register a fenced external pin. Higher durability requires an independent verifier."""
        if access.role != "owner" and "compute:observe" not in access.capabilities:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Runner authority is required")
        if not action.action_id or not invocation_key or type(step) is not int or step < 0:
            raise ValueError("Invalid external checkpoint identity")
        if durability not in DURABILITY_LEVELS:
            raise ValueError("Unknown durability level")
        if durability != "LOCAL_WRITTEN" and (
            not isinstance(proof_ref, str) or not proof_ref.strip() or self._verify_durability is None
        ):
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Independent durability evidence is required")
        raw_path = Path(path)
        if ".." in raw_path.parts:
            raise ValueError("External artifact paths cannot contain parent traversal")
        absolute = str(raw_path.absolute())
        key = d.CommandKey(
            access.principal_id,
            d.content_digest((access.namespace_id, "external-checkpoint", invocation_key)),
            action.action_id,
        )
        digest = d.content_digest((access.session_id, invocation_key, fence, step, absolute, durability, proof_ref))
        scope = d.LockScope(access.namespace_id, ("namespace",))

        def replay(view: AuthorityView, now: d.AuthorityTime) -> d.CommitPlan:
            del now
            previous = view.get_receipt(key)
            if previous is None:
                return d.CommitPlan()
            if previous.request_digest != digest:
                raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "External checkpoint request changed")
            return d.CommitPlan(previous, replayed=True)

        previous = self._authority.transact(scope, replay).receipt
        if previous is not None:
            return previous
        pin = register_external(absolute, durability=durability)
        if durability != "LOCAL_WRITTEN" and (
            self._verify_durability is None or self._verify_durability(pin, proof_ref, access) is not True
        ):
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Durability evidence was not verified")

        def apply(view: AuthorityView, now: d.AuthorityTime) -> d.CommitPlan:
            prior = replay(view, now)
            if prior.receipt is not None:
                return prior
            snapshot = view.get_snapshot(d.AuthorityQuery(access.namespace_id))
            stage = next((row for row in snapshot.stages if row.invocation_key == invocation_key), None)
            if stage is None or stage.state != d.StageState.RUNNING or snapshot.reconciliation_required:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "A current running stage is required")
            require_execution_fence(stage.execution_fence, fence, now.store_incarnation_id)
            attempt = next((row for row in snapshot.attempts if row.attempt_id == stage.attempt_id), None)
            if attempt is None:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Unknown checkpoint attempt")
            previous_step = stage.external_checkpoint.get("step", -1)
            if type(previous_step) is not int:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Invalid external checkpoint history")
            if stage.checkpoint_ref:
                manifest = self._read(d.ArtifactRef(stage.checkpoint_ref), access)
                if (manifest.invocation_key, manifest.attempt_id) != (invocation_key, stage.attempt_id):
                    raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Checkpoint belongs to another execution")
                previous_step = max(previous_step, manifest.step)
            if step <= previous_step:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Checkpoint step must advance")
            external = {
                "step": step, "external_pin": d.to_wire(pin), "proof_ref": proof_ref,
                "ref": "external:" + pin.sha256, "latest": True,
            }
            saved = replace(stage, external_checkpoint=external)
            payload = {"attempt_id": stage.attempt_id, "invocation_key": invocation_key, **external}
            event = d.AuthorityEvent(
                "external-checkpoint:" + d.content_digest(key), access.namespace_id,
                "stage.external_checkpoint_registered", access.principal_id, payload,
                study_id=attempt.study_id, protocol_rev=attempt.protocol_rev, created_at_utc=now.now,
            )
            return d.CommitPlan(
                d.CommandReceipt(key, digest, payload), (event,), d.AuthorityChanges(stages=(saved,)),
            )

        committed = self._authority.transact(scope, apply)
        if committed.receipt is None:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "External pin was not committed")
        return committed.receipt

    def _read(self, ref: d.ArtifactRef, access: d.AccessContext) -> CheckpointManifest:
        with self._artifacts.open(ref, None, access) as stream:
            data = stream.read()
        if sha256(data).hexdigest() != ref.sha256:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Checkpoint manifest digest failed verification")
        row = json.loads(data)
        return CheckpointManifest(
            row["invocation_key"], row["attempt_id"], row["step"],
            tuple(CheckpointFile(item["path"], d.ArtifactRef(**item["artifact"]), item["size_bytes"])
                  for item in row["files"]),
            d.ArtifactRef(**row["previous"]) if row["previous"] else None, row["metadata"],
        )

    def register(
        self, access: d.AccessContext, action: d.ActionKey, invocation_key: str, fence: d.ExecutionFence,
        step: int, files: Mapping[str, bytes], *, metadata: d.JSONMap | None = None,
    ) -> d.CommandReceipt:
        """Register bytes from a completed cooperative save against the current running stage."""
        if access.role != "owner" and "compute:observe" not in access.capabilities:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Checkpoint registration requires runner authority")
        if not action.action_id or not invocation_key or type(step) is not int or step < 0 or not files:
            raise ValueError("Checkpoint requires a stage invocation, action, step, and files")
        if any(not _safe_path(path) or not isinstance(blob, bytes) for path, blob in files.items()):
            raise ValueError("Checkpoint files require safe relative paths and complete byte content")
        metadata = {} if metadata is None else metadata
        rows = tuple(sorted(files.items()))
        requested_files = tuple(CheckpointFile(path, d.ArtifactRef(sha256(blob).hexdigest()), len(blob))
                                for path, blob in rows)
        key = d.CommandKey(access.principal_id, d.content_digest((access.namespace_id, "checkpoint", invocation_key)),
                           action.action_id)
        digest = d.content_digest((access.session_id, invocation_key, fence, step, requested_files, metadata))
        stored = tuple(CheckpointFile(path, _put(self._artifacts, blob, access, "application/octet-stream"), len(blob))
                       for path, blob in rows)

        def apply(view: AuthorityView, now: d.AuthorityTime) -> d.CommitPlan:
            previous_receipt = view.get_receipt(key)
            if previous_receipt is not None:
                if previous_receipt.request_digest != digest:
                    raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Checkpoint action payload changed")
                return d.CommitPlan(previous_receipt, replayed=True)
            snapshot = view.get_snapshot(d.AuthorityQuery(access.namespace_id))
            stage = next((stage for stage in snapshot.stages if stage.invocation_key == invocation_key), None)
            if stage is None or stage.state != d.StageState.RUNNING or snapshot.reconciliation_required:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Checkpoint requires a current running stage")
            require_execution_fence(stage.execution_fence, fence, now.store_incarnation_id)
            attempt = next((attempt for attempt in snapshot.attempts if attempt.attempt_id == stage.attempt_id), None)
            if attempt is None:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Stage attempt could not be resolved")
            parent = d.ArtifactRef(stage.checkpoint_ref) if stage.checkpoint_ref else None
            if parent:
                last = self._read(parent, access)
                if (last.invocation_key, last.attempt_id) != (invocation_key, attempt.attempt_id):
                    raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Checkpoint belongs to another execution")
                if step <= last.step:
                    raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Checkpoint step must advance")
            if stage.external_checkpoint and step <= stage.external_checkpoint.get("step", -1):
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Checkpoint step must advance")
            manifest = CheckpointManifest(invocation_key, attempt.attempt_id, step, stored, parent, metadata)
            ref = _put(self._artifacts, d.canonical_json(manifest), access, "application/json")
            external = {**stage.external_checkpoint, "latest": False} if stage.external_checkpoint else {}
            saved = replace(stage, checkpoint_ref=ref.sha256, external_checkpoint=external)
            event = d.AuthorityEvent(
                "checkpoint:" + d.content_digest(key), access.namespace_id, "stage.checkpoint_registered",
                access.principal_id, {"invocation_key": invocation_key, "step": step, "checkpoint_ref": ref.sha256},
                study_id=attempt.study_id, protocol_rev=attempt.protocol_rev, created_at_utc=now.now,
            )
            receipt = d.CommandReceipt(key, digest, {"checkpoint_ref": ref.sha256, "step": step})
            return d.CommitPlan(receipt, (event,), d.AuthorityChanges(stages=(saved,)))

        receipt = self._authority.transact(d.LockScope(access.namespace_id, ("namespace",)), apply).receipt
        if receipt is None:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Checkpoint commit did not return a receipt")
        return receipt

    def history(
        self, access: d.AccessContext, ref: d.ArtifactRef, *, limit: int = 100,
    ) -> tuple[CheckpointManifest, ...]:
        """Read at most limit manifests newest first; previous is the continuation."""
        if type(limit) is not int or limit < 1:
            raise ValueError("Checkpoint history limit must be positive")
        rows: list[CheckpointManifest] = []
        current: d.ArtifactRef | None = ref
        while current is not None and len(rows) < limit:
            manifest = self._read(current, access)
            if rows and (manifest.invocation_key != rows[-1].invocation_key
                         or manifest.attempt_id != rows[-1].attempt_id or manifest.step >= rows[-1].step):
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Checkpoint history is inconsistent")
            rows.append(manifest)
            current = manifest.previous
        return tuple(rows)

    def restore(self, access: d.AccessContext, ref: d.ArtifactRef) -> dict[str, bytes]:
        """Return all bytes only after the manifest and every checkpoint file verify."""
        manifest = self._read(ref, access)
        files = {}
        for entry in manifest.files:
            if not _safe_path(entry.path) or entry.path in files:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Checkpoint manifest contains an invalid path")
            with self._artifacts.open(entry.artifact, None, access) as stream:
                data = stream.read()
            if len(data) != entry.size_bytes or sha256(data).hexdigest() != entry.artifact.sha256:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Checkpoint file digest failed verification")
            files[entry.path] = data
        return files
