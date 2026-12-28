"""Native HTTP remote worker daemon, remote compute backend, and multi-host composite backend."""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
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

from .accelerators import (
    AcceleratorVendor, CPUProvider, InventoryProvider, LocalInventoryProvider, normalize_vendor,
)
from .allocator import GangResourceAllocator, _requirements
from .local_process import LocalProcessBackend, ProcessTelemetry, _check_grant, _read, _unknown, _write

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


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> int:
    """Safely extract a tar or tar.gz archive into dest_dir, rejecting any traversal or special files."""
    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    extracted = 0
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
            target_path = dest_resolved / posix.as_posix()
            if member.isdir():
                target_path.mkdir(parents=True, exist_ok=True)
            elif member.isreg():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, target_path.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=262144)
                mode = 0o755 if (member.mode & 0o111) else 0o644
                with suppress(OSError):
                    target_path.chmod(mode)
                extracted += 1
            elif member.issym():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if target_path.exists() or target_path.is_symlink():
                    target_path.unlink()
                os.symlink(member.linkname, target_path)
                extracted += 1
            elif member.islnk():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                link_src = dest_resolved / PurePosixPath(member.linkname).as_posix()
                if target_path.exists() or target_path.is_symlink():
                    target_path.unlink()
                os.link(link_src, target_path)
                extracted += 1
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


