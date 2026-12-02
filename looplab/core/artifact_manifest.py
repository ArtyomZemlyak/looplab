"""Portable DDP artifact verification and atomic fullstate publication."""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
from concurrent.futures import Future
from dataclasses import dataclass
import re
import shutil
import tempfile
from pathlib import Path

from looplab.core.atomicio import strict_atomic_write_text, strict_fsync, strict_fsync_parent
from looplab.core.gate_contract import canonical_digest


def verify_file(root: Path, row: dict) -> Path:
    name, expected = row.get("path"), row.get("sha256")
    if (not isinstance(name, str) or Path(name).is_absolute() or ".." in Path(name).parts
            or not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected)):
        raise ValueError("invalid artifact path or digest")
    root = root.resolve(strict=True)
    file = (root / name).resolve(strict=True)
    if not file.is_relative_to(root) or not file.is_file():
        raise ValueError("artifact must be a regular file beneath the source directory")
    if file_sha256(file) != expected:
        raise ValueError(f"{name}: artifact SHA256 mismatch")
    return file


def _ranks(rows, expected: set[int], field: str):
    if not isinstance(rows, list) or any(
            not isinstance(row, dict) or type(row.get("rank")) is not int for row in rows):
        raise ValueError(f"{field} requires explicit ranks")
    if len(rows) != len(expected) or {row["rank"] for row in rows} != expected:
        raise ValueError(f"{field} is incomplete or has duplicate ranks")
    return rows


def validate_ddp_manifest(root: Path, manifest: dict, *, fullstate: bool = False, inspector=None) -> dict:
    world = manifest.get("world_size")
    layout = manifest.get("layout")
    if manifest.get("version") != 1 or type(world) is not int or not 1 <= world <= 65536:
        raise ValueError("invalid artifact manifest version or world size")
    if layout == "consolidated_fullstate":
        return _validate_consolidated(root, manifest, inspector)
    if layout not in ("consolidated", "sharded"):
        raise ValueError("unknown DDP weights layout")
    ranks = set(range(world))
    weights = _ranks(manifest.get("weights"), {0} if layout == "consolidated" else ranks,
                     "weights")
    if len({verify_file(root, row) for row in weights}) != len(weights):
        raise ValueError("weights ranks must have distinct files")
    aggregate = (weights[0]["sha256"] if layout == "consolidated" else canonical_digest(
        [row["sha256"] for row in sorted(weights, key=lambda row: row["rank"])]))
    if manifest.get("weights_sha256") != aggregate:
        raise ValueError("weights SHA256 mismatch")
    if fullstate:
        state = manifest.get("fullstate")
        if not isinstance(state, dict):
            raise ValueError("fullstate is missing")
        verify_file(root, state["optimizer"])
        verify_file(root, state["scheduler"])
        rng = _ranks(state.get("rng"), ranks, "RNG")
        if len({verify_file(root, row) for row in rng}) != len(rng):
            raise ValueError("RNG ranks must have distinct files")
    return manifest


def publish_fullstate(source: Path, store: Path, manifest: dict, *, inspector=None) -> dict:
    """Copy, reverify and publish a new immutable generation before advancing the pointer."""
    validate_ddp_manifest(source, manifest, fullstate=True, inspector=inspector)
    digest = canonical_digest(manifest)
    store.mkdir(parents=True, exist_ok=True)
    generation = store / digest
    state = manifest["fullstate"]
    rows = ([state] if manifest["layout"] == "consolidated_fullstate" else
            [*manifest["weights"], state["optimizer"], state["scheduler"], *state["rng"]])
    if not generation.exists():
        with tempfile.TemporaryDirectory(prefix=".publishing-", dir=store) as tmp:
            stage = Path(tmp) / "generation"
            stage.mkdir()
            for row in rows:
                if Path(row["path"]) == Path("manifest.json"):
                    raise ValueError("manifest.json is reserved in the checkpoint store")
                output = stage / row["path"]
                output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(verify_file(source, row), output)
                with output.open("r+b") as stream:
                    strict_fsync(stream.fileno())
                strict_fsync_parent(output)
            validate_ddp_manifest(stage, manifest, fullstate=True, inspector=inspector)
            strict_atomic_write_text(stage / "manifest.json", json.dumps(manifest, sort_keys=True))
            try:
                stage.rename(generation)
            except OSError:
                if not generation.is_dir():
                    raise
    strict_fsync_parent(generation)
    validate_ddp_manifest(generation, manifest, fullstate=True, inspector=inspector)
    pointer = {"version": 1, "manifest_sha256": digest, "generation": digest}
    strict_atomic_write_text(store / "current.json", json.dumps(pointer, sort_keys=True))
    return pointer


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()



