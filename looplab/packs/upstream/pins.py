"""Durable artifact pinning and object-store release verification."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import closing
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil

from looplab.adapters.sqlite import connect as connect_journal, retry_sqlite_busy
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.workspace import directory_fd

from .fullstate import VerifiedCheckpointReceipt, can_prune_local_checkpoint, verify_checkpoint

_OBJECT_URI_PREFIXES = ("s3://", "gs://", "az://", "oci://")


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and not (set(value) - set("0123456789abcdef"))


def sha256_manifest(files: Mapping[str, Path]) -> dict[str, dict[str, int | str]]:
    """Build a deterministic SHA-256 and byte-size manifest of regular files."""
    if not files:
        raise ValueError("An archive requires files")
    entries: dict[str, dict[str, int | str]] = {}
    for name, file in sorted(files.items()):
        alias = Path(name)
        if alias.is_absolute() or ".." in alias.parts or not alias.parts or not file.is_file() or file.is_symlink():
            raise ValueError("Archive entries must name regular files and have relative paths")
        with file.open("rb") as stream:
            digest, size = file_digest(stream, "sha256").hexdigest(), stream.tell()
        entries[name] = {"sha256": digest, "size": size}
    return entries


def verify_object_store_release(
    actor: d.AccessContext, destination: str, manifest: Mapping[str, Mapping[str, object]], *,
    approval_digest: str, readback: Callable[[str, str], Mapping[str, object]],
) -> dict[str, str]:
    """Verify owner-approved object-store upload readback against a frozen SHA-256 manifest."""
    if (
        actor.role != "owner" or not actor.session_id or not manifest
        or not any(destination.startswith(prefix) for prefix in _OBJECT_URI_PREFIXES)
        or approval_digest != d.content_digest((actor.namespace_id, destination, manifest))
    ):
        raise ValueError("Object-store disposition requires the exact owner-approved destination and manifest")
    versions: dict[str, str] = {}
    for name, expected in manifest.items():
        remote = readback(destination, name)
        version = remote.get("version")
        if (
            not isinstance(version, str) or not version
            or remote.get("sha256") != expected["sha256"]
            or remote.get("size") != expected["size"]
        ):
            raise ValueError(f"Object-store readback differs for {name}")
        versions[name] = version
    return versions


class ArtifactPinRegistry:
    """Durable pin ledger preventing premature deletion of active baselines or unmirrored checkpoints."""

    def __init__(
        self, path: Path, *,
        confirm_storage: Callable[[VerifiedCheckpointReceipt], Mapping[str, object]] | None = None,
    ) -> None:
        self.confirm_storage = confirm_storage
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)

        def init_db() -> None:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("BEGIN IMMEDIATE")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS artifact_pins (
                        pin_id TEXT PRIMARY KEY, target_id TEXT NOT NULL, target_path TEXT,
                        holder TEXT NOT NULL, reason TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
                    )
                """)
                db.execute("COMMIT")

        retry_sqlite_busy(init_db)

    def pin(
        self, target_id: str, *, holder: str, reason: str, target_path: Path | None = None,
        pin_id: str | None = None,
    ) -> str:
        if not target_id or not holder or not reason:
            raise ValueError("Artifact pin requires target_id, holder, and reason")
        resolved_path = str(target_path.resolve()) if target_path is not None else None
        identity = pin_id or d.content_digest((target_id, holder, reason, resolved_path))

        def write_pin() -> None:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                prior = db.execute(
                    "SELECT target_id, target_path, holder, reason FROM artifact_pins WHERE pin_id=?",
                    (identity,),
                ).fetchone()
                if prior and prior != (target_id, resolved_path, holder, reason):
                    db.execute("ROLLBACK")
                    raise ValueError("Pin identity already binds another target")
                db.execute(
                    "INSERT INTO artifact_pins (pin_id, target_id, target_path, holder, reason, active) "
                    "VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT(pin_id) DO UPDATE SET active = 1",
                    (identity, target_id, resolved_path, holder, reason),
                )
                db.execute("COMMIT")

        retry_sqlite_busy(write_pin)
        return identity

    def unpin(self, pin_id: str) -> bool:
        def clear_pin() -> bool:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                changed = db.execute(
                    "UPDATE artifact_pins SET active=0 WHERE pin_id=? AND active=1 AND holder!='rotation'",
                    (pin_id,),
                ).rowcount == 1
                db.execute("COMMIT")
                return changed

        return retry_sqlite_busy(clear_pin)

    def active_pins(self, target_id: str | None = None) -> tuple[dict[str, object], ...]:
        def read_pins() -> list[tuple[object, ...]]:
            with closing(connect_journal(self.path)) as db:
                if target_id is None:
                    return db.execute(
                        "SELECT pin_id, target_id, target_path, holder, reason FROM artifact_pins WHERE active = 1",
                    ).fetchall()
                return db.execute(
                    "SELECT pin_id, target_id, target_path, holder, reason FROM artifact_pins "
                    "WHERE active = 1 AND target_id = ?",
                    (target_id,),
                ).fetchall()

        rows = retry_sqlite_busy(read_pins)
        return tuple(
            {"pin_id": row[0], "target_id": row[1], "target_path": row[2], "holder": row[3], "reason": row[4]}
            for row in rows
        )

    def pin_checkpoint(self, local: VerifiedCheckpointReceipt) -> str:
        if not local.valid():
            raise ValueError("Invalid local checkpoint receipt")
        return self.pin(
            local.sha256, holder="rotation", reason="awaiting verified mirror", target_path=Path(local.path),
        )

    def preserve_stop(
        self, receipt: VerifiedCheckpointReceipt, *, step: int, destination: Path, holder: str,
    ) -> str:
        """Preserve a stopped training state via hardlink and pin it against trainer rotation."""
        path = Path(receipt.path)
        stop = json.loads((path.parent / "STOPPED_AFTER_STEP.json").read_bytes())
        if (
            receipt.global_step != step or stop.get("stopped_at_step") != step
            or stop.get("fullstate_ckpt") != str(path) or not path.is_absolute()
            or stop.get("config_fingerprint") != receipt.config_fingerprint
            or stop.get("plan_contract_fp") != receipt.plan_contract_fp
            or not verify_checkpoint(path, receipt)
        ):
            raise ValueError("Unverified stop checkpoint")
        if not holder or destination.is_symlink() or destination.absolute() == path:
            raise ValueError("Choose a separate preservation path and holder")
        if not destination.exists():
            os.link(path, destination, follow_symlinks=False)
        if not destination.samefile(path) or destination.is_symlink():
            raise ValueError("Preservation path belongs to another checkpoint")
        return self.pin(receipt.sha256, target_path=destination, holder=holder, reason=f"resume step {step}")

    def mirror_checkpoint(
        self, local: VerifiedCheckpointReceipt,
        publish: Callable[[VerifiedCheckpointReceipt], VerifiedCheckpointReceipt],
    ) -> VerifiedCheckpointReceipt:
        """Hold local bytes pinned until durable mirror publication and readback succeed."""
        pin = self.pin_checkpoint(local)
        path = Path(local.path)
        if not verify_checkpoint(path, local):
            raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Invalid local checkpoint")
        durable = publish(local)
        self._verify_mirror(local, durable)

        def release_rotation() -> None:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE artifact_pins SET active=0 WHERE pin_id=? AND holder='rotation'", (pin,))
                db.execute("COMMIT")

        retry_sqlite_busy(release_rotation)
        return durable

    def _verify_mirror(
        self, local: VerifiedCheckpointReceipt, durable: VerifiedCheckpointReceipt | None, *, is_final: bool = False,
    ) -> None:
        proof = self.confirm_storage(durable) if self.confirm_storage and durable else None
        allowed, reason = can_prune_local_checkpoint(local, durable, is_final=is_final, storage_confirmation=proof)
        if not allowed or durable is None:
            raise ProtocolError(ErrorCode.RESOURCE_BUSY, reason)
        path, mirror = Path(local.path), Path(durable.path)
        if path.samefile(mirror) or not verify_checkpoint(mirror, durable) or not verify_checkpoint(path, local):
            raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Checkpoint readback mismatch")

    def prune_checkpoint(
        self, local: VerifiedCheckpointReceipt, durable: VerifiedCheckpointReceipt | None, *, is_final: bool = False,
    ) -> bool:
        pin = self.pin_checkpoint(local)
        self._verify_mirror(local, durable, is_final=is_final)
        return self._cleanup(local.sha256, Path(local.path), pin)

    def cleanup_target(self, target_id: str, path: Path) -> bool:
        return self._cleanup(target_id, path, None)

    def prune_unpinned_checkpoints(
        self, output_dir: Path, *, run_name: str, arm_name: str = "", suffix: str = "fullstate.pt",
    ) -> list[dict[str, int | str]]:
        """Discard only unpinned, single-link checkpoint files matching `<run_name>_(stepN|final)_<suffix>`."""
        out = Path(output_dir)
        removed: list[dict[str, int | str]] = []
        pattern = re.compile(re.escape(run_name) + r"_(step[0-9]+|final)_" + re.escape(suffix) + r"\Z")

        def run_prune() -> list[dict[str, int | str]]:
            with directory_fd(out) as parent, closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    held = db.execute("SELECT target_id, target_path FROM artifact_pins WHERE active=1").fetchall()
                    pinned_digests = {target for target, _ in held if _is_sha256(target)}
                    candidates = []
                    for path in sorted(out.glob(f"*{suffix}")):
                        if not pattern.fullmatch(path.name):
                            continue
                        info = path.lstat()
                        if path.is_symlink() or not path.is_file() or info.st_nlink != 1:
                            raise ValueError("Shared or unsafe checkpoint")
                        resolved = path.resolve()
                        for target, name in held:
                            pinned_path = Path(name).resolve() if name else None
                            if (
                                (pinned_path and (
                                    resolved.is_relative_to(pinned_path) or pinned_path.is_relative_to(resolved)
                                    or path.is_relative_to(name) or Path(name).is_relative_to(path)
                                ))
                                or target in (str(path), str(resolved), path.name, run_name, arm_name)
                            ):
                                raise ValueError("Pinned checkpoint")
                        if pinned_digests:
                            with path.open("rb") as stream:
                                file_sha = file_digest(stream, "sha256").hexdigest()
                            if file_sha in pinned_digests:
                                raise ValueError("Pinned checkpoint digest")
                        candidates.append((path.name, info))
                    for name, info in candidates:
                        now = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        if not os.path.samestat(info, now) or now.st_ctime_ns != info.st_ctime_ns:
                            raise ValueError("Checkpoint changed during verification")
                        os.unlink(name, dir_fd=parent)
                        removed.append({"name": name, "bytes": info.st_size})
                    db.execute("COMMIT")
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
            return removed

        return retry_sqlite_busy(run_prune)

    def _cleanup(self, target_id: str, path: Path, rotation_pin: str | None) -> bool:
        if path.is_symlink():
            raise ValueError("Refusing to clean a symlink")
        resolved = path.resolve()

        def run_cleanup() -> bool:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    if rotation_pin:
                        db.execute(
                            "UPDATE artifact_pins SET active=0 WHERE pin_id=? AND holder='rotation'",
                            (rotation_pin,),
                        )
                    for target, name in db.execute("SELECT target_id, target_path FROM artifact_pins WHERE active=1"):
                        if target == target_id or (
                            name and (resolved.is_relative_to(name) or Path(name).is_relative_to(resolved))
                        ):
                            raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Cleanup refused: target is pinned")
                    if not resolved.exists():
                        db.execute("COMMIT")
                        return False
                    if rotation_pin is None and (
                        resolved.name.endswith("fullstate.pt")
                        or (resolved.is_dir() and any(resolved.rglob("*fullstate.pt")))
                    ):
                        raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Fullstate cleanup requires a verified mirror")
                    if resolved.is_dir():
                        shutil.rmtree(resolved)
                    else:
                        resolved.unlink()
                    db.execute("COMMIT")
                    return True
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise

        return retry_sqlite_busy(run_cleanup)
