"""Portable DDP artifact verification and atomic fullstate publication."""
from __future__ import annotations

import hashlib
import json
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
    with file.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"{name}: artifact SHA256 mismatch")
    return file


def _ranks(rows, expected: set[int], field: str):
    if not isinstance(rows, list) or any(
            not isinstance(row, dict) or type(row.get("rank")) is not int for row in rows):
        raise ValueError(f"{field} requires explicit ranks")
    if len(rows) != len(expected) or {row["rank"] for row in rows} != expected:
        raise ValueError(f"{field} is incomplete or has duplicate ranks")
    return rows


def validate_ddp_manifest(root: Path, manifest: dict, *, fullstate: bool = False) -> dict:
    world = manifest.get("world_size")
    layout = manifest.get("layout")
    if manifest.get("version") != 1 or type(world) is not int or not 1 <= world <= 65536:
        raise ValueError("invalid artifact manifest version or world size")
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


def publish_fullstate(source: Path, store: Path, manifest: dict) -> dict:
    """Copy, reverify and publish a new immutable generation before advancing the pointer."""
    validate_ddp_manifest(source, manifest, fullstate=True)
    digest = canonical_digest(manifest)
    store.mkdir(parents=True, exist_ok=True)
    generation = store / digest
    state = manifest["fullstate"]
    rows = [*manifest["weights"], state["optimizer"], state["scheduler"], *state["rng"]]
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
            validate_ddp_manifest(stage, manifest, fullstate=True)
            strict_atomic_write_text(stage / "manifest.json", json.dumps(manifest, sort_keys=True))
            try:
                stage.rename(generation)
            except OSError:
                if not generation.is_dir():
                    raise
    strict_fsync_parent(generation)
    validate_ddp_manifest(generation, manifest, fullstate=True)
    pointer = {"version": 1, "manifest_sha256": digest, "generation": digest}
    strict_atomic_write_text(store / "current.json", json.dumps(pointer, sort_keys=True))
    return pointer