def _validate_consolidated(root, manifest, inspector):
    row = manifest.get("fullstate")
    if not isinstance(row, dict) or not callable(inspector):
        raise ValueError("consolidated fullstate requires a payload and trusted CPU inspector")
    payload = verify_file(root, row)
    if payload.suffix != ".pt":
        raise ValueError("consolidated fullstate payload must be a .pt file")
    # The operator's inspector is responsible for safe deserialization and CPU map location.
    info = inspector(payload)
    required = ("model", "ema", "optimizer", "scheduler", "sampler")
    if (not isinstance(info, dict) or info.get("device") != "cpu"
            or any(info.get(field) is not True for field in required)):
        raise ValueError("incomplete CPU fullstate inspection")
    _ranks(info.get("rng"), set(range(manifest["world_size"])), "RNG")
    if file_sha256(payload) != row["sha256"]:
        raise ValueError("consolidated payload changed during inspection")
    return manifest


_DIRECTORY_READ_SLOTS = threading.BoundedSemaphore(4)


@dataclass(frozen=True)
class DirectoryManifest:
    files: tuple[tuple[str, str], ...]
    root_sha256: str

    @property
    def shard_count(self) -> int:
        return len(self.files)

    @classmethod
    def capture(cls, root: Path, *, timeout: float = 30) -> DirectoryManifest:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("directory verification timeout must be finite and positive")
        if not _DIRECTORY_READ_SLOTS.acquire(blocking=False):
            raise TimeoutError("directory verification UNKNOWN: read slots exhausted")
        result = Future()
        cancelled = threading.Event()

        def scan():
            try:
                result.set_result(cls._scan(Path(root), cancelled))
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                result.set_exception(exc)
            finally:
                _DIRECTORY_READ_SLOTS.release()

        worker = threading.Thread(target=scan, name="looplab-directory-manifest", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            _DIRECTORY_READ_SLOTS.release()
            raise
        try:
            return result.result(timeout)
        except TimeoutError as exc:
            cancelled.set()
            raise TimeoutError("directory verification UNKNOWN: read timed out") from exc

    @classmethod
    def _scan(cls, root, cancelled):
        def fail(exc):
            raise exc

        if root.is_symlink() or not root.is_dir():
            raise ValueError("directory manifest requires a real directory")
        rows = []
        for directory, dirs, names in os.walk(root, onerror=fail):
            if any((Path(directory) / name).is_symlink() for name in dirs):
                raise ValueError("directory manifest does not follow symlinks")
            for name in names:
                if cancelled.is_set():
                    raise TimeoutError("directory scan cancelled")
                path = Path(directory) / name
                if path.is_symlink() or not path.is_file():
                    raise ValueError("directory manifest requires regular files")
                rows.append((path.relative_to(root).as_posix(), file_sha256(path)))
        if not rows:
            raise ValueError("directory manifest must contain at least one file")
        files = tuple(sorted(rows))
        return cls(files, canonical_digest(files))

    def verify(self, root: Path, *, timeout: float = 30) -> None:
        if self != self.capture(root, timeout=timeout):
            raise ValueError("directory manifest SHA256 mismatch")
