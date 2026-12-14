"""Read-only, bounded-memory fullstate checks. Never deserialize trainer pickle data."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import file_digest
import json
import os
import stat
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError


@dataclass(frozen=True, slots=True)
class VerifiedCheckpointReceipt(d.FrozenDTO):
    global_step: int
    ema_n_upd: int
    world_size: int
    file_size: int
    sha256: str
    config_fingerprint: str
    plan_contract_fp: str
    path: str
    verified_utc: str
    zip_valid: bool
    rng_ranks: tuple[int, ...]

    def valid(self) -> bool:
        return (self.zip_valid is True and type(self.global_step) is int and self.global_step > 0
                and type(self.ema_n_upd) is int and 0 <= self.ema_n_upd <= self.global_step
                and type(self.world_size) is int and self.world_size in {2, 4}
                and type(self.file_size) is int and self.file_size > 0
                and isinstance(self.sha256, str) and len(self.sha256) == 64
                and not set(self.sha256) - set("0123456789abcdef")
                and all(isinstance(x, str) and x for x in (
                    self.config_fingerprint, self.plan_contract_fp, self.path, self.verified_utc))
                and isinstance(self.rng_ranks, tuple) and all(type(i) is int for i in self.rng_ranks)
                and sorted(self.rng_ranks) == list(range(self.world_size)))


def inspect_fullstate_zip_metadata(path: Path) -> Mapping[str, object]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Fullstate must be a regular file")
    info = path.stat()
    if not info.st_size or not getattr(info, "st_blocks", 1):
        raise ValueError("Empty or sparse placeholder")
    with path.open("rb") as stream:
        return _zip_info(stream, info)


def _zip_info(stream, info: os.stat_result) -> Mapping[str, object]:
    with ZipFile(stream) as archive:
        members = archive.infolist()
        names = {m.filename for m in members if m.file_size > 0}
        roots = [n.removesuffix("data.pkl") for n in names if n.split("/")[-1] == "data.pkl"]
        if len(roots) != 1 or roots[0] + "version" not in names or len(set(archive.namelist())) != len(members):
            raise ValueError("Incomplete fullstate ZIP")
    return {"file_size": info.st_size, "zip_valid": True, "entries": len(members)}


def file_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def verify_checkpoint(path: Path, receipt: VerifiedCheckpointReceipt) -> bool:
    receipt_path = Path(receipt.path)
    if (not receipt.valid() or path.is_symlink() or receipt_path.is_symlink()
        or receipt_path.resolve() != path.resolve()):
        return False
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != receipt.file_size or not getattr(info, "st_blocks", 1):
            return False
        _zip_info(stream, info)
        stream.seek(0)
        digest = file_digest(stream, "sha256").hexdigest()
        return (digest == receipt.sha256 and file_identity(info) == file_identity(os.fstat(stream.fileno()))
                == file_identity(path.lstat()) == file_identity(receipt_path.lstat()))


def select_latest_verified_checkpoint(
    candidates: Sequence[Path], *, min_step: int = 0, receipts: Mapping[Path, VerifiedCheckpointReceipt] | None = None,
    require_sha256_receipt: bool = True, config_fingerprint: str | None = None,
    plan_contract_fp: str | None = None, world_size: int | None = None,
) -> tuple[Path, int]:
    """Trusted step counters come from receipts, never a filename or unpickled code."""
    if not require_sha256_receipt:
        raise ValueError("A verified step requires a SHA-256 receipt")
    eligible = []
    for path in candidates:
        try:
            receipt = (receipts or {}).get(path)
            if receipt is None:
                sidecar = path.with_suffix(".verified.json")
                if not sidecar.exists():
                    sidecar = Path(str(path) + ".verified.json")
                if sidecar.is_symlink() or sidecar.stat().st_size > 65536:
                    continue
                receipt = VerifiedCheckpointReceipt(**json.loads(sidecar.read_bytes()))
            if (receipt.valid() and receipt.global_step >= min_step
                    and config_fingerprint in (None, receipt.config_fingerprint)
                    and plan_contract_fp in (None, receipt.plan_contract_fp)
                    and world_size in (None, receipt.world_size)):
                eligible.append((receipt.global_step, path, receipt))
        except (OSError, ValueError, TypeError, RecursionError):
            continue
    if len({(r.config_fingerprint, r.plan_contract_fp, r.world_size) for _, _, r in eligible}) > 1:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Ambiguous checkpoint contracts, pin the expected configuration")
    for step, path, receipt in sorted(eligible, key=lambda row: row[0], reverse=True):
        try:
            if verify_checkpoint(path, receipt):
                return path, step
        except (OSError, ValueError, BadZipFile):
            continue
    raise ProtocolError(ErrorCode.INVALID_REQUEST, f"No verified fullstate at or above step {min_step}")


def can_prune_local_checkpoint(
    local_receipt: VerifiedCheckpointReceipt, durable_receipt: VerifiedCheckpointReceipt | None, *,
    is_final: bool = False, storage_confirmation: Mapping | None = None,
) -> tuple[bool, str]:
    """Final and intermediate steps share the same durability rule."""
    if durable_receipt is None or not durable_receipt.valid() or not local_receipt.valid():
        return False, "missing_or_invalid_mirror"
    local_path, durable_path = Path(local_receipt.path), Path(durable_receipt.path)
    same_target = local_path.resolve() == durable_path.resolve()
    if not same_target and local_path.exists() and durable_path.exists():
        try:
            same_target = os.path.samefile(local_path, durable_path)
        except OSError:
            same_target = True
    if (same_target
        or replace(durable_receipt, path=local_receipt.path, verified_utc=local_receipt.verified_utc) != local_receipt):
        return False, "checkpoint_identity_mismatch"
    proof = storage_confirmation or {}
    if (proof.get("backend") not in {"s3", "object_store"} or proof.get("committed") is not True
            or not all(isinstance(proof.get(k), str) and proof[k].strip() for k in ("store_id", "key", "version"))
            or proof.get("sha256") != durable_receipt.sha256 or proof.get("size") != durable_receipt.file_size):
        return False, "missing_remote_commit"
    return True, "verified_durable_mirror_matches"


@dataclass(frozen=True, slots=True)
class HybridContinuationPassport(d.FrozenDTO):
    resume_step: int
    prefix_counters_by_rank: Mapping[str, int]
    new_plan_remaining_counts: Mapping[str, int]
    holdout_overlap_audit: Mapping[str, Mapping]
    comparison_class: str = "system_artifact_comparison"


def validate_hybrid_continuation(passport: HybridContinuationPassport) -> None:
    prefix = passport.prefix_counters_by_rank
    counts = passport.new_plan_remaining_counts
    if (type(passport.resume_step) is not int or passport.resume_step < 1
        or passport.comparison_class != "system_artifact_comparison" or len(prefix) not in {2, 4}
        or set(prefix) != set(map(str, range(len(prefix)))) or not counts
        or not all(type(v) is int and v >= 0 for v in (*prefix.values(), *counts.values()))
        or not sum(prefix.values()) or not sum(counts.values())):
        raise ValueError("Incomplete hybrid continuation counters")
    for cohort in ("NEW19", "MB3X", "OOT"):
        audit = passport.holdout_overlap_audit.get(cohort)
        if (not isinstance(audit, Mapping) or type(audit.get("overlap_count")) is not int
            or audit["overlap_count"] != 0 or audit.get("client_ids_checked") is not True
            or audit.get("personal_cutoffs_checked") is not True):
            raise ValueError(f"Missing or failed holdout audit for {cohort}")
