"""Native HTTP remote worker daemon, remote compute backend, and multi-host composite backend."""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from math import isfinite
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import socket
import tarfile
import tempfile
from threading import Lock, RLock, Thread
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlparse
import urllib.request
from uuid import uuid4

from looplab.protocol.dto import (
    ArtifactRef, BoundaryRef, CancelReceipt, ComputeCapabilities, ExecutionFence, ExecutionGrant,
    ExecutionLookup, ExecutionObservation, ExecutionRef, JSONMap, LaunchReceipt, PoolRef,
    ReleaseProof, ReservationRef, ResourceSpec, StageSpec, StageState, canonical_json, content_digest,
)
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.protocol.scratch import resolve_scratch_dir, scratch_tempdir

from .accelerators import (
    AcceleratorVendor, CPUProvider, GPUTelemetry, InventoryProvider, LocalInventoryProvider, normalize_vendor,
)
from .allocator import GangResourceAllocator, _requirements
from .local_process import (
    LocalProcessBackend, ProcessTelemetry, _check_grant, _read, _sanitize_prepared_environment, _unknown, _write,
)

_LOG = logging.getLogger(__name__)

_DIGEST_RE = re.compile(r"^[a-f0-9]{64}\Z")
_HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

MAX_INPUT_FILES_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_SYNC_BYTES = 16 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024 * 1024
MAX_PROGRESS_BYTES = 64 * 1024

_STANDARD_RESULT_FILES = ("metrics.json", "score.json", "FIT_COMPLETE.json", "stage_complete.json")
_IGNORED_SNAPSHOT_PARTS = frozenset({".git", "__pycache__"})