def _collect_synced_files(
    cwd: Path,
    outputs: Mapping[str, str],
    metrics_rel: str | None,
    *,
    max_file_bytes: int = MAX_OUTPUT_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_SYNC_BYTES,
) -> dict[str, str]:
    """Collect declared outputs and standard result/metrics JSON files <= max_file_bytes."""
    synced: dict[str, str] = {}
    total = 0
    cwd_resolved = cwd.resolve()

    def _add_file(file_path: Path) -> None:
        nonlocal total
        try:
            if file_path.is_symlink() or not file_path.is_file():
                return
            resolved = file_path.resolve()
            if not resolved.is_relative_to(cwd_resolved):
                return
            rel = resolved.relative_to(cwd_resolved).as_posix()
            if rel in synced:
                return
            size = resolved.stat().st_size
            if size > max_file_bytes or total + size > max_total_bytes:
                return
            raw = resolved.read_bytes()
            if len(raw) > max_file_bytes or total + len(raw) > max_total_bytes:
                return
            synced[rel] = base64.b64encode(raw).decode("ascii")
            total += len(raw)
        except OSError:
            return

    if metrics_rel:
        with suppress(ValueError):
            _add_file(_contained_target(cwd_resolved, metrics_rel))
    for std_name in _STANDARD_RESULT_FILES:
        _add_file(cwd_resolved / std_name)
    for rel_out in outputs.values():
        try:
            target = _contained_target(cwd_resolved, rel_out)
        except ValueError:
            continue
        if target.is_symlink():
            continue
        if target.is_file():
            _add_file(target)
        elif target.is_dir():
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames.sort()
                base = Path(dirpath)
                for fname in sorted(filenames):
                    _add_file(base / fname)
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
        term_grace_s: float = 0.5,
        max_snapshot_bytes: int = MAX_SNAPSHOT_BYTES,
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
        self.inventory_provider = (
            inventory_provider
            if inventory_provider is not None
            else LocalInventoryProvider(cpu=CPUProvider(node=self.host_id))
        )
        self.backend = LocalProcessBackend(self.processes_dir, term_grace_s=term_grace_s)
        self.max_snapshot_bytes = int(max_snapshot_bytes)
        self._cas_lock = Lock()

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

    def handle_health(self) -> tuple[int, dict[str, Any]]:
        """Handle GET /worker/health."""
        from looplab import __version__ as ll_version

        raw_rows = self.inventory_provider.resources(PoolRef(self.host_id))
        inventory = _normalize_worker_inventory(raw_rows, self.host_id)
        usage = shutil.disk_usage(self.state_dir)
        disk_free_gib = round(usage.free / (1024**3), 2)
        return HTTPStatus.OK, {
            "ok": True,
            "host_id": self.host_id,
            "version": ll_version,
            "inventory": inventory,
            "active_stages": self._active_stage_count(),
            "disk_free_gib": disk_free_gib,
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
        """Validate and extract an uploaded tar/tar.gz snapshot into CAS."""
        try:
            clean = _validate_digest(digest)
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
        with self._cas_lock:
            if self.snapshot_exists(clean):
                return HTTPStatus.OK, {"ok": True, "digest": clean, "cached": True}
            target_dir = self.cas_dir / clean
            ready_marker = self.cas_dir / f"{clean}.ready"
            extract_dir = self.cas_dir / f".extract-{clean}-{uuid4().hex}"
            try:
                file_count = _safe_extract_tar(tar_path, extract_dir)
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

        stage_root = self._stage_root(grant.invocation_key)
        work_dir = stage_root / "work"
        inputs_dir = stage_root / "inputs"

        try:
            if not work_dir.exists():
                stage_root.mkdir(parents=True, exist_ok=True)
                if source_digest:
                    clean_digest = _validate_digest(str(source_digest))
                    if not self.snapshot_exists(clean_digest):
                        return HTTPStatus.NOT_FOUND, {
                            "ok": False, "error": f"Snapshot {clean_digest} not found on worker",
                        }
                    shutil.copytree(self.cas_dir / clean_digest, work_dir, symlinks=True)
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

            effective_env: dict[str, str] = {
                str(k): str(v) for k, v in raw_env_overrides.items()
            }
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
        stage_root = self._stage_root(invocation_key)
        meta = _read(stage_root / "meta.json")
        if isinstance(meta, Mapping):
            cwd = Path(str(meta.get("cwd") or (stage_root / "work")))
            outputs_map = meta.get("outputs") if isinstance(meta.get("outputs"), Mapping) else {}
            metrics_rel = str(meta.get("metrics_rel") or "metrics.json")
            progress_rel = str(meta.get("progress_rel") or "PROGRESS.json")
            if obs.state in {StageState.SUCCEEDED, StageState.FAILED} and cwd.is_dir():
                body["synced_files"] = _collect_synced_files(cwd, outputs_map, metrics_rel)
                body["metrics_rel"] = metrics_rel
            elif obs.state == StageState.RUNNING and cwd.is_dir():
                with suppress(ValueError, OSError):
                    prog_path = _contained_target(cwd, progress_rel)
                    if prog_path.is_file() and not prog_path.is_symlink():
                        raw_prog = prog_path.read_bytes()
                        if len(raw_prog) <= MAX_PROGRESS_BYTES:
                            body["progress_b64"] = base64.b64encode(raw_prog).decode("ascii")
                            body["progress_rel"] = progress_rel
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
    term_grace_s: float = 0.5,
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
        with tempfile.TemporaryDirectory(prefix="looplab-snap-") as tmp:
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
            self._allocator.bind_execution(
                grant.reservation,
                grant.invocation_key,
                grant.fence,
                grant.stage.resources,
                runner_id=self._runner_id,
            )
            assigned_devices = [{**dict(row), "node": "local"} for row in devices]

        run_dir: Path | None = None
        stage_env_overrides: dict[str, str] = {}
        metrics_rel = "metrics.json"
        progress_rel = "PROGRESS.json"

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
            for key, val in env_in.items():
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
            "metrics_rel": metrics_rel,
            "progress_rel": progress_rel,
            "outputs": dict(grant.stage.outputs),
            "reservation": json.loads(canonical_json(grant.reservation)),
        })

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

        resp = self._http_json("POST", "/worker/launch", payload)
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
        prog_b64 = resp.get("progress_b64")
        if isinstance(prog_b64, str) and prog_b64:
            prog_rel = str(resp.get("progress_rel") or target.get("progress_rel") or "PROGRESS.json")
            with suppress(ValueError, OSError):
                dst = _contained_target(local_cwd, prog_rel)
                _atomic_write_bytes(dst, base64.b64decode(prog_b64.encode("ascii")))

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
    ) -> None:
        self._lock = RLock()
        self._local = local
        self._local_inventory = local_inventory
        self._allocator = allocator
        self._store_incarnation = store_incarnation
        self._state_dir = Path(state_dir).resolve()
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._routes_path = self._state_dir / "remote_routes.json"
        self._workers: dict[str, RemoteHTTPComputeBackend] = {}
        self._worker_status: dict[str, dict[str, Any]] = {}
        self._routes: dict[str, str] = self._load_routes()
        self._exit_listeners: list[Callable[[], None]] = []
        for worker in workers:
            self._workers[worker.host_id] = worker
            self._worker_status[worker.host_id] = {
                "host_id": worker.host_id,
                "url": worker.url,
                "status": "unknown",
                "error": None,
            }

    @property
    def dynamic_hosts(self) -> bool:
        """Signal GangResourceAllocator that remote worker hosts can join or leave dynamically."""
        with self._lock:
            return bool(self._workers) or self._local is None

    @property
    def local_enabled(self) -> bool:
        return self._local is not None or self._local_inventory is not None

    @property
    def _custody(self) -> Any:
        return getattr(self._local, "_custody", None)

    def attach_local(self, local: LocalProcessBackend) -> None:
        """Attach the local process backend after two-phase allocator construction."""
        with self._lock:
            self._local = local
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

    def register_worker(
        self,
        url: str,
        token: str,
        host_id: str,
        *,
        verify: bool = False,
    ) -> dict[str, Any]:
        """Thread-safely register or update a remote HTTP worker."""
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
        try:
            health = worker.health()
            inv = health.get("inventory", ())
            accels = sum(1 for row in inv if isinstance(row, Mapping) and row.get("kind") == "accelerator")
            status_info.update({
                "status": "online",
                "error": None,
                "inventory_count": len(inv),
                "accelerators": accels,
                "active_stages": int(health.get("active_stages", 0)),
                "disk_free_gib": health.get("disk_free_gib"),
                "version": health.get("version"),
                "last_seen_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
        except ProtocolError as exc:
            if verify or exc.code == ErrorCode.UNAUTHENTICATED:
                raise
            status_info["status"] = "offline"
            status_info["error"] = exc.detail.message
            _LOG.warning("Registered remote worker %s (%s) while offline: %s", clean_id, worker.url, exc)
        with self._lock:
            self._workers[clean_id] = worker
            self._worker_status[clean_id] = dict(status_info)
        return dict(status_info)

    def unregister_worker(self, host_id: str) -> bool:
        """Thread-safely remove a remote worker by host_id."""
        with self._lock:
            removed = self._workers.pop(host_id, None) is not None
            self._worker_status.pop(host_id, None)
            return removed

    def list_workers(self, *, refresh: bool = True) -> list[dict[str, Any]]:
        """List registered remote workers and their health summaries (never exposing tokens)."""
        with self._lock:
            snapshot = list(sorted(self._workers.items()))
        results: list[dict[str, Any]] = []
        for host_id, worker in snapshot:
            if refresh:
                try:
                    health = worker.health()
                    inv = health.get("inventory", ())
                    accels = sum(1 for row in inv if isinstance(row, Mapping) and row.get("kind") == "accelerator")
                    info: dict[str, Any] = {
                        "host_id": host_id,
                        "url": worker.url,
                        "status": "online",
                        "error": None,
                        "inventory_count": len(inv),
                        "accelerators": accels,
                        "active_stages": int(health.get("active_stages", 0)),
                        "disk_free_gib": health.get("disk_free_gib"),
                        "version": health.get("version"),
                        "last_seen_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                    with self._lock:
                        self._worker_status[host_id] = info
                except ProtocolError as exc:
                    with self._lock:
                        prev = dict(self._worker_status.get(host_id, {"host_id": host_id, "url": worker.url}))
                        prev["status"] = "offline"
                        prev["error"] = exc.detail.message
                        self._worker_status[host_id] = prev
                        info = dict(prev)
            else:
                with self._lock:
                    info = dict(self._worker_status.get(host_id, {
                        "host_id": host_id, "url": worker.url, "status": "unknown", "error": None,
                    }))
            results.append(info)
        return results

    def resources(self, pool: PoolRef) -> tuple[JSONMap, ...]:
        """Implement InventoryProvider by merging healthy local + remote host inventories."""
        rows: list[JSONMap] = []
        if self._local_inventory is not None:
            rows.extend(self._local_inventory.resources(pool))
        with self._lock:
            workers = list(sorted(self._workers.items()))
        for host_id, worker in workers:
            try:
                health = worker.health()
                inv = _normalize_worker_inventory(health.get("inventory", ()), host_id)
                accels = sum(1 for r in inv if r.get("kind") == "accelerator")
                with self._lock:
                    self._worker_status[host_id] = {
                        "host_id": host_id,
                        "url": worker.url,
                        "status": "online",
                        "error": None,
                        "inventory_count": len(inv),
                        "accelerators": accels,
                        "active_stages": int(health.get("active_stages", 0)),
                        "disk_free_gib": health.get("disk_free_gib"),
                        "version": health.get("version"),
                        "last_seen_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                rows.extend(inv)
            except (ProtocolError, OSError) as exc:
                msg = exc.detail.message if isinstance(exc, ProtocolError) else str(exc)
                _LOG.warning("Remote worker %s (%s) is offline; skipping its inventory: %s", host_id, worker.url, msg)
                with self._lock:
                    prev = dict(self._worker_status.get(host_id, {"host_id": host_id, "url": worker.url}))
                    prev["status"] = "offline"
                    prev["error"] = msg
                    self._worker_status[host_id] = prev
        return tuple(rows)

    def inventory(self, pool: PoolRef | None = None) -> tuple[JSONMap, ...]:
        """Return merged inventory across all healthy hosts."""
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
        return backend.launch_prepared(grant, cwd, environment, evaluator=evaluator)

    def reconcile(self, lookup: ExecutionLookup) -> ExecutionObservation:
        backend = self._backend_for_invocation(lookup.invocation_key)
        if backend is None:
            return ExecutionObservation(lookup.invocation_key, lookup.fence, StageState.UNKNOWN, lookup.native_ref)
        return backend.reconcile(lookup)

    def observe(self, lookup: ExecutionLookup) -> ExecutionObservation:
        """Alias for reconcile()."""
        return self.reconcile(lookup)

    def cancel(self, target: ExecutionRef, fence: ExecutionFence) -> CancelReceipt:
        backend = self._backend_for_invocation(target.invocation_key)
        if backend is None:
            return CancelReceipt(True)
        return backend.cancel(target, fence)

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
        """Forward local process telemetry when invocation runs locally."""
        backend = self._backend_for_invocation(lookup.invocation_key)
        if isinstance(backend, LocalProcessBackend):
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
