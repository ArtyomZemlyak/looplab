"""Version-fenced local Markdown report publisher implementing the Publisher port."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re

from looplab.adapters.artifacts.local_cas import atomic_file
from looplab.core.ports import ArtifactStore
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


class MarkdownReportPublisher:
    """Atomic, version-fenced local filesystem publisher with SHA-256 readback."""

    def __init__(
        self, root: str | Path, artifacts: ArtifactStore, access: d.AccessContext,
        *, connector_id: str = "markdown",
    ) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.artifacts = artifacts
        self.access = access
        self.connector_id = connector_id

    def _paths(self, remote_id: str) -> tuple[Path, Path]:
        safe = _SAFE_NAME.sub("_", remote_id).strip("._") or "report"
        return self.root / f"{safe}.md", self.root / f".{safe}.meta.json"

    def _meta(self, meta_path: Path) -> dict[str, object] | None:
        if not meta_path.is_file():
            return None
        return json.loads(meta_path.read_text(encoding="utf-8"))

    def publish(self, plan: d.ApprovedPublication, key: d.ActionKey) -> d.PublicationReceipt:
        """Write an approved Markdown publication atomically with base-version fencing."""
        if not plan.approval_ref:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Publication requires approval")
        if plan.target.namespace_id != self.access.namespace_id:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Publication target belongs to another namespace")
        md_path, meta_path = self._paths(plan.target.remote_id)
        existing = self._meta(meta_path)
        if existing is not None and existing.get("action_id") == key.action_id:
            return d.PublicationReceipt(plan.target, str(existing["version"]), str(existing["digest"]))
        current_version = str(existing["version"]) if existing is not None else None
        if plan.base_version != current_version:
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Markdown destination version differs from base")
        with self.artifacts.open(plan.content_ref, None, self.access) as stream:
            raw = stream.read()
        digest = sha256(raw).hexdigest()
        if digest != plan.content_ref.sha256:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Publication content failed SHA-256 verification")
        next_version = str((int(current_version) + 1) if current_version is not None else 1)
        atomic_file(md_path, (raw,))
        meta = {
            "remote_id": plan.target.remote_id,
            "version": next_version,
            "digest": digest,
            "action_id": key.action_id,
            "approval_ref": plan.approval_ref,
        }
        atomic_file(meta_path, (d.canonical_json(meta),))
        return d.PublicationReceipt(plan.target, next_version, digest)

    def readback(self, target: d.PublicationTarget) -> d.ReadbackReceipt:
        """Read back the published Markdown file and verify its SHA-256 against stored metadata."""
        if target.namespace_id != self.access.namespace_id:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Readback target belongs to another namespace")
        md_path, meta_path = self._paths(target.remote_id)
        meta = self._meta(meta_path)
        if meta is None or not md_path.is_file():
            return d.ReadbackReceipt(target, "", "", False)
        actual_digest = sha256(md_path.read_bytes()).hexdigest()
        verified = actual_digest == meta.get("digest")
        return d.ReadbackReceipt(target, str(meta["version"]), actual_digest, verified)


__all__ = ["MarkdownReportPublisher"]
