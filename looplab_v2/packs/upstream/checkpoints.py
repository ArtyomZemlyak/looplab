"""Cooperative, fenced checkpoint registration with immutable CAS history."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from pathlib import PurePosixPath, PureWindowsPath

from looplab_v2.core.leases import require_execution_fence
from looplab_v2.core.ports import ArtifactStore, AuthorityStore, AuthorityView
from looplab_v2.protocol import dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError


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
    def __init__(self, authority: AuthorityStore, artifacts: ArtifactStore) -> None:
        self._authority, self._artifacts = authority, artifacts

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
            manifest = CheckpointManifest(invocation_key, attempt.attempt_id, step, stored, parent, metadata)
            ref = _put(self._artifacts, d.canonical_json(manifest), access, "application/json")
            saved = replace(stage, checkpoint_ref=ref.sha256)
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