def _build_no_proxy_opener() -> urllib.request.OpenerDirector:
    """Return a urllib opener that strictly bypasses http_proxy / https_proxy env vars."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def load_worker_token(
    *, token: str | None = None, token_file: str | Path | None = None, env_fallback: bool = True,
) -> str:
    """Resolve a non-empty Bearer token from explicit argument, file, or environment."""
    resolved = ""
    if token is not None and token.strip():
        resolved = token.strip()
    elif token_file is not None:
        path = Path(token_file)
        if not path.is_file():
            raise ValueError(f"Worker token file does not exist: {path}")
        resolved = path.read_text(encoding="utf-8").strip()
    elif env_fallback:
        resolved = (
            os.environ.get("LOOPLAB_REMOTE_WORKER_TOKEN", "").strip()
            or os.environ.get("LOOPLAB_WORKER_TOKEN", "").strip()
        )
    if not resolved:
        raise ValueError("Worker requires a non-empty Bearer token (--token-file or LOOPLAB_WORKER_TOKEN)")
    return resolved


def validate_host_id(host_id: str) -> str:
    """Validate and return a clean worker host identifier."""
    cleaned = str(host_id or "").strip()
    if not cleaned or not _HOST_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid host_id {host_id!r}; expected [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}")
    return cleaned


def _validate_digest(digest: str) -> str:
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise ValueError("Snapshot digest must be a 64-character lowercase hex string")
    return digest


def _safe_relpath(raw: str) -> PurePosixPath:
    if not isinstance(raw, str) or not raw or "\0" in raw or "\\" in raw:
        raise ValueError(f"Invalid relative path: {raw!r}")
    normalized = raw.lstrip("./") if raw in {".", "./"} else raw
    if raw in {".", "./"}:
        return PurePosixPath(".")
    rel = PurePosixPath(normalized)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Path traversal rejected: {raw!r}")
    return rel


def _contained_target(root: Path, rel_str: str) -> Path:
    rel = _safe_relpath(rel_str)
    root_resolved = root.resolve()
    target = (root_resolved / rel.as_posix()).resolve() if rel != PurePosixPath(".") else root_resolved
    if target != root_resolved and not target.is_relative_to(root_resolved):
        raise ValueError(f"Target escapes root directory: {rel_str!r}")
    return target


def _ensure_no_symlink_escape(dest_resolved: Path, rel_posix: PurePosixPath) -> Path:
    """Verify no existing intermediate directory component is a symlink escaping dest_resolved."""
    cur = dest_resolved
    for part in rel_posix.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            resolved_dir = cur.resolve()
            if resolved_dir != dest_resolved and not resolved_dir.is_relative_to(dest_resolved):
                raise ValueError(f"Intermediate symlink escapes extraction root: {rel_posix.as_posix()!r}")
    parent_resolved = cur.resolve()
    if parent_resolved != dest_resolved and not parent_resolved.is_relative_to(dest_resolved):
        raise ValueError(f"Parent path escapes extraction root: {rel_posix.as_posix()!r}")
    target = dest_resolved / rel_posix.as_posix()
    if target.is_symlink():
        target_res = target.resolve()
        if target_res != dest_resolved and not target_res.is_relative_to(dest_resolved):
            raise ValueError(f"Target symlink escapes extraction root: {rel_posix.as_posix()!r}")
    return target


def _safe_extract_tar(
    archive_path: Path, dest_dir: Path, *, max_extracted_bytes: int = MAX_SNAPSHOT_BYTES,
) -> int:
    """Safely extract a tar or tar.gz archive into dest_dir, rejecting traversal, symlink chains, and bombs."""
    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    extracted = 0
    total_bytes = 0
    with tarfile.open(archive_path, mode="r:*") as tf:
        members = tf.getmembers()
        for member in members:
            name = member.name
            if not name or name in {".", "./"}:
                continue
            if "\0" in name or "\\" in name:
                raise ValueError(f"Unsafe tar member name: {name!r}")
            posix = PurePosixPath(name)
            if posix.is_absolute() or ".." in posix.parts:
                raise ValueError(f"Path traversal in tar archive: {name!r}")
            if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                raise ValueError(f"Special device member rejected: {name!r}")
            if not (member.isdir() or member.isreg() or member.issym() or member.islnk()):
                raise ValueError(f"Unsupported tar member type rejected: {name!r}")
            if member.isreg() and member.size > max_extracted_bytes:
                raise ValueError(f"Tar member {name!r} exceeds maximum extracted size ({max_extracted_bytes} bytes)")
            target_path = (dest_resolved / posix.as_posix()).resolve()
            if target_path != dest_resolved and not target_path.is_relative_to(dest_resolved):
                raise ValueError(f"Resolved tar member escapes target directory: {name!r}")
            if member.issym():
                link_target = member.linkname
                if not link_target or "\0" in link_target or "\\" in link_target:
                    raise ValueError(f"Unsafe symlink target in tar archive: {link_target!r}")
                if PurePosixPath(link_target).is_absolute():
                    raise ValueError(f"Absolute symlink rejected in tar archive: {link_target!r}")
                resolved_link = (target_path.parent / link_target).resolve()
                if resolved_link != dest_resolved and not resolved_link.is_relative_to(dest_resolved):
                    raise ValueError(f"Symlink escapes extraction root: {name!r} -> {link_target!r}")
            elif member.islnk():
                link_posix = PurePosixPath(member.linkname)
                if link_posix.is_absolute() or ".." in link_posix.parts:
                    raise ValueError(f"Unsafe hardlink target in tar archive: {member.linkname!r}")
                resolved_hard = (dest_resolved / link_posix.as_posix()).resolve()
                if resolved_hard != dest_resolved and not resolved_hard.is_relative_to(dest_resolved):
                    raise ValueError(f"Hardlink escapes extraction root: {name!r} -> {member.linkname!r}")
        for member in members:
            name = member.name
            if not name or name in {".", "./"}:
                continue
            posix = PurePosixPath(name)
            target_path = _ensure_no_symlink_escape(dest_resolved, posix)
            if member.isdir():
                if target_path.is_symlink():
                    raise ValueError(f"Cannot overwrite symlink with directory: {name!r}")
                target_path.mkdir(parents=True, exist_ok=True)
            elif member.isreg():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                resolved_target = target_path.resolve()
                if resolved_target != dest_resolved and not resolved_target.is_relative_to(dest_resolved):
                    raise ValueError(f"Resolved regular file target escapes root: {name!r}")
                if target_path.is_symlink():
                    target_path.unlink()
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, target_path.open("wb") as dst:
                    while True:
                        chunk = src.read(262144)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_extracted_bytes:
                            raise ValueError(
                                f"Extracted archive exceeds {max_extracted_bytes} byte decompression limit"
                            )
                        dst.write(chunk)
                mode = 0o755 if (member.mode & 0o111) else 0o644
                with suppress(OSError):
                    target_path.chmod(mode)
                extracted += 1
            elif member.issym():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                parent_real = target_path.parent.resolve()
                resolved_sym = (parent_real / member.linkname).resolve()
                if resolved_sym != dest_resolved and not resolved_sym.is_relative_to(dest_resolved):
                    raise ValueError(f"Multi-step symlink chain escapes extraction root: {name!r}")
                if target_path.exists() or target_path.is_symlink():
                    target_path.unlink()
                os.symlink(member.linkname, target_path)
                extracted += 1
            elif member.islnk():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                link_src = dest_resolved / PurePosixPath(member.linkname).as_posix()
                link_src_res = link_src.resolve()
                if link_src_res != dest_resolved and not link_src_res.is_relative_to(dest_resolved):
                    raise ValueError(f"Hardlink source escapes extraction root: {name!r}")
                if target_path.exists() or target_path.is_symlink():
                    target_path.unlink()
                os.link(link_src, target_path)
                extracted += 1
    # Final post-extraction sweep to reject any forward-referencing multi-hop symlink escape.
    for dirpath, dirnames, filenames in os.walk(dest_resolved, followlinks=False):
        base = Path(dirpath)
        for entry_name in (*dirnames, *filenames):
            candidate = base / entry_name
            if candidate.is_symlink():
                final_res = candidate.resolve()
                if final_res != dest_resolved and not final_res.is_relative_to(dest_resolved):
                    raise ValueError(f"Post-extract symlink chain escapes root: {entry_name!r}")
    return extracted


def _directory_snapshot_digest(root: Path) -> str:
    """Compute a deterministic content digest over all regular files in root."""
    root_resolved = root.resolve()
    entries: list[tuple[str, str, int]] = []
    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_SNAPSHOT_PARTS)
        base = Path(dirpath)
        for fname in sorted(filenames):
            fpath = base / fname
            rel = fpath.relative_to(root_resolved).as_posix()
            if fpath.is_symlink():
                if fpath.is_file():
                    resolved = fpath.resolve()
                    hasher = sha256()
                    with resolved.open("rb") as stream:
                        while chunk := stream.read(262144):
                            hasher.update(chunk)
                    exe = 1 if (resolved.stat().st_mode & 0o111) else 0
                    entries.append((rel, hasher.hexdigest(), exe))
                continue
            if not fpath.is_file():
                continue
            hasher = sha256()
            with fpath.open("rb") as stream:
                while chunk := stream.read(262144):
                    hasher.update(chunk)
            exe = 1 if (fpath.stat().st_mode & 0o111) else 0
            entries.append((rel, hasher.hexdigest(), exe))
    return content_digest(entries)


def _pack_directory_tar(root: Path, out_tar: Path) -> None:
    """Pack root into an uncompressed tar archive for low-latency local TCP transfer."""
    root_resolved = root.resolve()
    with tarfile.open(out_tar, mode="w") as tf:
        for dirpath, dirnames, filenames in os.walk(root_resolved):
            dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_SNAPSHOT_PARTS)
            base = Path(dirpath)
            for fname in sorted(filenames):
                fpath = base / fname
                rel = fpath.relative_to(root_resolved).as_posix()
                if fpath.is_symlink():
                    if not fpath.is_file():
                        continue
                    real = fpath.resolve()
                    info = tf.gettarinfo(str(real), arcname=rel)
                    with real.open("rb") as stream:
                        tf.addfile(info, stream)
                    continue
                if not fpath.is_file():
                    continue
                tf.add(str(fpath), arcname=rel, recursive=False)


def _normalize_worker_inventory(rows: Sequence[JSONMap], host_id: str) -> list[dict[str, Any]]:
    """Tag every inventory row with host_id and ensure globally unique resource IDs."""
    normalized: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        kind = str(item.get("kind", ""))
        orig_id = str(item.get("id", ""))
        item["node"] = host_id
        item["host_id"] = host_id
        if kind == "cpu":
            suffix = orig_id.rsplit(":", 1)[-1] if ":" in orig_id else orig_id
            item["id"] = f"cpu:{host_id}:{suffix}"
        elif kind == "accelerator":
            if not orig_id.startswith(f"{host_id}:"):
                item["id"] = f"{host_id}:{orig_id}"
            raw_group = str(item.get("group") or "local")
            if not raw_group.startswith(f"{host_id}:"):
                item["group"] = f"{host_id}:{raw_group}"
        elif kind == "ram":
            item["id"] = f"ram:{host_id}"
        else:
            if orig_id and not orig_id.startswith(f"{host_id}:"):
                item["id"] = f"{host_id}:{orig_id}"
        if isinstance(item.get("external_pids"), (list, tuple)):
            item["external_pids"] = [int(p) for p in item["external_pids"]]
        normalized.append(item)
    return normalized


def _decode_resource_spec(raw: Mapping[str, Any]) -> ResourceSpec:
    data = dict(raw)
    if "gpu_indices" in data and data["gpu_indices"] is not None:
        data["gpu_indices"] = tuple(int(x) for x in data["gpu_indices"])
    return ResourceSpec(**data)


def _decode_stage_spec(raw: Mapping[str, Any]) -> StageSpec:
    data = dict(raw)
    if "resources" in data and isinstance(data["resources"], Mapping):
        data["resources"] = _decode_resource_spec(data["resources"])
    if "argv" in data and data["argv"] is not None:
        data["argv"] = tuple(str(x) for x in data["argv"])
    if "needs" in data and data["needs"] is not None:
        data["needs"] = tuple(str(x) for x in data["needs"])
    if "source_ref" in data and isinstance(data["source_ref"], Mapping):
        data["source_ref"] = ArtifactRef(**data["source_ref"])
    return StageSpec(**data)


def _decode_grant(raw: Mapping[str, Any]) -> ExecutionGrant:
    return ExecutionGrant(
        invocation_key=str(raw["invocation_key"]),
        request_digest=str(raw["request_digest"]),
        fence=ExecutionFence(**raw["fence"]),
        reservation=ReservationRef(**raw["reservation"]),
        boundary=BoundaryRef(**raw["boundary"]),
        stage=_decode_stage_spec(raw["stage"]),
    )


def _decode_launch_receipt(raw: Mapping[str, Any]) -> LaunchReceipt:
    return LaunchReceipt(
        ref=ExecutionRef(**raw["ref"]),
        fence=ExecutionFence(**raw["fence"]),
        state=StageState(raw.get("state", StageState.STARTING)),
    )


def _decode_observation(raw: Mapping[str, Any]) -> ExecutionObservation:
    ref = ExecutionRef(**raw["ref"]) if raw.get("ref") else None
    proof_raw = raw.get("release_proof")
    proof = (
        ReleaseProof(
            invocation_key=str(proof_raw["invocation_key"]),
            fence=ExecutionFence(**proof_raw["fence"]),
            evidence_ref=str(proof_raw["evidence_ref"]),
            tree_terminated=bool(proof_raw.get("tree_terminated", False)),
            never_spawned=bool(proof_raw.get("never_spawned", False)),
        )
        if isinstance(proof_raw, Mapping)
        else None
    )
    return ExecutionObservation(
        invocation_key=str(raw["invocation_key"]),
        fence=ExecutionFence(**raw["fence"]),
        state=StageState(raw["state"]),
        ref=ref,
        exit_code=raw.get("exit_code"),
        output_manifest_ref=raw.get("output_manifest_ref"),
        release_proof=proof,
        elapsed_s=raw.get("elapsed_s"),
        progress=dict(raw.get("progress") or {}),
        timed_out=bool(raw.get("timed_out", False)),
    )


def _decode_cancel_receipt(raw: Mapping[str, Any]) -> CancelReceipt:
    return CancelReceipt(
        requested=bool(raw["requested"]),
        delivered=bool(raw.get("delivered", False)),
        termination_confirmed=bool(raw.get("termination_confirmed", False)),
        checkpoint=str(raw.get("checkpoint", "not_collected")),
        evidence_ref=raw.get("evidence_ref"),
    )


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".sync-")
    try:
        try:
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(data)
                stream.flush()
        finally:
            os.close(fd)
        if mode is not None:
            with suppress(OSError):
                os.chmod(tmp_name, mode)
        if path.exists() and not os.access(path, os.W_OK):
            with suppress(OSError):
                path.unlink()
        os.replace(tmp_name, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name)


def _collect_synced_files_with_errors(
    cwd: Path,
    outputs: Mapping[str, str],
    metrics_rel: str | None,
    *,
    max_file_bytes: int = MAX_OUTPUT_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_SYNC_BYTES,
) -> tuple[dict[str, str], dict[str, str]]:
    """Collect declared outputs <= max_file_bytes and report sync_errors for skipped outputs."""
    synced: dict[str, str] = {}
    sync_errors: dict[str, str] = {}
    total = 0
    cwd_resolved = cwd.resolve()

    def _add_file(file_path: Path, *, out_key: str | None = None) -> None:
        nonlocal total
        try:
            if file_path.is_symlink():
                if out_key is not None:
                    sync_errors[out_key] = f"symbolic link rejected on worker ({file_path.name})"
                return
            if not file_path.is_file():
                return
            resolved = file_path.resolve()
            if not resolved.is_relative_to(cwd_resolved):
                if out_key is not None:
                    sync_errors[out_key] = "resolved path escapes stage work directory"
                return
            rel = resolved.relative_to(cwd_resolved).as_posix()
            if rel in synced:
                return
            size = resolved.stat().st_size
            if size > max_file_bytes:
                if out_key is not None:
                    sync_errors[out_key] = (
                        f"file size {size} bytes exceeds worker inline sync limit ({max_file_bytes} bytes); "
                        "emit a looplab.output-receipt/v1 JSON instead"
                    )
                return
            if total + size > max_total_bytes:
                if out_key is not None:
                    sync_errors[out_key] = (
                        f"cumulative outputs ({total + size} bytes) exceed worker sync limit ({max_total_bytes} bytes)"
                    )
                return
            raw = resolved.read_bytes()
            if len(raw) > max_file_bytes or total + len(raw) > max_total_bytes:
                return
            synced[rel] = base64.b64encode(raw).decode("ascii")
            total += len(raw)
        except OSError as exc:
            if out_key is not None:
                sync_errors[out_key] = str(exc)
            return

    if metrics_rel:
        with suppress(ValueError):
            _add_file(_contained_target(cwd_resolved, metrics_rel))
    for std_name in _STANDARD_RESULT_FILES:
        _add_file(cwd_resolved / std_name)
    for out_name, rel_out in outputs.items():
        try:
            target = _contained_target(cwd_resolved, rel_out)
        except ValueError as exc:
            sync_errors[str(out_name)] = str(exc)
            continue
        if target.is_symlink():
            sync_errors[str(out_name)] = f"symbolic link rejected on worker ({rel_out})"
            continue
        if target.is_file():
            _add_file(target, out_key=str(out_name))
        elif target.is_dir():
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames.sort()
                base = Path(dirpath)
                for fname in sorted(filenames):
                    _add_file(base / fname, out_key=str(out_name))
    return synced, sync_errors


def _collect_synced_files(
    cwd: Path,
    outputs: Mapping[str, str],
    metrics_rel: str | None,
    *,
    max_file_bytes: int = MAX_OUTPUT_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_SYNC_BYTES,
) -> dict[str, str]:
    """Collect declared outputs and standard result/metrics JSON files <= max_file_bytes."""
    synced, _ = _collect_synced_files_with_errors(
        cwd, outputs, metrics_rel, max_file_bytes=max_file_bytes, max_total_bytes=max_total_bytes,
    )
    return synced


class WorkerHTTPApp:
    """Stateful remote worker application wrapping LocalProcessBackend and snapshot CAS."""

    def __init__(
        self,
        *,
        host_id: str,
        state_dir: str | Path,
        token: str,
        inventory_provider: InventoryProvider | None = None,
        term_grace_s: float = 3.0,
        max_snapshot_bytes: int = MAX_SNAPSHOT_BYTES,
        telemetry_sampler: GPUTelemetry | Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        disk_watch_paths: Sequence[str | Path] = (),
        min_root_free_gib: float = 15.0,
        min_shm_free_gib: float = 5.0,
        min_state_free_gib: float = 2.0,
        min_free_disk_gib: float | None = None,
        scratch_dir: str | Path | None = None,
    ) -> None:
        self.host_id = validate_host_id(host_id)
        if not isinstance(token, str) or not token.strip():
            raise ValueError("WorkerHTTPApp requires a non-empty Bearer token")
        self._token_bytes = token.strip().encode("utf-8")
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.cas_dir = self.state_dir / "cas"
        self.cas_dir.mkdir(parents=True, exist_ok=True)
        self.stage_work_dir = self.state_dir / "stage-work"
        self.stage_work_dir.mkdir(parents=True, exist_ok=True)
        self.processes_dir = self.state_dir / "processes"
        self.processes_dir.mkdir(parents=True, exist_ok=True)
        self.scratch_dir = resolve_scratch_dir(scratch_dir=scratch_dir, state_dir=self.state_dir)
        self.inventory_provider = (
            inventory_provider
            if inventory_provider is not None
            else LocalInventoryProvider(cpu=CPUProvider(node=self.host_id))
        )
        self.max_snapshot_bytes = int(max_snapshot_bytes)
        self.disk_watch_paths = tuple(str(Path(p)) for p in disk_watch_paths if str(p).strip())
        self.min_root_free_gib = float(min_root_free_gib)
        self.min_shm_free_gib = float(min_shm_free_gib)
        self.min_state_free_gib = float(min_state_free_gib)
        self.min_free_disk_gib = float(min_free_disk_gib) if min_free_disk_gib is not None else None
        self.backend = LocalProcessBackend(
            self.processes_dir,
            term_grace_s=term_grace_s,
            disk_health_provider=lambda: self._collect_disk_health()[3],
        )
        if isinstance(telemetry_sampler, GPUTelemetry):
            self._gpu_telemetry = telemetry_sampler
        elif callable(telemetry_sampler):
            self._gpu_telemetry = GPUTelemetry(ttl_s=5.0, sampler=telemetry_sampler)
        else:
            self._gpu_telemetry = GPUTelemetry(ttl_s=5.0)
        self._cas_lock = Lock()
        self._lifecycle_lock = RLock()
        self._inflight_stage_digests: dict[str, int] = {}
        self._inflight_cas_digests: dict[str, int] = {}
        self._launch_locks_guard = Lock()
        self._launch_locks: dict[str, Lock] = {}

    def _digest_lock(self, stage_digest: str) -> Lock:
        with self._launch_locks_guard:
            lock = self._launch_locks.get(stage_digest)
            if lock is None:
                if len(self._launch_locks) > 4096:
                    self._launch_locks = {
                        k: lk for k, lk in self._launch_locks.items() if lk.locked()
                    }
                lock = Lock()
                self._launch_locks[stage_digest] = lock
            return lock

    def _invocation_lock(self, invocation_key: str) -> Lock:
        return self._digest_lock(content_digest(invocation_key))

    def check_auth(self, auth_header: str | None) -> bool:
        """Verify strict Bearer token using constant-time comparison."""
        if not auth_header:
            return False
        parts = auth_header.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            return False
        provided = parts[1].strip().encode("utf-8")
        return compare_digest(self._token_bytes, provided)

    def _active_stage_count(self) -> int:
        count = 0
        for entry in self.processes_dir.glob("*.json"):
            if entry.name.startswith("."):
                continue
            with suppress(OSError, ValueError, TypeError):
                rec = _read(entry)
                if isinstance(rec, dict) and not rec.get("settled") and rec.get("ref"):
                    count += 1
        return count

    def _collect_disk_health(self) -> tuple[float, dict[str, float], dict[str, dict[str, Any]], dict[str, Any]]:
        named_targets: list[tuple[str, Path]] = [
            ("root", Path("/")),
            ("state_dir", self.state_dir),
        ]
        for opt_name, opt_path in (("shm", Path("/dev/shm")), ("tmp", Path("/tmp"))):
            if opt_path.exists():
                named_targets.append((opt_name, opt_path))
        disks: dict[str, dict[str, Any]] = {}
        by_path: dict[str, float] = {}
        for label, target in named_targets:
            with suppress(OSError):
                usage = shutil.disk_usage(target)
                st = os.stat(target)
                tot_gib = round(usage.total / (1024**3), 2)
                used_gib = round(usage.used / (1024**3), 2)
                free_gib = round(usage.free / (1024**3), 2)
                used_pct = round((usage.used / usage.total * 100.0) if usage.total > 0 else 0.0, 1)
                disks[label] = {
                    "path": str(target),
                    "total_gib": tot_gib,
                    "used_gib": used_gib,
                    "free_gib": free_gib,
                    "used_pct": used_pct,
                    "dev_id": int(st.st_dev),
                }
                by_path[str(target)] = free_gib
        for watch_raw in self.disk_watch_paths:
            w_path = Path(watch_raw)
            with suppress(OSError):
                if w_path.exists():
                    usage = shutil.disk_usage(w_path)
                    by_path[str(w_path)] = round(usage.free / (1024**3), 2)
        state_free = float(disks.get("state_dir", {}).get("free_gib", 0.0))
        root_free = disks.get("root", {}).get("free_gib")
        shm_free = disks.get("shm", {}).get("free_gib")
        root_low = bool(root_free is not None and float(root_free) < self.min_root_free_gib)
        shm_low = bool(shm_free is not None and float(shm_free) < self.min_shm_free_gib)
        state_low = bool(state_free < self.min_state_free_gib)
        reasons: list[str] = []
        if root_low:
            reasons.append(f"root '/' low: {root_free} GiB < {self.min_root_free_gib} GiB")
        if shm_low:
            reasons.append(f"shm '/dev/shm' low: {shm_free} GiB < {self.min_shm_free_gib} GiB")
        if state_low:
            reasons.append(f"state_dir low: {state_free} GiB < {self.min_state_free_gib} GiB")
        guard_blocked = bool(root_low or shm_low or state_low)
        if self.min_free_disk_gib is not None:
            for p_str, p_free in sorted(by_path.items()):
                if p_free < self.min_free_disk_gib:
                    guard_blocked = True
                    reasons.append(f"watched path {p_str!r} low: {p_free} GiB < {self.min_free_disk_gib} GiB")
        pressure: dict[str, Any] = {
            "root_low": root_low,
            "shm_low": shm_low,
            "state_low": state_low,
            "disk_pressure": guard_blocked,
            "admitting": not guard_blocked,
            "disk_pressure_warning": bool(root_low or shm_low or state_low or guard_blocked),
            "thresholds_gib": {
                "root": self.min_root_free_gib,
                "shm": self.min_shm_free_gib,
                "state_dir": self.min_state_free_gib,
                **({"min_free_disk_gib": self.min_free_disk_gib} if self.min_free_disk_gib is not None else {}),
            },
            "reasons": reasons,
        }
        return state_free, by_path, disks, pressure

    def _collect_gpu_telemetry(self, inventory: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        inv_by_id: dict[str, Mapping[str, Any]] = {}
        inv_by_raw_id: dict[str, Mapping[str, Any]] = {}
        for row in inventory:
            if row.get("kind") == "accelerator":
                full_id = str(row["id"])
                inv_by_id[full_id] = row
                raw_part = full_id.removeprefix(f"{self.host_id}:")
                inv_by_raw_id[raw_part] = row
        snap = self._gpu_telemetry.snapshot(refresh=True)
        raw_devs = snap.get("devices")
        if not isinstance(raw_devs, Sequence):
            return []
        out: list[dict[str, Any]] = []
        for item in raw_devs:
            if not isinstance(item, Mapping):
                continue
            raw_id = str(item.get("id") or "")
            norm_id = raw_id if raw_id.startswith(f"{self.host_id}:") else f"{self.host_id}:{raw_id}"
            inv_row = inv_by_id.get(norm_id) or inv_by_raw_id.get(raw_id) or {}
            sm = item.get("sm_util_pct", item.get("util_gpu_pct"))
            mem_pct = item.get("mem_util_pct", item.get("util_mem_pct"))
            used = item.get("vram_used_mib", item.get("mem_used_mib"))
            tot = item.get("vram_total_mib", item.get("mem_total_mib", inv_row.get("memory_mib")))
            entry: dict[str, Any] = {
                "id": norm_id,
                "host_id": self.host_id,
                "gpu_index": item.get("gpu_index", inv_row.get("gpu_index")),
                "uuid": item.get("uuid") or raw_id.split(":", 1)[-1],
                "model": item.get("model") or inv_row.get("model"),
                "sm_util_pct": sm,
                "util_gpu_pct": sm,
                "mem_util_pct": mem_pct,
                "util_mem_pct": mem_pct,
                "vram_used_mib": used,
                "mem_used_mib": used,
                "vram_total_mib": tot,
                "mem_total_mib": tot,
                "power_w": item.get("power_w"),
                "temperature_c": item.get("temperature_c"),
                "externally_busy": bool(inv_row.get("externally_busy", item.get("externally_busy", False))),
                "external_pids": list(inv_row.get("external_pids") or item.get("external_pids") or ()),
                "status": str(item.get("status") or "OK"),
                "age_s": item.get("age_s", 0.0),
            }
            out.append(entry)
        return out

    def handle_health(self) -> tuple[int, dict[str, Any]]:
        """Handle GET /worker/health."""
        from looplab import __version__ as ll_version

        raw_rows = self.inventory_provider.resources(PoolRef(self.host_id))
        inventory = _normalize_worker_inventory(raw_rows, self.host_id)
        disk_free_gib, by_path, disks, pressure = self._collect_disk_health()
        if not pressure.get("admitting", True):
            for row in inventory:
                if row.get("kind") == "cpu":
                    row["disk_pressure"] = True
                    row["admitting"] = False
        gpu_telemetry = self._collect_gpu_telemetry(inventory)
        return HTTPStatus.OK, {
            "ok": True,
            "host_id": self.host_id,
            "version": ll_version,
            "inventory": inventory,
            "gpu_telemetry": gpu_telemetry,
            "active_stages": self._active_stage_count(),
            "disk_free_gib": disk_free_gib,
            "disk_free_gib_by_path": by_path,
            "disks": disks,
            "pressure": pressure,
            "scratch_dir": str(self.scratch_dir),
        }

    def snapshot_exists(self, digest: str) -> bool:
        """Check whether a verified snapshot exists in the local CAS."""
        clean = _validate_digest(digest)
        return (self.cas_dir / clean).is_dir() and (self.cas_dir / f"{clean}.ready").is_file()

    def handle_snapshot_head(self, digest: str) -> tuple[int, dict[str, str]]:
        """Handle HEAD /worker/snapshots/{digest}."""
        try:
            exists = self.snapshot_exists(digest)
        except ValueError:
            return HTTPStatus.BAD_REQUEST, {}
        if exists:
            return HTTPStatus.OK, {"X-LoopLab-Snapshot-Cached": "true"}
        return HTTPStatus.NOT_FOUND, {}

    def handle_snapshot_upload(self, digest: str, tar_path: Path) -> tuple[int, dict[str, Any]]:
        """Validate, extract, and verify SHA-256 content digest of an uploaded tar/tar.gz snapshot into CAS."""
        try:
            clean = _validate_digest(digest)
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
        with self._cas_lock:
            if self.snapshot_exists(clean):
                return HTTPStatus.OK, {"ok": True, "digest": clean, "cached": True}
            _, _, disks, pressure = self._collect_disk_health()
            if pressure.get("disk_pressure") or pressure.get("admitting") is False:
                reasons = "; ".join(str(r) for r in (pressure.get("reasons") or ())) or "disk pressure threshold breached"
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "code": ErrorCode.RESOURCE_BUSY.value,
                    "error": f"Worker {self.host_id} refused snapshot upload due to disk pressure: {reasons}",
                    "disk_pressure": True,
                    "pressure": pressure,
                    "disks": disks,
                }
            target_dir = self.cas_dir / clean
            ready_marker = self.cas_dir / f"{clean}.ready"
            extract_dir = self.cas_dir / f".extract-{clean}-{uuid4().hex}"
            try:
                file_count = _safe_extract_tar(
                    tar_path, extract_dir, max_extracted_bytes=self.max_snapshot_bytes,
                )
                actual_digest = _directory_snapshot_digest(extract_dir)
                if actual_digest != clean:
                    raise ValueError(
                        f"Snapshot content digest mismatch: expected {clean}, got {actual_digest}"
                    )
                if target_dir.exists():
                    shutil.rmtree(target_dir, ignore_errors=True)
                os.replace(extract_dir, target_dir)
                ready_marker.write_text(f"{file_count}\n", encoding="utf-8")
                return HTTPStatus.OK, {"ok": True, "digest": clean, "cached": False, "files": file_count}
            except (ValueError, tarfile.TarError, OSError) as exc:
                shutil.rmtree(extract_dir, ignore_errors=True)
                return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}

    def _stage_root(self, invocation_key: str) -> Path:
        return self.stage_work_dir / content_digest(invocation_key)

    def _select_local_devices(self, resources: ResourceSpec) -> tuple[JSONMap, ...]:
        needs = _requirements(resources)
        if needs.count == 0:
            return ()
        raw_rows = self.inventory_provider.resources(PoolRef(self.host_id))
        candidates: list[dict[str, Any]] = []
        for row in raw_rows:
            if row.get("kind") != "accelerator" or row.get("externally_busy"):
                continue
            vendor = normalize_vendor(str(row.get("vendor", "")))
            if needs.vendor is not None and vendor != needs.vendor:
                continue
            if int(row.get("memory_mib", 0)) < resources.accelerator_memory_mib:
                continue
            candidates.append({**dict(row), "node": "local"})
        if len(candidates) < needs.count:
            raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Worker lacks enough free accelerators", retryable=True)
        return tuple(candidates[:needs.count])

    def handle_launch(self, payload: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle POST /worker/launch."""
        try:
            grant = _decode_grant(payload["grant"])
        except (KeyError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid grant payload: {exc}"}

        source_digest = payload.get("source_digest")
        stage_cwd_rel = str(payload.get("stage_cwd_rel") or ".")
        raw_env_overrides = payload.get("stage_env_overrides") or {}
        if not isinstance(raw_env_overrides, Mapping):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "stage_env_overrides must be a mapping"}
        raw_inputs = payload.get("input_files") or {}
        if not isinstance(raw_inputs, Mapping):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "input_files must be a mapping"}
        raw_inputs_map = payload.get("inputs_map") or {}
        if not isinstance(raw_inputs_map, Mapping):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "inputs_map must be a mapping"}
        raw_outputs = payload.get("output_paths")
        outputs_map: dict[str, str] = (
            {str(k): str(v) for k, v in raw_outputs.items()}
            if isinstance(raw_outputs, Mapping)
            else dict(grant.stage.outputs)
        )
        raw_eval = payload.get("evaluator")
        evaluator = tuple(str(x) for x in raw_eval) if isinstance(raw_eval, (list, tuple)) else None

        stage_digest = content_digest(grant.invocation_key)
        stage_root = self._stage_root(grant.invocation_key)
        work_dir = stage_root / "work"
        inputs_dir = stage_root / "inputs"
        clean_digest: str | None = None
        if source_digest:
            try:
                clean_digest = _validate_digest(str(source_digest))
            except ValueError as exc:
                return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}

        try:
            with self._digest_lock(stage_digest):
                existing_rec = _read(self.processes_dir / f"{stage_digest}.json")
                already_launched = isinstance(existing_rec, Mapping) and bool(existing_rec.get("ref"))
                if not already_launched:
                    _, _, disks, pressure = self._collect_disk_health()
                    if pressure.get("disk_pressure") or pressure.get("admitting") is False:
                        reasons = (
                            "; ".join(str(r) for r in (pressure.get("reasons") or ()))
                            or "disk pressure threshold breached"
                        )
                        return HTTPStatus.CONFLICT, {
                            "ok": False,
                            "code": ErrorCode.RESOURCE_BUSY.value,
                            "error": f"Worker {self.host_id} refused spawn due to disk pressure: {reasons}",
                            "disk_pressure": True,
                            "pressure": pressure,
                            "disks": disks,
                        }

                # Atomically verify CAS presence and pin both stage_digest and CAS digest against concurrent prune.
                with self._cas_lock:
                    if not work_dir.exists() and clean_digest is not None and not self.snapshot_exists(clean_digest):
                        return HTTPStatus.NOT_FOUND, {
                            "ok": False, "error": f"Snapshot {clean_digest} not found on worker",
                        }
                    with self._lifecycle_lock:
                        self._inflight_stage_digests[stage_digest] = (
                            self._inflight_stage_digests.get(stage_digest, 0) + 1
                        )
                        if clean_digest is not None:
                            self._inflight_cas_digests[clean_digest] = (
                                self._inflight_cas_digests.get(clean_digest, 0) + 1
                            )

                preparing_marker = stage_root / ".preparing.json"
                try:
                    stage_root.mkdir(parents=True, exist_ok=True)
                    _write(preparing_marker, {
                        "invocation_key": grant.invocation_key,
                        "stage_id": grant.stage.stage_id,
                        "source_digest": clean_digest,
                        "pid": os.getpid(),
                        "started_at": time.time(),
                    })
                    if not work_dir.exists():
                        if clean_digest is not None:
                            tmp_work = stage_root / f".work-{uuid4().hex}"
                            try:
                                shutil.copytree(self.cas_dir / clean_digest, tmp_work, symlinks=True)
                                os.replace(tmp_work, work_dir)
                            except BaseException:
                                shutil.rmtree(tmp_work, ignore_errors=True)
                                raise
                        else:
                            work_dir.mkdir(parents=True, exist_ok=True)

                    cwd = _contained_target(work_dir, stage_cwd_rel)
                    cwd.mkdir(parents=True, exist_ok=True)

                    total_in = 0
                    if raw_inputs:
                        inputs_dir.mkdir(parents=True, exist_ok=True)
                        for rel_name, entry in raw_inputs.items():
                            target = _contained_target(inputs_dir, str(rel_name))
                            if isinstance(entry, Mapping):
                                raw_b64 = str(entry.get("content_b64", ""))
                                executable = bool(entry.get("executable", False))
                            else:
                                raw_b64 = str(entry)
                                executable = False
                            blob = base64.b64decode(raw_b64.encode("ascii"))
                            total_in += len(blob)
                            if total_in > MAX_INPUT_FILES_BYTES:
                                return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {
                                    "ok": False, "error": "Input files exceed 16 MiB limit",
                                }
                            _atomic_write_bytes(target, blob, mode=0o755 if executable else 0o644)

                    metrics_rel = str(payload.get("metrics_rel") or "metrics.json")
                    progress_rel = str(payload.get("progress_rel") or "PROGRESS.json")
                    metrics_path = _contained_target(cwd, metrics_rel)
                    progress_path = _contained_target(cwd, progress_rel)

                    effective_env: dict[str, str] = _sanitize_prepared_environment({
                        str(k): str(v) for k, v in raw_env_overrides.items()
                    })
                    effective_env["LOOPLAB_RUN_DIR"] = str(stage_root)
                    effective_env["LOOPLAB_STAGE_DIR"] = str(stage_root)
                    effective_env["LOOPLAB_OUT_DIR"] = str(cwd)
                    effective_env["LOOPLAB_METRICS_PATH"] = str(metrics_path)
                    effective_env["LOOPLAB_PROGRESS_PATH"] = str(progress_path)
                    effective_env["LOOPLAB_HOST_ID"] = self.host_id

                    if raw_inputs_map:
                        resolved_inputs: dict[str, str] = {}
                        for label, rel_target in raw_inputs_map.items():
                            resolved_inputs[str(label)] = str(_contained_target(inputs_dir, str(rel_target)))
                        effective_env["LOOPLAB_STAGE_INPUTS"] = canonical_json(resolved_inputs).decode("utf-8")
                        for label, path_str in resolved_inputs.items():
                            clean_label = re.sub(r"[^A-Za-z0-9]+", "_", label).upper().strip("_")
                            if clean_label:
                                effective_env[f"LOOPLAB_INPUT_{clean_label}"] = path_str
                        if len(resolved_inputs) == 1 and "predictions" not in resolved_inputs:
                            effective_env.setdefault("LOOPLAB_INPUT_PREDICTIONS", next(iter(resolved_inputs.values())))

                    raw_assigned = payload.get("assigned_devices")
                    if raw_assigned is not None:
                        assigned_devices: tuple[JSONMap, ...] = tuple(
                            {**dict(row), "node": "local"} for row in raw_assigned
                        )
                    else:
                        assigned_devices = self._select_local_devices(grant.stage.resources)

                    meta = {
                        "invocation_key": grant.invocation_key,
                        "stage_id": grant.stage.stage_id,
                        "source_digest": clean_digest,
                        "cwd": str(cwd),
                        "metrics_rel": metrics_rel,
                        "progress_rel": progress_rel,
                        "outputs": outputs_map,
                    }
                    _write(stage_root / "meta.json", meta)

                    receipt = self.backend._launch(
                        grant,
                        assigned_devices=assigned_devices,
                        prepared=(cwd, effective_env),
                        evaluator=evaluator,
                    )
                finally:
                    with suppress(OSError):
                        preparing_marker.unlink(missing_ok=True)
                    with self._lifecycle_lock:
                        rem_s = self._inflight_stage_digests.get(stage_digest, 0) - 1
                        if rem_s > 0:
                            self._inflight_stage_digests[stage_digest] = rem_s
                        else:
                            self._inflight_stage_digests.pop(stage_digest, None)
                        if clean_digest is not None:
                            rem_c = self._inflight_cas_digests.get(clean_digest, 0) - 1
                            if rem_c > 0:
                                self._inflight_cas_digests[clean_digest] = rem_c
                            else:
                                self._inflight_cas_digests.pop(clean_digest, None)
            return HTTPStatus.OK, {"ok": True, "receipt": json.loads(canonical_json(receipt))}
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
        except ProtocolError as exc:
            status = HTTPStatus.CONFLICT if exc.code == ErrorCode.RESOURCE_BUSY else HTTPStatus.BAD_REQUEST
            return status, {"ok": False, "error": exc.detail.message, "code": exc.code.value}

    def handle_observe(
        self, invocation_key: str, query: Mapping[str, list[str]],
    ) -> tuple[int, dict[str, Any]]:
        """Handle GET /worker/observe/{invocation_key}."""
        if not invocation_key or "\0" in invocation_key:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid invocation_key"}
        incarnation = (query.get("store_incarnation_id") or [""])[0]
        raw_fence = (query.get("execution_fence") or [""])[0]
        if not incarnation or not raw_fence.isdigit():
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing or invalid execution fence"}
        fence = ExecutionFence(incarnation, int(raw_fence))
        native_id = (query.get("native_id") or [""])[0]
        boot_id = (query.get("boot_id") or [""])[0]
        native_ref = ExecutionRef(invocation_key, native_id, boot_id) if (native_id and boot_id) else None
        lookup = ExecutionLookup(invocation_key, fence, native_ref)
        try:
            obs = self.backend.reconcile(lookup)
        except ProtocolError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": exc.detail.message, "code": exc.code.value}

        body: dict[str, Any] = {
            "ok": True,
            "observation": json.loads(canonical_json(obs)),
        }
        digest = content_digest(invocation_key)
        log_file = self.processes_dir / f"{digest}.log"
        last_log_age_s: float | None = None
        if log_file.is_file() and not log_file.is_symlink():
            with suppress(OSError):
                last_log_age_s = round(max(0.0, time.time() - float(log_file.stat().st_mtime)), 1)
                body["last_log_age_s"] = last_log_age_s

        if obs.state == StageState.RUNNING:
            with suppress(ProtocolError, OSError):
                ptel = self.backend.telemetry(lookup)
                if ptel is not None:
                    body["process_telemetry"] = {
                        "process_count": ptel.process_count,
                        "rss_bytes": ptel.rss_bytes,
                        "cpu_seconds": ptel.cpu_seconds,
                        "elapsed_s": ptel.elapsed_s,
                    }

        stage_root = self._stage_root(invocation_key)
        meta = _read(stage_root / "meta.json")
        if isinstance(meta, Mapping):
            cwd = Path(str(meta.get("cwd") or (stage_root / "work")))
            outputs_map = meta.get("outputs") if isinstance(meta.get("outputs"), Mapping) else {}
            metrics_rel = str(meta.get("metrics_rel") or "metrics.json")
            progress_rel = str(meta.get("progress_rel") or "PROGRESS.json")
            stage_id = str(meta.get("stage_id") or "stage")
            if obs.state in {StageState.SUCCEEDED, StageState.FAILED} and cwd.is_dir():
                synced, sync_errors = _collect_synced_files_with_errors(cwd, outputs_map, metrics_rel)
                body["synced_files"] = synced
                body["metrics_rel"] = metrics_rel
                if sync_errors:
                    body["sync_errors"] = sync_errors
            elif obs.state == StageState.RUNNING and cwd.is_dir():
                has_prog_file = False
                with suppress(ValueError, OSError):
                    prog_path = _contained_target(cwd, progress_rel)
                    if prog_path.is_file() and not prog_path.is_symlink():
                        raw_prog = prog_path.read_bytes()
                        if raw_prog and len(raw_prog) <= MAX_PROGRESS_BYTES:
                            body["progress_b64"] = base64.b64encode(raw_prog).decode("ascii")
                            body["progress_rel"] = progress_rel
                            has_prog_file = True
                if not has_prog_file and log_file.is_file() and not log_file.is_symlink():
                    from looplab.runtime.managed_stage import ManagedStageFiles

                    with suppress(OSError, ValueError):
                        parsed_prog = ManagedStageFiles._parse_progress_from_log_tail(stage_id, log_file)
                        if parsed_prog:
                            if last_log_age_s is not None:
                                parsed_prog["last_log_age_s"] = last_log_age_s
                            body["parsed_progress"] = parsed_prog
                            obs_dict = dict(body["observation"])
                            merged_p = dict(obs_dict.get("progress") or {})
                            merged_p.update(parsed_prog)
                            obs_dict["progress"] = merged_p
                            body["observation"] = obs_dict
        elif obs.state == StageState.RUNNING and log_file.is_file() and not log_file.is_symlink():
            from looplab.runtime.managed_stage import ManagedStageFiles

            with suppress(OSError, ValueError):
                parsed_prog = ManagedStageFiles._parse_progress_from_log_tail("stage", log_file)
                if parsed_prog:
                    if last_log_age_s is not None:
                        parsed_prog["last_log_age_s"] = last_log_age_s
                    body["parsed_progress"] = parsed_prog
                    obs_dict = dict(body["observation"])
                    merged_p = dict(obs_dict.get("progress") or {})
                    merged_p.update(parsed_prog)
                    obs_dict["progress"] = merged_p
                    body["observation"] = obs_dict
        return HTTPStatus.OK, body

    def handle_logs(
        self, invocation_key: str, query: Mapping[str, list[str]],
    ) -> tuple[int, dict[str, Any]]:
        """Handle GET /worker/logs/{invocation_key}?tail=N&offset=M&max_bytes=B."""
        if not invocation_key or "\0" in invocation_key or ".." in invocation_key:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid invocation_key"}
        raw_tail = (query.get("tail") or [""])[0]
        raw_offset = (query.get("offset") or ["0"])[0]
        raw_max_bytes = (query.get("max_bytes") or ["65536"])[0]
        try:
            tail_lines = int(raw_tail) if raw_tail else None
            offset = max(0, int(raw_offset))
            max_bytes = max(256, min(262144, int(raw_max_bytes)))
        except ValueError:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid log query parameters"}

        digest = content_digest(invocation_key)
        log_file = self.processes_dir / f"{digest}.log"
        res_file = self.processes_dir / f"{digest}.result"
        exit_code: int | None = None
        timed_out = False
        if res_file.is_file() and not res_file.is_symlink():
            with suppress(OSError, ValueError):
                res_doc = json.loads(res_file.read_bytes())
                if isinstance(res_doc, Mapping):
                    timed_out = bool(res_doc.get("timed_out"))
                    if type(res_doc.get("exit_code")) is int:
                        exit_code = int(res_doc["exit_code"])

        if log_file.is_symlink():
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Refusing to read symbolic link log"}
        if not log_file.is_file():
            return HTTPStatus.OK, {
                "ok": True,
                "invocation_key": invocation_key,
                "offset": 0,
                "next_offset": 0,
                "size_bytes": 0,
                "truncated": False,
                "last_log_age_s": None,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "text": "",
            }
        try:
            st = log_file.stat()
            size = int(st.st_size)
            age_s = round(max(0.0, time.time() - float(st.st_mtime)), 1)
            with log_file.open("rb") as stream:
                if offset > 0:
                    start_pos = min(size, offset)
                    stream.seek(start_pos)
                    chunk = stream.read(max_bytes)
                    truncated = False
                else:
                    start_pos = max(0, size - max_bytes)
                    stream.seek(start_pos)
                    chunk = stream.read(max_bytes)
                    truncated = start_pos > 0
            next_pos = start_pos + len(chunk)
            text = chunk.decode("utf-8", errors="replace")
            if tail_lines is not None and tail_lines > 0 and offset <= 0:
                lines = text.splitlines()
                if len(lines) > tail_lines:
                    trailing_nl = text.endswith("\n")
                    text = "\n".join(lines[-tail_lines:]) + ("\n" if trailing_nl else "")
                    truncated = True
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"Unable to read log: {exc}"}

        return HTTPStatus.OK, {
            "ok": True,
            "invocation_key": invocation_key,
            "offset": start_pos,
            "next_offset": next_pos,
            "size_bytes": size,
            "truncated": truncated,
            "last_log_age_s": age_s,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "text": text,
        }

    def handle_cancel(
        self, invocation_key: str, payload: Mapping[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Handle POST /worker/cancel/{invocation_key}."""
        try:
            fence = ExecutionFence(**payload["fence"])
            target_raw = payload.get("target")
            if isinstance(target_raw, Mapping):
                target = ExecutionRef(**target_raw)
            else:
                return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Cancel requires target ExecutionRef"}
            if target.invocation_key != invocation_key:
                return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invocation key mismatch"}
            receipt = self.backend.cancel(target, fence)
            return HTTPStatus.OK, {"ok": True, "receipt": json.loads(canonical_json(receipt))}
        except (KeyError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid cancel payload: {exc}"}
        except ProtocolError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": exc.detail.message, "code": exc.code.value}

    def handle_stop(
        self, invocation_key: str, payload: Mapping[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Handle POST /worker/stop/{invocation_key} (or POST /worker/stop) for pre-launch/lost-reply recovery."""
        eff_key = invocation_key or str(payload.get("invocation_key") or "").strip()
        if not eff_key or "\0" in eff_key:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing or invalid invocation_key"}
        try:
            fence = ExecutionFence(**payload["fence"])
            ref_raw = payload.get("native_ref")
            native_ref = ExecutionRef(**ref_raw) if isinstance(ref_raw, Mapping) else None
            if native_ref is not None and native_ref.invocation_key != eff_key:
                return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invocation key mismatch"}
            lookup = ExecutionLookup(eff_key, fence, native_ref)
            obs = self.backend._stop_by_invocation(lookup)
            return HTTPStatus.OK, {"ok": True, "observation": json.loads(canonical_json(obs))}
        except (KeyError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid stop payload: {exc}"}
        except ProtocolError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": exc.detail.message, "code": exc.code.value}

    def handle_prune(self, payload: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle POST /worker/prune: safely remove settled stage-work and unused CAS snapshots."""
        try:
            keep_last = max(0, int(payload.get("keep_last", 4)))
            keep_failed = bool(payload.get("keep_failed", True))
            keep_cas_last = max(1, int(payload.get("keep_cas_last", 16)))
        except (TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid prune options: {exc}"}

        protected_digests: set[str] = set()
        raw_prot_inv = payload.get("protected_invocations")
        if isinstance(raw_prot_inv, Sequence) and not isinstance(raw_prot_inv, (str, bytes)):
            for inv in raw_prot_inv:
                inv_s = str(inv or "").strip()
                if inv_s:
                    protected_digests.add(content_digest(inv_s))
        raw_prot_dig = payload.get("protected_digests")
        if isinstance(raw_prot_dig, Sequence) and not isinstance(raw_prot_dig, (str, bytes)):
            for dig in raw_prot_dig:
                dig_s = str(dig or "").strip()
                if _DIGEST_RE.fullmatch(dig_s):
                    protected_digests.add(dig_s)

        active_digests: set[str] = set(protected_digests)
        active_cas_digests: set[str] = set()
        settled_entries: list[tuple[float, str, bool]] = []
        with self._lifecycle_lock:
            active_digests.update(self._inflight_stage_digests.keys())
            active_cas_digests.update(self._inflight_cas_digests.keys())
        for entry in self.processes_dir.glob("*.json"):
            if entry.name.startswith("."):
                continue
            digest = entry.stem
            rec = _read(entry)
            if not isinstance(rec, Mapping):
                continue
            settled = rec.get("settled")
            if not isinstance(settled, Mapping):
                active_digests.add(digest)
                meta = _read(self.stage_work_dir / digest / "meta.json")
                if isinstance(meta, Mapping) and meta.get("source_digest"):
                    active_cas_digests.add(str(meta["source_digest"]))
                continue
            state_str = str(settled.get("state") or "")
            is_failed = state_str in {"FAILED", "CRASHED", "TIMED_OUT"}
            mtime = 0.0
            with suppress(OSError):
                mtime = float(entry.stat().st_mtime)
            settled_entries.append((mtime, digest, is_failed))

        settled_entries.sort(key=lambda t: t[0], reverse=True)
        kept_digests = set(active_digests)
        kept_count = 0
        for _mtime, digest, is_failed in settled_entries:
            if keep_failed and is_failed:
                kept_digests.add(digest)
                continue
            if kept_count < keep_last:
                kept_digests.add(digest)
                kept_count += 1

        removed_stage_work: list[str] = []
        freed_bytes = 0
        if self.stage_work_dir.is_dir():
            for child in sorted(self.stage_work_dir.iterdir()):
                if child.name.startswith(".") or not child.is_dir():
                    continue
                if child.name in kept_digests:
                    continue
                # Synchronize per stage digest with handle_launch so prune can never race a preparing/active launch.
                with self._digest_lock(child.name):
                    with self._lifecycle_lock:
                        if child.name in self._inflight_stage_digests or child.name in protected_digests:
                            continue
                    if (child / ".preparing.json").exists():
                        continue
                    proc_file = self.processes_dir / f"{child.name}.json"
                    if proc_file.is_file():
                        fresh_rec = _read(proc_file)
                        if not isinstance(fresh_rec, Mapping) or not isinstance(fresh_rec.get("settled"), Mapping):
                            continue
                        fresh_state = str(fresh_rec["settled"].get("state") or "")
                        if keep_failed and fresh_state in {"FAILED", "CRASHED", "TIMED_OUT"}:
                            continue
                    else:
                        # Do not remove an unknown stage-work directory whose custody file hasn't been written yet.
                        with suppress(OSError):
                            if (time.time() - child.stat().st_mtime) < 60.0:
                                continue
                    dir_bytes = 0
                    for r_dir, _d, f_names in os.walk(child, followlinks=False):
                        for fn in f_names:
                            with suppress(OSError):
                                dir_bytes += os.lstat(os.path.join(r_dir, fn)).st_size
                    shutil.rmtree(child, ignore_errors=True)
                    if not child.exists():
                        removed_stage_work.append(child.name)
                        freed_bytes += dir_bytes

        removed_cas: list[str] = []
        with self._cas_lock:
            # Refresh protected CAS digests atomically under _cas_lock -> _lifecycle_lock to prevent TOCTOU vs launch.
            with self._lifecycle_lock:
                live_cas_digests = set(active_cas_digests) | set(self._inflight_cas_digests.keys())
            for entry in self.processes_dir.glob("*.json"):
                if entry.name.startswith("."):
                    continue
                rec = _read(entry)
                if isinstance(rec, Mapping) and not isinstance(rec.get("settled"), Mapping):
                    meta = _read(self.stage_work_dir / entry.stem / "meta.json")
                    if isinstance(meta, Mapping) and meta.get("source_digest"):
                        live_cas_digests.add(str(meta["source_digest"]))
            if self.stage_work_dir.is_dir():
                for prep_file in self.stage_work_dir.glob("*/.preparing.json"):
                    prep = _read(prep_file)
                    if isinstance(prep, Mapping) and prep.get("source_digest"):
                        live_cas_digests.add(str(prep["source_digest"]))
                for p_dig in protected_digests:
                    meta = _read(self.stage_work_dir / p_dig / "meta.json")
                    if isinstance(meta, Mapping) and meta.get("source_digest"):
                        live_cas_digests.add(str(meta["source_digest"]))

            cas_entries: list[tuple[float, str]] = []
            for marker in self.cas_dir.glob("*.ready"):
                cas_dig = marker.stem
                if not _DIGEST_RE.fullmatch(cas_dig):
                    continue
                mtime = 0.0
                with suppress(OSError):
                    mtime = float(marker.stat().st_mtime)
                cas_entries.append((mtime, cas_dig))
            cas_entries.sort(key=lambda t: t[0], reverse=True)
            for idx, (_mtime, cas_dig) in enumerate(cas_entries):
                if idx < keep_cas_last or cas_dig in live_cas_digests:
                    continue
                snap_dir = self.cas_dir / cas_dig
                ready_file = self.cas_dir / f"{cas_dig}.ready"
                snap_bytes = 0
                if snap_dir.is_dir():
                    for r_dir, _d, f_names in os.walk(snap_dir, followlinks=False):
                        for fn in f_names:
                            with suppress(OSError):
                                snap_bytes += os.lstat(os.path.join(r_dir, fn)).st_size
                with suppress(OSError):
                    ready_file.unlink(missing_ok=True)
                shutil.rmtree(snap_dir, ignore_errors=True)
                if not snap_dir.exists():
                    removed_cas.append(cas_dig)
                    freed_bytes += snap_bytes

        return HTTPStatus.OK, {
            "ok": True,
            "host_id": self.host_id,
            "removed_stage_work": removed_stage_work,
            "removed_cas": removed_cas,
            "freed_bytes": freed_bytes,
        }

    def handle_extend_timeout(
        self, invocation_key: str, payload: Mapping[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Handle POST /worker/extend-timeout/{invocation_key}."""
        try:
            fence = ExecutionFence(**payload["fence"])
            timeout_s = float(payload["timeout_s"])
            updated = self.backend.update_deadline(invocation_key, fence, timeout_s)
            return HTTPStatus.OK, {"ok": True, "updated": bool(updated), "timeout_s": timeout_s}
        except (KeyError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid extend-timeout payload: {exc}"}
        except ProtocolError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": exc.detail.message, "code": exc.code.value}


class _WorkerRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        with suppress(OSError):
            self.request.settimeout(60.0)
        super().setup()

    def log_message(self, format: str, *args: object) -> None:
        _LOG.debug("worker-http: " + format, *args)

    @property
    def worker_app(self) -> WorkerHTTPApp:
        return self.server.app  # type: ignore[attr-defined]

    def _send_json(self, status: int, body: Mapping[str, Any]) -> None:
        raw = canonical_json(body)
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _send_head(self, status: int, extra_headers: Mapping[str, str] | None = None) -> None:
        self.send_response(int(status))
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _require_auth(self, *, head_only: bool = False) -> bool:
        if self.worker_app.check_auth(self.headers.get("Authorization")):
            return True
        if head_only:
            self._send_head(HTTPStatus.UNAUTHORIZED)
        else:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
        return False

    def _read_json_body(self, *, max_bytes: int = 32 * 1024 * 1024) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "Content-Length required"})
            return None
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length"})
            return None
        if length < 0 or length > max_bytes:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "Request body too large"})
            return None
        data = self.rfile.read(length) if length > 0 else b"{}"
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON body"})
            return None
        if not isinstance(parsed, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON body must be an object"})
            return None
        return parsed

    def do_HEAD(self) -> None:  # noqa: N802
        if not self._require_auth(head_only=True):
            return
        parsed = urlparse(self.path)
        if parsed.path.startswith("/worker/snapshots/"):
            digest = unquote(parsed.path.removeprefix("/worker/snapshots/"))
            status, headers = self.worker_app.handle_snapshot_head(digest)
            self._send_head(status, headers)
            return
        self._send_head(HTTPStatus.NOT_FOUND)

    def do_GET(self) -> None:  # noqa: N802
        if not self._require_auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query, keep_blank_values=False)
        if path == "/worker/health":
            status, body = self.worker_app.handle_health()
            self._send_json(status, body)
            return
        if path.startswith("/worker/observe/"):
            inv_key = unquote(path.removeprefix("/worker/observe/"))
            status, body = self.worker_app.handle_observe(inv_key, query)
            self._send_json(status, body)
            return
        if path.startswith("/worker/logs/"):
            inv_key = unquote(path.removeprefix("/worker/logs/"))
            status, body = self.worker_app.handle_logs(inv_key, query)
            self._send_json(status, body)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._require_auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/worker/snapshots/"):
            digest = unquote(path.removeprefix("/worker/snapshots/"))
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "Content-Length required"})
                return
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length"})
                return
            if length < 0 or length > self.worker_app.max_snapshot_bytes:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "Snapshot exceeds maximum size"},
                )
                return
            cached_already = False
            with suppress(ValueError):
                cached_already = self.worker_app.snapshot_exists(digest)
            if not cached_already:
                _, _, disks, pressure = self.worker_app._collect_disk_health()
                if pressure.get("disk_pressure") or pressure.get("admitting") is False:
                    reasons = (
                        "; ".join(str(r) for r in (pressure.get("reasons") or ()))
                        or "disk pressure threshold breached"
                    )
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {
                            "ok": False,
                            "code": ErrorCode.RESOURCE_BUSY.value,
                            "error": f"Worker {self.worker_app.host_id} refused snapshot upload due to disk pressure: {reasons}",
                            "disk_pressure": True,
                            "pressure": pressure,
                            "disks": disks,
                        },
                    )
                    return
            tmp_tar = self.worker_app.cas_dir / f".upload-{uuid4().hex}.tar"
            try:
                remaining = length
                with tmp_tar.open("wb") as out_stream:
                    while remaining > 0:
                        chunk = self.rfile.read(min(262144, remaining))
                        if not chunk:
                            break
                        out_stream.write(chunk)
                        remaining -= len(chunk)
                if remaining != 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Truncated snapshot upload"})
                    return
                status, body = self.worker_app.handle_snapshot_upload(digest, tmp_tar)
                self._send_json(status, body)
            finally:
                with suppress(FileNotFoundError):
                    tmp_tar.unlink()
            return

        payload = self._read_json_body()
        if payload is None:
            return
        if path == "/worker/launch":
            status, body = self.worker_app.handle_launch(payload)
            self._send_json(status, body)
            return
        if path == "/worker/stop":
            status, body = self.worker_app.handle_stop("", payload)
            self._send_json(status, body)
            return
        if path.startswith("/worker/stop/"):
            inv_key = unquote(path.removeprefix("/worker/stop/"))
            status, body = self.worker_app.handle_stop(inv_key, payload)
            self._send_json(status, body)
            return
        if path == "/worker/prune":
            status, body = self.worker_app.handle_prune(payload)
            self._send_json(status, body)
            return
        if path.startswith("/worker/cancel/"):
            inv_key = unquote(path.removeprefix("/worker/cancel/"))
            status, body = self.worker_app.handle_cancel(inv_key, payload)
            self._send_json(status, body)
            return
        if path.startswith("/worker/extend-timeout/"):
            inv_key = unquote(path.removeprefix("/worker/extend-timeout/"))
            status, body = self.worker_app.handle_extend_timeout(inv_key, payload)
            self._send_json(status, body)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})


class WorkerHTTPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server hosting WorkerHTTPApp."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        app: WorkerHTTPApp,
    ) -> None:
        self.app = app
        self._thread: Thread | None = None
        super().__init__(server_address, _WorkerRequestHandler)

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def url(self) -> str:
        host = str(self.server_address[0])
        if host in {"0.0.0.0", ""}:
            host = "127.0.0.1"
        return f"http://{host}:{self.port}"

    def start_background(self) -> WorkerHTTPServer:
        """Start serving in a background daemon thread and return self."""
        if self._thread is None or not self._thread.is_alive():
            self._thread = Thread(target=self.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        """Stop the server loop and close the listening socket."""
        self.shutdown()
        self.server_close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def __enter__(self) -> WorkerHTTPServer:
        return self.start_background()

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def serve_worker(
    *,
    host: str = "0.0.0.0",
    port: int = 8795,
    host_id: str | None = None,
    state_dir: str | Path = "/dev/shm/looplab-worker",
    token: str | None = None,
    token_file: str | Path | None = None,
    inventory_provider: InventoryProvider | None = None,
    term_grace_s: float = 3.0,
    disk_watch_paths: Sequence[str | Path] = (),
    min_root_free_gib: float = 15.0,
    min_shm_free_gib: float = 5.0,
    min_state_free_gib: float = 2.0,
    min_free_disk_gib: float | None = None,
    scratch_dir: str | Path | None = None,
) -> None:
    """Run the remote HTTP worker daemon until SIGINT/SIGTERM."""
    resolved_token = load_worker_token(token=token, token_file=token_file)
    resolved_host_id = validate_host_id(host_id or socket.gethostname())
    app = WorkerHTTPApp(
        host_id=resolved_host_id,
        state_dir=state_dir,
        token=resolved_token,
        inventory_provider=inventory_provider,
        term_grace_s=term_grace_s,
        disk_watch_paths=disk_watch_paths,
        min_root_free_gib=min_root_free_gib,
        min_shm_free_gib=min_shm_free_gib,
        min_state_free_gib=min_state_free_gib,
        min_free_disk_gib=min_free_disk_gib,
        scratch_dir=scratch_dir,
    )
    server = WorkerHTTPServer((host, int(port)), app)

    def _request_stop(_signum: int, _frame: object) -> None:
        Thread(target=server.shutdown, daemon=True).start()

    previous: dict[int, object] = {}
    with suppress(ValueError):
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, _request_stop)
    _LOG.info(
        "LoopLab worker listening on http://%s:%d host_id=%s state_dir=%s",
        host, server.port, resolved_host_id, app.state_dir,
    )
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        with suppress(ValueError):
            for sig, handler in previous.items():
                signal.signal(sig, handler)  # type: ignore[arg-type]


class RemoteHTTPComputeBackend:
    """ComputeBackend speaking to a single remote LoopLab HTTP worker (proxy-bypassing)."""

    def __init__(
        self,
        url: str,
        token: str,
        host_id: str,
        *,
        allocator: GangResourceAllocator | None = None,
        store_incarnation: Callable[[], str] | None = None,
        state_dir: str | Path | None = None,
        scratch_dir: str | Path | None = None,
        timeout_s: float = 30.0,
        upload_timeout_s: float = 120.0,
        health_timeout_s: float = 5.0,
        max_input_bytes: int = MAX_INPUT_FILES_BYTES,
    ) -> None:
        parsed = urlparse(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Invalid remote worker URL: {url!r}")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("RemoteHTTPComputeBackend requires a non-empty Bearer token")
        self.url = url.strip().rstrip("/")
        self._token = token.strip()
        self.host_id = validate_host_id(host_id)
        self._allocator = allocator
        self._store_incarnation = store_incarnation
        self._state_dir = Path(state_dir).resolve() if state_dir is not None else None
        self._scratch_dir = Path(scratch_dir).resolve() if scratch_dir is not None else None
        if self._state_dir is not None:
            (self._state_dir / "sync").mkdir(parents=True, exist_ok=True)
        self._runner_id = f"remote-http:{self.host_id}:" + content_digest(self.url)
        self._timeout_s = float(timeout_s)
        self._upload_timeout_s = float(upload_timeout_s)
        self._health_timeout_s = float(health_timeout_s)
        self._max_input_bytes = int(max_input_bytes)
        self._opener = _build_no_proxy_opener()
        self._lock = RLock()
        self._sync_targets: dict[str, dict[str, Any]] = {}
        self._telemetry_cache: dict[str, ProcessTelemetry] = {}
        self._cached_vendors: tuple[AcceleratorVendor, ...] = (AcceleratorVendor.CPU,)

    def _auth_headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token}"}
        if extra:
            headers.update(extra)
        return headers

    def _http_json(
        self, method: str, path: str, body: Mapping[str, Any] | None = None, *, timeout: float | None = None,
    ) -> dict[str, Any]:
        full_url = self.url + path
        data = canonical_json(body) if body is not None else None
        headers = self._auth_headers({"Content-Type": "application/json"} if data is not None else None)
        req = urllib.request.Request(full_url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout or self._timeout_s) as resp:
                raw = resp.read()
        except HTTPError as err:
            err_body = b""
            with suppress(OSError):
                err_body = err.read()
            msg = f"Remote worker {self.host_id} returned HTTP {err.code}"
            with suppress(ValueError, UnicodeDecodeError):
                parsed_err = json.loads(err_body.decode("utf-8"))
                if isinstance(parsed_err, Mapping) and parsed_err.get("error"):
                    msg = f"{msg}: {parsed_err['error']}"
            if err.code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
                raise ProtocolError(ErrorCode.UNAUTHENTICATED, msg) from err
            if err.code == HTTPStatus.CONFLICT:
                raise ProtocolError(ErrorCode.RESOURCE_BUSY, msg, retryable=True) from err
            if 400 <= err.code < 500:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, msg) from err
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, msg, retryable=True) from err
        except (URLError, OSError, TimeoutError) as exc:
            raise ProtocolError(
                ErrorCode.EXECUTION_UNKNOWN,
                f"Remote worker {self.host_id} unreachable at {self.url}: {exc}",
                retryable=True,
            ) from exc
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ProtocolError(
                ErrorCode.EXECUTION_UNKNOWN,
                f"Remote worker {self.host_id} returned invalid JSON",
                retryable=True,
            ) from exc
        if not isinstance(decoded, dict):
            raise ProtocolError(
                ErrorCode.EXECUTION_UNKNOWN,
                f"Remote worker {self.host_id} returned non-object JSON",
                retryable=True,
            )
        return decoded

    def _head_snapshot(self, digest: str) -> bool:
        req = urllib.request.Request(
            f"{self.url}/worker/snapshots/{digest}",
            headers=self._auth_headers(),
            method="HEAD",
        )
        try:
            with self._opener.open(req, timeout=self._timeout_s) as resp:
                return int(resp.status) == int(HTTPStatus.OK)
        except HTTPError as err:
            if err.code == HTTPStatus.NOT_FOUND:
                return False
            if err.code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
                raise ProtocolError(ErrorCode.UNAUTHENTICATED, f"Worker {self.host_id} rejected auth") from err
            raise ProtocolError(
                ErrorCode.EXECUTION_UNKNOWN, f"Snapshot check failed with HTTP {err.code}", retryable=True,
            ) from err
        except (URLError, OSError, TimeoutError) as exc:
            raise ProtocolError(
                ErrorCode.EXECUTION_UNKNOWN, f"Remote worker {self.host_id} unreachable: {exc}", retryable=True,
            ) from exc

    def _upload_snapshot(self, digest: str, tar_path: Path) -> dict[str, Any]:
        size = tar_path.stat().st_size
        headers = self._auth_headers({
            "Content-Type": "application/x-tar",
            "Content-Length": str(size),
        })
        with tar_path.open("rb") as stream:
            req = urllib.request.Request(
                f"{self.url}/worker/snapshots/{digest}",
                data=stream,
                headers=headers,
                method="POST",
            )
            try:
                with self._opener.open(req, timeout=self._upload_timeout_s) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except HTTPError as err:
                err_text = ""
                with suppress(OSError, UnicodeDecodeError):
                    err_text = err.read().decode("utf-8", errors="replace")
                if err.code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
                    raise ProtocolError(ErrorCode.UNAUTHENTICATED, f"Worker {self.host_id} rejected auth") from err
                if err.code == HTTPStatus.CONFLICT:
                    raise ProtocolError(
                        ErrorCode.RESOURCE_BUSY, f"Snapshot upload deferred: {err_text}", retryable=True,
                    ) from err
                if 400 <= err.code < 500:
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Snapshot upload rejected: {err_text}") from err
                raise ProtocolError(
                    ErrorCode.EXECUTION_UNKNOWN, f"Snapshot upload failed with HTTP {err.code}", retryable=True,
                ) from err
            except (URLError, OSError, TimeoutError) as exc:
                raise ProtocolError(
                    ErrorCode.EXECUTION_UNKNOWN, f"Snapshot upload to {self.host_id} failed: {exc}", retryable=True,
                ) from exc

    def ensure_snapshot(self, directory: Path) -> tuple[str, bool]:
        """Ensure directory contents are cached on the worker. Returns (digest, cache_hit)."""
        digest = _directory_snapshot_digest(directory)
        if self._head_snapshot(digest):
            return digest, True
        with scratch_tempdir(prefix="looplab-snap-", scratch_dir=self._scratch_dir, state_dir=self._state_dir) as tmp:
            tar_path = Path(tmp) / f"{digest}.tar"
            _pack_directory_tar(directory, tar_path)
            resp = self._upload_snapshot(digest, tar_path)
            return digest, bool(resp.get("cached", False))

    def health(self) -> dict[str, Any]:
        """Probe GET /worker/health and refresh cached accelerator vendors."""
        data = self._http_json("GET", "/worker/health", timeout=self._health_timeout_s)
        vendors = {AcceleratorVendor.CPU}
        for row in data.get("inventory", ()):
            if isinstance(row, Mapping) and row.get("kind") == "accelerator":
                with suppress(ValueError):
                    vendor = normalize_vendor(str(row.get("vendor", "")))
                    if vendor is not None:
                        vendors.add(vendor)
        with self._lock:
            self._cached_vendors = tuple(sorted(vendors))
        return data

    def inventory_resources(self, pool: PoolRef | None = None) -> tuple[JSONMap, ...]:
        """Return normalized physical inventory rows reported by this remote worker."""
        del pool
        data = self.health()
        raw = data.get("inventory", ())
        return tuple(_normalize_worker_inventory(raw, self.host_id))

    def capabilities(self) -> ComputeCapabilities:
        with self._lock:
            vendors = self._cached_vendors
        return ComputeCapabilities(
            ("remote-http",),
            vendors,
            ("process_session", "durable_custody", "timeout", "extend_timeout", "same_node_groups", "remote_worker"),
        )

    def _validate_fence(self, invocation_key: str, fence: ExecutionFence) -> None:
        if self._store_incarnation is not None and fence.store_incarnation_id != self._store_incarnation():
            raise _unknown("The execution fence belongs to a prior store incarnation")
        if self._allocator is not None:
            self._allocator.validate_fence(invocation_key, fence)

    def _sync_record_path(self, invocation_key: str) -> Path | None:
        if self._state_dir is None:
            return None
        return self._state_dir / "sync" / f"{content_digest(invocation_key)}.json"

    def _save_sync_target(self, invocation_key: str, target: dict[str, Any]) -> None:
        with self._lock:
            self._sync_targets[invocation_key] = dict(target)
        path = self._sync_record_path(invocation_key)
        if path is not None:
            with suppress(OSError):
                _write(path, target)

    def _load_sync_target(self, invocation_key: str) -> dict[str, Any] | None:
        with self._lock:
            cached = self._sync_targets.get(invocation_key)
        if cached is not None:
            return cached
        path = self._sync_record_path(invocation_key)
        if path is not None:
            loaded = _read(path)
            if isinstance(loaded, dict):
                with self._lock:
                    self._sync_targets[invocation_key] = loaded
                return loaded
        return None

    def _collect_input_files(
        self, run_dir: Path | None, environment: Mapping[str, str],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        input_files: dict[str, dict[str, Any]] = {}
        inputs_map: dict[str, str] = {}
        if run_dir is None:
            return input_files, inputs_map
        inputs_root = (run_dir / "inputs").resolve()
        raw_stage_inputs = environment.get("LOOPLAB_STAGE_INPUTS")
        if raw_stage_inputs:
            with suppress(ValueError):
                parsed = json.loads(raw_stage_inputs)
                if isinstance(parsed, Mapping):
                    for label, raw_path in parsed.items():
                        path_obj = Path(str(raw_path)).resolve()
                        if path_obj.is_relative_to(inputs_root):
                            inputs_map[str(label)] = path_obj.relative_to(inputs_root).as_posix()
        if not inputs_root.is_dir():
            return input_files, inputs_map
        total = 0
        for dirpath, dirnames, filenames in os.walk(inputs_root):
            dirnames.sort()
            base = Path(dirpath)
            for fname in sorted(filenames):
                fpath = base / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                size = fpath.stat().st_size
                if total + size > self._max_input_bytes:
                    raise ProtocolError(
                        ErrorCode.INVALID_REQUEST,
                        f"Stage inputs exceed remote worker limit ({self._max_input_bytes} bytes)",
                    )
                blob = fpath.read_bytes()
                total += len(blob)
                rel = fpath.relative_to(inputs_root).as_posix()
                input_files[rel] = {
                    "content_b64": base64.b64encode(blob).decode("ascii"),
                    "executable": bool(fpath.stat().st_mode & 0o111),
                }
        return input_files, inputs_map

    def launch(self, grant: ExecutionGrant) -> LaunchReceipt:
        return self._launch(grant, prepared=None, evaluator=None)

    def launch_prepared(
        self,
        grant: ExecutionGrant,
        cwd: Path,
        environment: dict[str, str],
        *,
        evaluator: tuple[str, ...] | None = None,
    ) -> LaunchReceipt:
        """Launch a ManagedStageFiles-prepared workspace on the remote worker."""
        return self._launch(grant, prepared=(cwd, environment), evaluator=evaluator)

    def _launch(
        self,
        grant: ExecutionGrant,
        *,
        prepared: tuple[Path, dict[str, str]] | None,
        evaluator: tuple[str, ...] | None,
    ) -> LaunchReceipt:
        _check_grant(grant, evaluator)
        self._validate_fence(grant.invocation_key, grant.fence)

        assigned_devices: list[dict[str, Any]] | None = None
        run_dir: Path | None = None
        stage_env_overrides: dict[str, str] = {}
        metrics_rel = "metrics.json"
        progress_rel = "PROGRESS.json"

        # Phase 1: strictly pre-launch (device check, input collection, snapshot sync) BEFORE bind_execution/POST launch
        try:
            if self._allocator is not None:
                needs = _requirements(grant.stage.resources)
                devices = self._allocator.leased_devices(grant.reservation)
                if len(devices) != needs.count or any(row["node"] != self.host_id for row in devices) or (
                    needs.vendor is not None and any(row["vendor"] != needs.vendor for row in devices)
                ):
                    raise ProtocolError(
                        ErrorCode.ISOLATION_UNENFORCEABLE,
                        f"Remote worker {self.host_id} cannot bind the reserved devices",
                    )
                assigned_devices = [{**dict(row), "node": "local"} for row in devices]

            if prepared is not None:
                local_cwd = Path(prepared[0]).resolve()
                env_in = dict(prepared[1])
                raw_run_dir = env_in.get("LOOPLAB_RUN_DIR")
                if raw_run_dir and (Path(raw_run_dir) / "work").is_dir():
                    run_dir = Path(raw_run_dir).resolve()
                    work_root = (run_dir / "work").resolve()
                    stage_cwd_rel = (
                        local_cwd.relative_to(work_root).as_posix()
                        if local_cwd.is_relative_to(work_root)
                        else "."
                    )
                else:
                    work_root = local_cwd
                    stage_cwd_rel = "."
                raw_metrics = env_in.get("LOOPLAB_METRICS_PATH")
                if raw_metrics:
                    mp = Path(raw_metrics).resolve()
                    if mp.is_relative_to(local_cwd):
                        metrics_rel = mp.relative_to(local_cwd).as_posix()
                raw_progress = env_in.get("LOOPLAB_PROGRESS_PATH")
                if raw_progress:
                    pp = Path(raw_progress).resolve()
                    if pp.is_relative_to(local_cwd):
                        progress_rel = pp.relative_to(local_cwd).as_posix()
                path_keys = {
                    "LOOPLAB_RUN_DIR", "LOOPLAB_STAGE_DIR", "LOOPLAB_OUT_DIR",
                    "LOOPLAB_METRICS_PATH", "LOOPLAB_PROGRESS_PATH", "LOOPLAB_STAGE_INPUTS",
                }
                safe_env = _sanitize_prepared_environment(env_in)
                for key, val in safe_env.items():
                    if key in path_keys or key.startswith("LOOPLAB_INPUT_"):
                        continue
                    stage_env_overrides[key] = val
                input_files, inputs_map = self._collect_input_files(run_dir, env_in)
            else:
                local_cwd = Path(grant.stage.cwd).resolve()
                work_root = local_cwd
                stage_cwd_rel = "."
                input_files, inputs_map = {}, {}

            source_digest: str | None = None
            if work_root.is_dir():
                source_digest, _ = self.ensure_snapshot(work_root)

            self._save_sync_target(grant.invocation_key, {
                "local_cwd": str(local_cwd),
                "run_dir": str(run_dir) if run_dir is not None else None,
                "metrics_rel": metrics_rel,
                "progress_rel": progress_rel,
                "outputs": dict(grant.stage.outputs),
                "reservation": json.loads(canonical_json(grant.reservation)),
            })
        except BaseException as pre_exc:
            pre_exc.never_spawned = True  # type: ignore[attr-defined]
            raise

        # Phase 2: bind reservation and dispatch POST /worker/launch
        if self._allocator is not None:
            self._allocator.bind_execution(
                grant.reservation,
                grant.invocation_key,
                grant.fence,
                grant.stage.resources,
                runner_id=self._runner_id,
            )

        payload: dict[str, Any] = {
            "grant": json.loads(canonical_json(grant)),
            "source_digest": source_digest,
            "stage_cwd_rel": stage_cwd_rel,
            "stage_env_overrides": stage_env_overrides,
            "input_files": input_files,
            "inputs_map": inputs_map,
            "output_paths": dict(grant.stage.outputs),
            "metrics_rel": metrics_rel,
            "progress_rel": progress_rel,
        }
        if evaluator is not None:
            payload["evaluator"] = list(evaluator)
        if assigned_devices is not None:
            payload["assigned_devices"] = assigned_devices

        try:
            resp = self._http_json("POST", "/worker/launch", payload)
        except ProtocolError as launch_exc:
            # Deterministic 4xx rejections (400/401/403/404/409) guarantee the worker did not spawn the stage.
            if launch_exc.code in {
                ErrorCode.INVALID_REQUEST, ErrorCode.UNAUTHENTICATED, ErrorCode.RESOURCE_BUSY,
            }:
                if self._allocator is not None:
                    with suppress(ProtocolError):
                        self._allocator.unbind_prelaunch(
                            grant.reservation, grant.invocation_key, grant.fence,
                        )
                launch_exc.never_spawned = True  # type: ignore[attr-defined]
            raise
        return _decode_launch_receipt(resp["receipt"])

    def _apply_synced_files(self, invocation_key: str, resp: Mapping[str, Any]) -> None:
        target = self._load_sync_target(invocation_key)
        if target is None:
            return
        local_cwd = Path(str(target["local_cwd"])).resolve()
        synced = resp.get("synced_files")
        if isinstance(synced, Mapping):
            for rel_path, b64_data in synced.items():
                try:
                    dst = _contained_target(local_cwd, str(rel_path))
                    blob = base64.b64decode(str(b64_data).encode("ascii"))
                    _atomic_write_bytes(dst, blob)
                except (ValueError, OSError):
                    continue
        sync_errors = resp.get("sync_errors")
        if isinstance(sync_errors, Mapping) and sync_errors:
            raw_run_dir = target.get("run_dir")
            err_base = Path(str(raw_run_dir)).resolve() if raw_run_dir else local_cwd.parent
            with suppress(OSError):
                _atomic_write_bytes(err_base / "remote_sync_errors.json", canonical_json(sync_errors))
        prog_b64 = resp.get("progress_b64")
        if isinstance(prog_b64, str) and prog_b64:
            prog_rel = str(resp.get("progress_rel") or target.get("progress_rel") or "PROGRESS.json")
            with suppress(ValueError, OSError):
                dst = _contained_target(local_cwd, prog_rel)
                _atomic_write_bytes(dst, base64.b64decode(prog_b64.encode("ascii")))
        elif isinstance(resp.get("parsed_progress"), Mapping) and resp["parsed_progress"]:
            prog_rel = str(target.get("progress_rel") or "PROGRESS.json")
            with suppress(ValueError, OSError):
                dst = _contained_target(local_cwd, prog_rel)
                _atomic_write_bytes(dst, canonical_json(resp["parsed_progress"]))

    def reconcile(self, lookup: ExecutionLookup) -> ExecutionObservation:
        self._validate_fence(lookup.invocation_key, lookup.fence)
        params = [
            f"store_incarnation_id={quote(lookup.fence.store_incarnation_id, safe='')}",
            f"execution_fence={lookup.fence.execution_fence}",
        ]
        if lookup.native_ref is not None:
            params.append(f"native_id={quote(lookup.native_ref.native_id, safe='')}")
            params.append(f"boot_id={quote(lookup.native_ref.boot_id, safe='')}")
        path = f"/worker/observe/{quote(lookup.invocation_key, safe='')}?" + "&".join(params)
        try:
            resp = self._http_json("GET", path)
        except ProtocolError as exc:
            if exc.code == ErrorCode.EXECUTION_UNKNOWN:
                return ExecutionObservation(lookup.invocation_key, lookup.fence, StageState.UNKNOWN, lookup.native_ref)
            raise
        obs = _decode_observation(resp["observation"])
        ptel_raw = resp.get("process_telemetry")
        if isinstance(ptel_raw, Mapping) and obs.state == StageState.RUNNING:
            with self._lock:
                self._telemetry_cache[lookup.invocation_key] = ProcessTelemetry(
                    int(ptel_raw.get("process_count", 0)),
                    int(ptel_raw.get("rss_bytes", 0)),
                    float(ptel_raw.get("cpu_seconds", 0.0)),
                    float(ptel_raw.get("elapsed_s", 0.0)),
                )
        elif obs.state != StageState.RUNNING:
            with self._lock:
                self._telemetry_cache.pop(lookup.invocation_key, None)
        self._apply_synced_files(lookup.invocation_key, resp)
        if self._allocator is not None:
            target = self._load_sync_target(lookup.invocation_key)
            if target and isinstance(target.get("reservation"), Mapping):
                with suppress(ProtocolError):
                    self._allocator.mark_unknown(
                        ReservationRef(**target["reservation"]),
                        lookup.invocation_key,
                        lookup.fence,
                        obs.state == StageState.UNKNOWN,
                    )
        return obs

    def observe(self, lookup: ExecutionLookup) -> ExecutionObservation:
        """Alias for reconcile() matching worker observe semantics."""
        return self.reconcile(lookup)

    def stop_by_invocation(self, lookup: ExecutionLookup) -> ExecutionObservation:
        """Confirm never_spawned or stop an orphan remote invocation across a lost launch reply."""
        self._validate_fence(lookup.invocation_key, lookup.fence)
        payload: dict[str, Any] = {
            "invocation_key": lookup.invocation_key,
            "fence": json.loads(canonical_json(lookup.fence)),
        }
        if lookup.native_ref is not None:
            payload["native_ref"] = json.loads(canonical_json(lookup.native_ref))
        resp = self._http_json("POST", f"/worker/stop/{quote(lookup.invocation_key, safe='')}", payload)
        return _decode_observation(resp["observation"])

    def prune(
        self,
        *,
        keep_last: int = 4,
        keep_failed: bool = True,
        keep_cas_last: int = 16,
        protected_invocations: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Trigger safe remote cleanup of settled stage-work and unused CAS snapshots."""
        body: dict[str, Any] = {
            "keep_last": int(keep_last),
            "keep_failed": bool(keep_failed),
            "keep_cas_last": int(keep_cas_last),
        }
        if protected_invocations:
            body["protected_invocations"] = [str(inv) for inv in protected_invocations if str(inv).strip()]
        return self._http_json("POST", "/worker/prune", body)

    def telemetry(self, lookup: ExecutionLookup) -> ProcessTelemetry | None:
        self._validate_fence(lookup.invocation_key, lookup.fence)
        with self._lock:
            return self._telemetry_cache.get(lookup.invocation_key)

    def cancel(self, target: ExecutionRef, fence: ExecutionFence) -> CancelReceipt:
        self._validate_fence(target.invocation_key, fence)
        payload = {
            "target": json.loads(canonical_json(target)),
            "fence": json.loads(canonical_json(fence)),
        }
        resp = self._http_json("POST", f"/worker/cancel/{quote(target.invocation_key, safe='')}", payload)
        return _decode_cancel_receipt(resp["receipt"])

    def update_deadline(self, invocation_key: str, fence: ExecutionFence, timeout_s: float) -> bool:
        """Extend the timeout of a running or granted remote stage."""
        if type(timeout_s) not in (int, float) or not isfinite(timeout_s) or float(timeout_s) <= 0:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Extended timeout_s must be finite and positive")
        self._validate_fence(invocation_key, fence)
        payload = {
            "fence": json.loads(canonical_json(fence)),
            "timeout_s": float(timeout_s),
        }
        resp = self._http_json("POST", f"/worker/extend-timeout/{quote(invocation_key, safe='')}", payload)
        return bool(resp.get("updated", False))

    def extend_timeout(self, invocation_key: str, fence: ExecutionFence, timeout_s: float) -> bool:
        """Alias for update_deadline()."""
        return self.update_deadline(invocation_key, fence, timeout_s)

    def read_logs(
        self,
        invocation_key: str,
        *,
        tail: int | None = None,
        offset: int = 0,
        max_bytes: int = 65536,
    ) -> dict[str, Any]:
        """Read bounded logs from the remote worker for invocation_key."""
        params = [f"offset={max(0, int(offset))}", f"max_bytes={max(256, min(262144, int(max_bytes)))}"]
        if tail is not None and int(tail) > 0:
            params.append(f"tail={int(tail)}")
        path = f"/worker/logs/{quote(invocation_key, safe='')}?" + "&".join(params)
        return self._http_json("GET", path)

    def read_log_tail(
        self, invocation_key: str, *, max_bytes: int = 4096, max_lines: int = 20,
    ) -> str | None:
        """Read bounded log tail matching LocalProcessBackend.read_log_tail."""
        try:
            data = self.read_logs(invocation_key, tail=max_lines, offset=0, max_bytes=max_bytes)
        except ProtocolError:
            return None
        text = str(data.get("text") or "")
        return text if text else None


class CompositeComputeBackend:
    """Composite ComputeBackend & InventoryProvider uniting local + 0..N remote HTTP workers."""

    def __init__(
        self,
        *,
        local: LocalProcessBackend | None = None,
        local_inventory: InventoryProvider | None = None,
        workers: Sequence[RemoteHTTPComputeBackend] = (),
        allocator: GangResourceAllocator | None = None,
        state_dir: str | Path,
        store_incarnation: Callable[[], str] | None = None,
        inventory_ttl_s: float = 2.5,
        clock: Callable[[], float] = time.monotonic,
        persist_workers: bool = True,
        default_worker_token: str | None = None,
        default_worker_token_file: str | Path | None = None,
        min_free_disk_gib: float | None = None,
        min_root_free_gib: float | None = None,
        min_shm_free_gib: float | None = None,
        min_state_free_gib: float | None = None,
        scratch_dir: str | Path | None = None,
    ) -> None:
        self._lock = RLock()
        self._local = local
        self._local_inventory = local_inventory
        self._allocator = allocator
        self._store_incarnation = store_incarnation
        self._state_dir = Path(state_dir).resolve()
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._scratch_dir = Path(scratch_dir).resolve() if scratch_dir is not None else None
        self._routes_path = self._state_dir / "remote_routes.json"
        self._workers_path = self._state_dir / "remote_workers.json"
        self._persist_workers = bool(persist_workers)
        self._default_worker_token = default_worker_token.strip() if default_worker_token else None
        self._default_worker_token_file = (
            str(Path(default_worker_token_file).resolve())
            if default_worker_token_file is not None
            else None
        )
        self._inventory_ttl_s = max(0.0, float(inventory_ttl_s))
        self._clock = clock
        self._min_free_disk_gib = float(min_free_disk_gib) if min_free_disk_gib is not None else None
        self._min_root_free_gib = float(min_root_free_gib) if min_root_free_gib is not None else None
        self._min_shm_free_gib = float(min_shm_free_gib) if min_shm_free_gib is not None else None
        self._min_state_free_gib = float(min_state_free_gib) if min_state_free_gib is not None else None
        self._workers: dict[str, RemoteHTTPComputeBackend] = {}
        self._worker_meta: dict[str, dict[str, Any]] = {}
        self._worker_status: dict[str, dict[str, Any]] = {}
        self._health_cache: dict[str, tuple[float, dict[str, Any], list[dict[str, Any]]]] = {}
        self._backoff_state: dict[str, tuple[float, int]] = {}
        self._routes: dict[str, str] = self._load_routes()
        self._exit_listeners: list[Callable[[], None]] = []
        for worker in workers:
            self._workers[worker.host_id] = worker
            self._worker_meta[worker.host_id] = {"host_id": worker.host_id, "url": worker.url}
            self._worker_status[worker.host_id] = {
                "host_id": worker.host_id,
                "url": worker.url,
                "status": "unknown",
                "error": None,
            }
        if self._persist_workers:
            self._restore_persisted_workers()

    @property
    def dynamic_hosts(self) -> bool:
        """Signal GangResourceAllocator that remote worker hosts can join or leave dynamically."""
        with self._lock:
            return bool(self._workers) or self._local is None

    @property
    def single_host_only(self) -> bool:
        """Single stage launches execute on a single host and must not split groups across hosts."""
        with self._lock:
            return bool(self._workers)

    @property
    def local_enabled(self) -> bool:
        return self._local is not None or self._local_inventory is not None

    @property
    def _custody(self) -> Any:
        return getattr(self._local, "_custody", None)

    def _restore_persisted_workers(self) -> None:
        doc = _read(self._workers_path)
        if not isinstance(doc, Mapping) or not isinstance(doc.get("workers"), Sequence):
            return
        for entry in doc["workers"]:
            if not isinstance(entry, Mapping):
                continue
            host_id = str(entry.get("host_id") or "").strip()
            url = str(entry.get("url") or "").strip()
            if not host_id or not url or host_id in self._workers:
                continue
            tok_file = entry.get("token_file") or self._default_worker_token_file
            tok_env = str(entry.get("token_env") or "").strip()
            resolved_token: str | None = None
            if tok_file and Path(str(tok_file)).is_file():
                with suppress(OSError, ValueError):
                    resolved_token = load_worker_token(token_file=str(tok_file), env_fallback=False)
            if not resolved_token and tok_env:
                env_val = os.environ.get(tok_env, "").strip()
                if env_val:
                    resolved_token = env_val
            if not resolved_token and self._default_worker_token:
                resolved_token = self._default_worker_token
            if not resolved_token:
                with suppress(ValueError):
                    resolved_token = load_worker_token(env_fallback=True)
            if not resolved_token:
                _LOG.warning("Skipping persisted worker %s (%s): no token source available", host_id, url)
                continue
            with suppress(ValueError):
                w_backend = RemoteHTTPComputeBackend(
                    url=url,
                    token=resolved_token,
                    host_id=host_id,
                    allocator=self._allocator,
                    store_incarnation=self._store_incarnation,
                    state_dir=self._state_dir / "remote-workers" / host_id,
                    scratch_dir=self._scratch_dir,
                )
                self._workers[host_id] = w_backend
                meta_row: dict[str, Any] = {"host_id": host_id, "url": w_backend.url}
                if tok_file:
                    meta_row["token_file"] = str(tok_file)
                if tok_env:
                    meta_row["token_env"] = tok_env
                self._worker_meta[host_id] = meta_row
                self._worker_status[host_id] = {
                    "host_id": host_id,
                    "url": w_backend.url,
                    "status": "unknown",
                    "error": None,
                }

    def _persist_workers_registry(self) -> None:
        if not self._persist_workers:
            return
        entries: list[dict[str, Any]] = []
        for host_id in sorted(self._workers):
            meta = dict(self._worker_meta.get(host_id) or {
                "host_id": host_id,
                "url": self._workers[host_id].url,
            })
            # Guarantee no raw token is ever written to disk!
            meta.pop("token", None)
            entries.append(meta)
        with suppress(OSError):
            _atomic_write_bytes(
                self._workers_path,
                canonical_json({"schema": "looplab.remote-workers/v1", "workers": entries}),
                mode=0o600,
            )

    def invalidate_host_cache(self, host_id: str | None = None) -> None:
        """Invalidate TTL health cache (and backoff) for one host_id or all remote hosts."""
        with self._lock:
            if host_id is None:
                self._health_cache.clear()
                self._backoff_state.clear()
            else:
                self._health_cache.pop(host_id, None)
                self._backoff_state.pop(host_id, None)

    def attach_local(self, local: LocalProcessBackend) -> None:
        """Attach the local process backend after two-phase allocator construction."""
        with self._lock:
            self._local = local
            if (
                getattr(local, "_disk_health_provider", None) is None
                and any(
                    v is not None
                    for v in (
                        self._min_root_free_gib,
                        self._min_shm_free_gib,
                        self._min_state_free_gib,
                        self._min_free_disk_gib,
                    )
                )
            ):
                local._disk_health_provider = self.local_disk_health
            for cb in self._exit_listeners:
                local.add_exit_listener(cb)

    def attach_allocator(self, allocator: GangResourceAllocator) -> None:
        """Attach the shared GangResourceAllocator to composite and all registered workers."""
        with self._lock:
            self._allocator = allocator
            for worker in self._workers.values():
                worker._allocator = allocator

    def add_exit_listener(self, callback: Callable[[], None]) -> None:
        """Register fast wake callback on local exit events."""
        with self._lock:
            if callable(callback) and callback not in self._exit_listeners:
                self._exit_listeners.append(callback)
                if self._local is not None:
                    self._local.add_exit_listener(callback)

    def _load_routes(self) -> dict[str, str]:
        data = _read(self._routes_path)
        if isinstance(data, Mapping) and isinstance(data.get("routes"), Mapping):
            return {str(k): str(v) for k, v in data["routes"].items()}
        return {}

    def _persist_routes(self) -> None:
        _write(self._routes_path, {"routes": dict(self._routes)})

    def _set_route(self, invocation_key: str, host_id: str) -> None:
        with self._lock:
            if self._routes.get(invocation_key) != host_id:
                self._routes[invocation_key] = host_id
                self._persist_routes()

    def route_for(self, invocation_key: str) -> str | None:
        """Return the host_id assigned to invocation_key, if recorded."""
        with self._lock:
            return self._routes.get(invocation_key)

    def has_route(self, invocation_key: str) -> bool:
        """Return True if invocation_key is routed to a remote worker."""
        route = self.route_for(invocation_key)
        return route is not None and route != "local"

    def _build_worker_status(
        self, host_id: str, worker: RemoteHTTPComputeBackend, health: Mapping[str, Any],
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        inv = _normalize_worker_inventory(health.get("inventory", ()), host_id)
        accels = sum(1 for row in inv if row.get("kind") == "accelerator")
        pressure = dict(health.get("pressure") or {})
        by_path = dict(health.get("disk_free_gib_by_path") or {})
        disk_free = health.get("disk_free_gib")
        blocked = pressure.get("admitting") is False or pressure.get("disk_pressure") is True
        if self._min_free_disk_gib is not None:
            if type(disk_free) in (int, float) and float(disk_free) < self._min_free_disk_gib:
                blocked = True
            for p_free in by_path.values():
                if type(p_free) in (int, float) and float(p_free) < self._min_free_disk_gib:
                    blocked = True
        if blocked:
            pressure["disk_pressure"] = True
            pressure["admitting"] = False
            pressure["disk_pressure_warning"] = True
            for row in inv:
                if row.get("kind") == "cpu":
                    row["disk_pressure"] = True
                    row["admitting"] = False
        info: dict[str, Any] = {
            "host_id": host_id,
            "url": worker.url,
            "status": "online",
            "error": None,
            "inventory_count": len(inv),
            "accelerators": accels,
            "active_stages": int(health.get("active_stages", 0)),
            "disk_free_gib": disk_free,
            "disk_free_gib_by_path": by_path,
            "disks": dict(health.get("disks") or {}),
            "pressure": pressure,
            "gpu_telemetry": list(health.get("gpu_telemetry") or ()),
            "version": health.get("version"),
            "last_seen_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        return info, inv

    def _poll_worker_cached(
        self, host_id: str, worker: RemoteHTTPComputeBackend, *, force_refresh: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        now = self._clock()
        if not force_refresh:
            with self._lock:
                cached = self._health_cache.get(host_id)
                if cached is not None and self._inventory_ttl_s > 0.0 and (now - cached[0]) < self._inventory_ttl_s:
                    return dict(cached[1]), [dict(r) for r in cached[2]]
                backoff = self._backoff_state.get(host_id)
                if backoff is not None and now < backoff[0]:
                    prev_st = dict(self._worker_status.get(host_id, {
                        "host_id": host_id, "url": worker.url, "status": "offline", "error": "circuit_breaker_backoff",
                    }))
                    return prev_st, []
        try:
            health = worker.health()
            info, inv = self._build_worker_status(host_id, worker, health)
            now_done = self._clock()
            with self._lock:
                self._worker_status[host_id] = info
                self._health_cache[host_id] = (now_done, info, inv)
                self._backoff_state.pop(host_id, None)
            return dict(info), [dict(r) for r in inv]
        except (ProtocolError, OSError) as exc:
            msg = exc.detail.message if isinstance(exc, ProtocolError) else str(exc)
            _LOG.warning("Remote worker %s (%s) is offline: %s", host_id, worker.url, msg)
            now_err = self._clock()
            with self._lock:
                prev_fails = self._backoff_state.get(host_id, (0.0, 0))[1]
                next_fails = prev_fails + 1
                delay = 5.0 if next_fails == 1 else (15.0 if next_fails == 2 else 30.0)
                if self._inventory_ttl_s > 0.0:
                    self._backoff_state[host_id] = (now_err + delay, next_fails)
                self._health_cache.pop(host_id, None)
                prev = dict(self._worker_status.get(host_id, {"host_id": host_id, "url": worker.url}))
                prev["status"] = "offline"
                prev["error"] = msg
                self._worker_status[host_id] = prev
            return prev, []

    def register_worker(
        self,
        url: str,
        token: str,
        host_id: str,
        *,
        verify: bool = False,
        token_file: str | Path | None = None,
        token_env: str | None = None,
    ) -> dict[str, Any]:
        """Thread-safely register or update a remote HTTP worker and persist metadata without secrets."""
        clean_id = validate_host_id(host_id)
        if clean_id == "local":
            raise ValueError("Remote worker host_id cannot be 'local'")
        worker = RemoteHTTPComputeBackend(
            url=url,
            token=token,
            host_id=clean_id,
            allocator=self._allocator,
            store_incarnation=self._store_incarnation,
            state_dir=self._state_dir / "remote-workers" / clean_id,
            scratch_dir=self._scratch_dir,
        )
        status_info: dict[str, Any] = {
            "host_id": clean_id,
            "url": worker.url,
            "status": "registered",
            "error": None,
            "inventory_count": 0,
            "accelerators": 0,
            "active_stages": 0,
            "disk_free_gib": None,
            "version": None,
            "last_seen_utc": None,
        }
        cached_inv: list[dict[str, Any]] | None = None
        try:
            health = worker.health()
            status_info, cached_inv = self._build_worker_status(clean_id, worker, health)
        except ProtocolError as exc:
            if verify or exc.code == ErrorCode.UNAUTHENTICATED:
                raise
            status_info["status"] = "offline"
            status_info["error"] = exc.detail.message
            _LOG.warning("Registered remote worker %s (%s) while offline: %s", clean_id, worker.url, exc)
        meta_row: dict[str, Any] = {"host_id": clean_id, "url": worker.url}
        eff_tok_file = str(Path(token_file).resolve()) if token_file is not None else self._default_worker_token_file
        if eff_tok_file:
            meta_row["token_file"] = eff_tok_file
        elif token_env:
            meta_row["token_env"] = str(token_env)
        elif os.environ.get("LOOPLAB_REMOTE_WORKER_TOKEN"):
            meta_row["token_env"] = "LOOPLAB_REMOTE_WORKER_TOKEN"
        elif os.environ.get("LOOPLAB_WORKER_TOKEN"):
            meta_row["token_env"] = "LOOPLAB_WORKER_TOKEN"
        with self._lock:
            self._workers[clean_id] = worker
            self._worker_meta[clean_id] = meta_row
            self._worker_status[clean_id] = dict(status_info)
            self._backoff_state.pop(clean_id, None)
            if cached_inv is not None:
                self._health_cache[clean_id] = (self._clock(), dict(status_info), cached_inv)
            else:
                self._health_cache.pop(clean_id, None)
            self._persist_workers_registry()
        return dict(status_info)

    def unregister_worker(self, host_id: str) -> bool:
        """Thread-safely remove a remote worker by host_id."""
        with self._lock:
            removed = self._workers.pop(host_id, None) is not None
            self._worker_meta.pop(host_id, None)
            self._worker_status.pop(host_id, None)
            self._health_cache.pop(host_id, None)
            self._backoff_state.pop(host_id, None)
            if removed:
                self._persist_workers_registry()
            return removed

    def list_workers(self, *, refresh: bool = True) -> list[dict[str, Any]]:
        """List registered remote workers and their health summaries (never exposing tokens)."""
        with self._lock:
            snapshot = list(sorted(self._workers.items()))
        if not snapshot:
            return []
        if not refresh:
            with self._lock:
                return [
                    dict(self._worker_status.get(host_id, {
                        "host_id": host_id, "url": worker.url, "status": "unknown", "error": None,
                    }))
                    for host_id, worker in snapshot
                ]
        if len(snapshot) >= 2:
            with ThreadPoolExecutor(max_workers=min(8, len(snapshot))) as pool_exec:
                futs = [
                    pool_exec.submit(self._poll_worker_cached, host_id, worker, force_refresh=True)
                    for host_id, worker in snapshot
                ]
                return [f.result()[0] for f in futs]
        host_id, worker = snapshot[0]
        info, _ = self._poll_worker_cached(host_id, worker, force_refresh=True)
        return [info]

    def list_workers_cached(self) -> list[dict[str, Any]]:
        """List registered remote workers using the 2.5s TTL health cache (polling only if expired)."""
        with self._lock:
            snapshot = list(sorted(self._workers.items()))
        if not snapshot:
            return []
        if len(snapshot) >= 2:
            with ThreadPoolExecutor(max_workers=min(8, len(snapshot))) as pool_exec:
                futs = [
                    pool_exec.submit(self._poll_worker_cached, host_id, worker, force_refresh=False)
                    for host_id, worker in snapshot
                ]
                return [f.result()[0] for f in futs]
        host_id, worker = snapshot[0]
        info, _ = self._poll_worker_cached(host_id, worker, force_refresh=False)
        return [info]

    def local_disk_health(self) -> dict[str, Any]:
        """Evaluate local host disk pressure thresholds on /, /dev/shm, and state_dir."""
        reasons: list[str] = []
        disks: dict[str, float] = {}
        root_low = False
        shm_low = False
        state_low = False
        if self._min_root_free_gib is not None:
            with suppress(OSError):
                root_free = round(shutil.disk_usage(Path("/")).free / (1024**3), 2)
                disks["root"] = root_free
                if root_free < self._min_root_free_gib:
                    root_low = True
                    reasons.append(f"root '/' low: {root_free} GiB < {self._min_root_free_gib} GiB")
        shm_path = Path("/dev/shm")
        if self._min_shm_free_gib is not None and shm_path.exists():
            with suppress(OSError):
                shm_free = round(shutil.disk_usage(shm_path).free / (1024**3), 2)
                disks["shm"] = shm_free
                if shm_free < self._min_shm_free_gib:
                    shm_low = True
                    reasons.append(f"shm '/dev/shm' low: {shm_free} GiB < {self._min_shm_free_gib} GiB")
        if self._min_state_free_gib is not None or self._min_free_disk_gib is not None:
            with suppress(OSError):
                state_free = round(shutil.disk_usage(self._state_dir).free / (1024**3), 2)
                disks["state_dir"] = state_free
                if self._min_state_free_gib is not None and state_free < self._min_state_free_gib:
                    state_low = True
                    reasons.append(f"state_dir low: {state_free} GiB < {self._min_state_free_gib} GiB")
                if self._min_free_disk_gib is not None and state_free < self._min_free_disk_gib:
                    state_low = True
                    reasons.append(f"state_dir low: {state_free} GiB < {self._min_free_disk_gib} GiB")
        blocked = bool(root_low or shm_low or state_low or reasons)
        return {
            "disk_pressure": blocked,
            "admitting": not blocked,
            "root_low": root_low,
            "shm_low": shm_low,
            "state_low": state_low,
            "reasons": reasons,
            "disks": disks,
        }

    def local_resources(self, pool: PoolRef) -> tuple[JSONMap, ...]:
        """Return strictly local host inventory without querying any remote workers."""
        if self._local_inventory is None:
            return ()
        rows = [dict(r) for r in self._local_inventory.resources(pool)]
        health = self.local_disk_health()
        if health["disk_pressure"]:
            for row in rows:
                if row.get("kind") == "cpu":
                    row["disk_pressure"] = True
                    row["admitting"] = False
                    row["disk_pressure_reasons"] = tuple(health["reasons"])
        return tuple(rows)

    def resources_for_host(self, pool: PoolRef, host_id: str) -> tuple[JSONMap, ...]:
        """Return physical inventory strictly for one host_id (avoiding cross-host HTTP calls)."""
        if host_id == "local":
            return self.local_resources(pool)
        with self._lock:
            worker = self._workers.get(host_id)
        if worker is None:
            return ()
        _, inv = self._poll_worker_cached(host_id, worker, force_refresh=False)
        return tuple(inv)

    def resources(self, pool: PoolRef) -> tuple[JSONMap, ...]:
        """Implement InventoryProvider by merging healthy local + TTL-cached remote host inventories."""
        rows: list[JSONMap] = list(self.local_resources(pool))
        with self._lock:
            workers = list(sorted(self._workers.items()))
        if len(workers) >= 2:
            with ThreadPoolExecutor(max_workers=min(8, len(workers))) as pool_exec:
                futs = [
                    pool_exec.submit(self._poll_worker_cached, host_id, worker, force_refresh=False)
                    for host_id, worker in workers
                ]
                for fut in futs:
                    rows.extend(fut.result()[1])
        elif len(workers) == 1:
            host_id, worker = workers[0]
            _, inv = self._poll_worker_cached(host_id, worker, force_refresh=False)
            rows.extend(inv)
        return tuple(rows)

    def inventory(self, pool: PoolRef | None = None) -> tuple[JSONMap, ...]:
        """Return fresh merged inventory across all healthy hosts."""
        self.invalidate_host_cache()
        return self.resources(pool or PoolRef("local"))

    def capabilities(self) -> ComputeCapabilities:
        backends: list[str] = []
        vendors: set[AcceleratorVendor] = {AcceleratorVendor.CPU}
        features: set[str] = {
            "process_session", "durable_custody", "timeout", "extend_timeout", "same_node_groups",
        }
        if self._local is not None:
            local_caps = self._local.capabilities()
            backends.extend(local_caps.backends)
            vendors.update(AcceleratorVendor(v) for v in local_caps.accelerator_vendors)
            features.update(local_caps.features)
        with self._lock:
            workers = list(self._workers.values())
        if workers:
            backends.append("remote-http")
            features.add("remote_worker")
            for worker in workers:
                caps = worker.capabilities()
                vendors.update(AcceleratorVendor(v) for v in caps.accelerator_vendors)
        if not backends:
            backends.append("composite-empty")
        return ComputeCapabilities(
            tuple(dict.fromkeys(backends)),
            tuple(sorted(vendors)),
            tuple(sorted(features)),
        )

    def _resolve_launch_host(self, grant: ExecutionGrant) -> str:
        existing = self.route_for(grant.invocation_key)
        if existing is not None:
            return existing
        if self._allocator is not None:
            resources = self._allocator.leased_resources(grant.reservation)
            nodes = {str(row["node"]) for row in resources}
            if len(nodes) > 1:
                raise ProtocolError(
                    ErrorCode.ISOLATION_UNENFORCEABLE,
                    f"Single stage cannot span multiple hosts: {sorted(nodes)}",
                )
            if len(nodes) == 1:
                return next(iter(nodes))
        if grant.stage.resources.host_id:
            return grant.stage.resources.host_id
        if self._local is not None:
            return "local"
        with self._lock:
            if len(self._workers) == 1:
                return next(iter(self._workers))
            for host_id, info in sorted(self._worker_status.items()):
                if info.get("status") == "online" and host_id in self._workers:
                    return host_id
            if self._workers:
                return sorted(self._workers)[0]
        raise ProtocolError(ErrorCode.RESOURCE_BUSY, "No local or remote compute host available", retryable=True)

    def _backend_for_host(self, host_id: str) -> LocalProcessBackend | RemoteHTTPComputeBackend:
        if host_id == "local":
            if self._local is None:
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "Local compute is disabled")
            return self._local
        with self._lock:
            worker = self._workers.get(host_id)
        if worker is None:
            raise ProtocolError(
                ErrorCode.EXECUTION_UNKNOWN, f"Remote worker host {host_id!r} is not registered", retryable=True,
            )
        return worker

    def _backend_for_invocation(self, invocation_key: str) -> LocalProcessBackend | RemoteHTTPComputeBackend | None:
        host_id = self.route_for(invocation_key)
        if host_id is not None:
            if host_id == "local":
                return self._local
            with self._lock:
                return self._workers.get(host_id)
        if self._local is not None:
            return self._local
        with self._lock:
            if len(self._workers) == 1:
                return next(iter(self._workers.values()))
        return None

    def launch(self, grant: ExecutionGrant) -> LaunchReceipt:
        host_id = self._resolve_launch_host(grant)
        backend = self._backend_for_host(host_id)
        self._set_route(grant.invocation_key, host_id)
        if host_id != "local":
            self.invalidate_host_cache(host_id)
        return backend.launch(grant)

    def launch_prepared(
        self,
        grant: ExecutionGrant,
        cwd: Path,
        environment: dict[str, str],
        *,
        evaluator: tuple[str, ...] | None = None,
    ) -> LaunchReceipt:
        """Route a prepared stage launch to its reserved host (local or remote)."""
        host_id = self._resolve_launch_host(grant)
        backend = self._backend_for_host(host_id)
        self._set_route(grant.invocation_key, host_id)
        if host_id != "local":
            self.invalidate_host_cache(host_id)
        return backend.launch_prepared(grant, cwd, environment, evaluator=evaluator)

    def reconcile(self, lookup: ExecutionLookup) -> ExecutionObservation:
        backend = self._backend_for_invocation(lookup.invocation_key)
        if backend is None:
            return ExecutionObservation(lookup.invocation_key, lookup.fence, StageState.UNKNOWN, lookup.native_ref)
        return backend.reconcile(lookup)

    def observe(self, lookup: ExecutionLookup) -> ExecutionObservation:
        """Alias for reconcile()."""
        return self.reconcile(lookup)

    def stop_by_invocation(self, lookup: ExecutionLookup) -> ExecutionObservation:
        """Stop or confirm never_spawned on whichever host routed invocation_key."""
        backend = self._backend_for_invocation(lookup.invocation_key)
        if isinstance(backend, RemoteHTTPComputeBackend):
            return backend.stop_by_invocation(lookup)
        if isinstance(backend, LocalProcessBackend):
            return backend._stop_by_invocation(lookup)
        return ExecutionObservation(lookup.invocation_key, lookup.fence, StageState.UNKNOWN, lookup.native_ref)

    def prune_workers(
        self,
        *,
        keep_last: int = 4,
        keep_failed: bool = True,
        keep_cas_last: int = 16,
        protected_invocations: Sequence[str] = (),
    ) -> dict[str, dict[str, Any]]:
        """Trigger best-effort stage-work and CAS pruning across all registered remote workers."""
        with self._lock:
            workers = list(sorted(self._workers.items()))
        results: dict[str, dict[str, Any]] = {}
        for host_id, worker in workers:
            try:
                results[host_id] = worker.prune(
                    keep_last=keep_last,
                    keep_failed=keep_failed,
                    keep_cas_last=keep_cas_last,
                    protected_invocations=protected_invocations,
                )
            except (ProtocolError, OSError) as exc:
                msg = exc.detail.message if isinstance(exc, ProtocolError) else str(exc)
                results[host_id] = {"ok": False, "host_id": host_id, "error": msg}
        return results

    def cancel(self, target: ExecutionRef, fence: ExecutionFence) -> CancelReceipt:
        host_id = self.route_for(target.invocation_key)
        backend = self._backend_for_invocation(target.invocation_key)
        if backend is None:
            return CancelReceipt(True)
        receipt = backend.cancel(target, fence)
        if host_id and host_id != "local":
            self.invalidate_host_cache(host_id)
        return receipt

    def update_deadline(self, invocation_key: str, fence: ExecutionFence, timeout_s: float) -> bool:
        """Proxy live timeout extension to the host owning invocation_key."""
        backend = self._backend_for_invocation(invocation_key)
        if backend is None:
            return False
        return backend.update_deadline(invocation_key, fence, timeout_s)

    def extend_timeout(self, invocation_key: str, fence: ExecutionFence, timeout_s: float) -> bool:
        """Alias for update_deadline()."""
        return self.update_deadline(invocation_key, fence, timeout_s)

    def read_logs(
        self,
        invocation_key: str,
        *,
        tail: int | None = None,
        offset: int = 0,
        max_bytes: int = 65536,
    ) -> dict[str, Any] | None:
        """Read logs transparently from whichever host (remote or local) ran invocation_key."""
        backend = self._backend_for_invocation(invocation_key)
        if isinstance(backend, RemoteHTTPComputeBackend):
            try:
                return backend.read_logs(invocation_key, tail=tail, offset=offset, max_bytes=max_bytes)
            except ProtocolError:
                return None
        if isinstance(backend, LocalProcessBackend):
            text = backend.read_log_tail(
                invocation_key, max_bytes=max_bytes, max_lines=tail if tail is not None else 0,
            )
            if text is None:
                return None
            size = len(text.encode("utf-8"))
            return {
                "ok": True,
                "invocation_key": invocation_key,
                "offset": 0,
                "next_offset": size,
                "size_bytes": size,
                "truncated": False,
                "last_log_age_s": None,
                "text": text,
            }
        return None

    def read_log_tail(
        self, invocation_key: str, *, max_bytes: int = 4096, max_lines: int = 20,
    ) -> str | None:
        """Read bounded log tail matching LocalProcessBackend.read_log_tail."""
        backend = self._backend_for_invocation(invocation_key)
        if backend is None:
            return None
        return backend.read_log_tail(invocation_key, max_bytes=max_bytes, max_lines=max_lines)

    def telemetry(self, lookup: ExecutionLookup) -> ProcessTelemetry | None:
        """Forward local or cached remote process telemetry for invocation_key."""
        backend = self._backend_for_invocation(lookup.invocation_key)
        if isinstance(backend, (LocalProcessBackend, RemoteHTTPComputeBackend)):
            return backend.telemetry(lookup)
        return None

    def recover_orphans(self, *, reap: bool = False) -> tuple[ExecutionObservation, ...]:
        """Delegate orphan recovery to the local process backend if enabled."""
        if self._local is not None:
            return self._local.recover_orphans(reap=reap)
        return ()


__all__ = [
    "CompositeComputeBackend",
    "MAX_INPUT_FILES_BYTES",
    "MAX_OUTPUT_FILE_BYTES",
    "RemoteHTTPComputeBackend",
    "WorkerHTTPApp",
    "WorkerHTTPServer",
    "load_worker_token",
    "serve_worker",
    "validate_host_id",
]
