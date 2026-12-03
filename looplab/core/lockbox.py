"""One-shot Lockbox Disclosure Guard with durable pre-read intent and OS-enforced fence (OPEN-86-16).

Enforces strict single-disclosure semantics for final holdout / lockbox evaluation:
1. Two-layer isolation with explicit trust boundaries:
   - Sealed holdout bytes rest authenticated-encrypted inside immutable versioned vault blobs
     (mode ``0o000`` where POSIX permissions apply), published behind an atomic fsynced
     ``metadata.json`` commit pointer.
   - ``run_under_training_lockbox_fence`` closes inherited descriptors (``close_fds=True``) and
     enforces kernel-level Linux Landlock path-beneath complement rules across ``fork``/``execve``
     (blocking ``python -S``, ``python -I``, native binaries like ``/bin/cat``, and ``openat``
     directory descriptors), optionally combined with an external OS ``principal_wrapper``; the
     ``sitecustomize.py`` Python audit hook sits beside it strictly as defense-in-depth messaging.
     True protection against an unconfined process running outside the launcher under the same OS
     UID requires running the vault/evaluator under a separate OS principal.
2. Composite Gate + Invalidation Ledger binding:
   - Disclosure verifies the HMAC-signed Dev Gate receipt, optionally cross-checks the live
     ``evaluate_gate_contract`` verdict/digests directly, and checks the authoritative
     ``Invalidation Ledger`` projection before touching sealed bytes.
3. Crash-safe pre-read ledger and single-use overrides:
   - Before unsealing or invoking ``scorer_fn``, ``disclose_and_score_once`` persists and fsyncs
     a ``disclosing`` intent binding ``claim_key``, the frozen triple, ``disclosures_consumed``,
     and any single-use ``override_id``. If the scorer raises or the process crashes before commit,
     recovery returns ``status="outcome_unknown"`` without ever re-reading plaintext, keeping
     ``disclosures_consumed`` distinct from ``confirmed_reads``.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from looplab.core.atomicio import (
    append_jsonl_bytes_locked,
    durable_no_replace_rename,
    strict_atomic_write_text,
    strict_fsync_parent,
)
from looplab.core.errors import ConfigRefusal
from looplab.core.gate_contract import canonical_digest
from looplab.core.pathsafe import is_reparse
from looplab.core.redact import redact_persisted_text

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_PROCESS_LOCK = threading.Lock()

_SYS_LANDLOCK_CREATE_RULESET = 444
_SYS_LANDLOCK_ADD_RULE = 445
_SYS_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_CREATE_RULESET_VERSION = 1 << 0


class LockboxAccessDenied(ConfigRefusal):
    """Raised before any sealed holdout read when principal, gate or one-shot rules refuse access."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def external_split_evidence(split_mode: str, *, receipt: dict | None = None) -> dict:
    """Project split provenance without certifying a reusable or uncertain disclosure."""
    if split_mode not in ("exploratory_reusable", "final_one_shot"):
        raise LockboxAccessDenied("split_mode_invalid", "declare the external score split mode")
    outcome = receipt if isinstance(receipt, dict) else {}
    triple = outcome.get("triple")
    return {
        "split_mode": split_mode,
        "untouched_holdout": (
            split_mode == "final_one_shot"
            and isinstance(triple, dict) and triple.get("split_mode") == split_mode
            and outcome.get("status") == "disclosed"
            and type(outcome.get("epoch")) is int and outcome["epoch"] == 1
            and outcome.get("override_id") is None
        ),
    }


@contextmanager
def _vault_interprocess_lock(lock_path: Path):
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _PROCESS_LOCK:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError as exc:
            raise LockboxAccessDenied("vault_unavailable", "cannot open vault lock") from exc
        try:
            info = lock_path.lstat()
            if (not stat.S_ISREG(info.st_mode) or is_reparse(info)
                    or not os.path.samestat(info, os.fstat(fd))):
                raise LockboxAccessDenied("vault_unavailable", "vault lock is not a stable regular file")
            try:
                import fcntl
            except ImportError:
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    # An inherited descriptor can outlive the parent in a forked scorer.
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_vault_record(path: Path, *, state: bool = False) -> dict:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError("expected an object")
        version = record.get("seal_version", 1)
        if type(version) is not int or version < 1:
            raise ValueError("invalid seal_version")
        if state:
            if type(record.get("disclosed")) is not bool:
                raise ValueError("disclosed must be a boolean")
            for field in ("claims", "consumed_overrides"):
                rows = record.get(field, {})
                if not isinstance(rows, dict) or any(not isinstance(row, dict) for row in rows.values()):
                    raise ValueError(f"{field} must be an object of records")
            counters = ("epoch", "disclosures_consumed", "confirmed_reads", "physical_read_count")
            if any(type(record.get(field, 0)) is not int or record.get(field, 0) < 0
                   for field in counters):
                raise ValueError("invalid disclosure counter")
            active = record.get("active_receipt")
            if active is not None and not isinstance(active, dict):
                raise ValueError("active_receipt must be an object")
            if not record["disclosed"] and (
                    active or record.get("claims")
                    or (version == 1 and any(record.get(field, 0) for field in counters))):
                raise ValueError("unspent lockbox state contains disclosure history")
        return record
    except (OSError, ValueError, RecursionError) as exc:
        raise LockboxAccessDenied("vault_unavailable", f"corrupt lockbox {path.name}: {exc}") from exc


def _matches_payload_digest(payload, expected) -> bool:
    if not isinstance(payload, dict) or not isinstance(expected, str) or not _HEX64.fullmatch(expected):
        return False
    try:
        return canonical_digest(payload) == expected
    except (ValueError, TypeError, RecursionError):
        return False


def _stream_xor(data: bytes, key: bytes, nonce: bytes) -> bytes:
    """Deterministic SHA-256 counter-mode keystream for local vault sealing."""
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        block = hmac.digest(key, nonce + counter.to_bytes(8, "big"), "sha256")
        chunk = data[offset:offset + 32]
        for idx, byte in enumerate(chunk):
            out[offset + idx] = byte ^ block[idx]
        offset += len(chunk)
        counter += 1
    return bytes(out)


def _landlock_abi_version() -> int | None:
    """Return the Linux kernel Landlock ABI version, or None when unavailable."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        lib = ctypes.CDLL(None, use_errno=True)
        rc = lib.syscall(
            ctypes.c_long(_SYS_LANDLOCK_CREATE_RULESET),
            None,
            ctypes.c_size_t(0),
            ctypes.c_uint32(_LANDLOCK_CREATE_RULESET_VERSION),
        )
    except (OSError, AttributeError, ValueError):
        return None
    return int(rc) if rc > 0 else None


def probe_training_lockbox_isolation(*, principal_wrapper: list[str] | None = None) -> dict:
    """Report which OS-level isolation mechanism backs ``run_under_training_lockbox_fence``."""
    abi = _landlock_abi_version()
    has_wrapper = bool(principal_wrapper)
    has_landlock = abi is not None and abi >= 1
    if has_wrapper and has_landlock:
        mechanism = "principal_wrapper+linux_landlock"
    elif has_wrapper:
        mechanism = "principal_wrapper"
    elif has_landlock:
        mechanism = "linux_landlock"
    else:
        mechanism = "none"
    return {
        "os_isolation_available": has_wrapper or has_landlock,
        "mechanism": mechanism,
        "landlock_abi": abi,
        "audit_hook_role": "defense_in_depth_message_only",
        "same_uid_unconfined_caveat": (
            "processes spawned outside run_under_training_lockbox_fence under the same OS UID "
            "require a separate OS principal for vault_dir and seal_key"
        ),
    }


def sign_dev_gate_receipt(
    *,
    gate_signing_key: str,
    producer_id: str,
    producer_sha256: str,
    holdout_id: str,
    gate_verdict: str,
    contract_digest: str,
    evidence_digest: str,
    evidence_refs: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Create an operator-signed Dev Composite Gate receipt for lockbox verification."""
    payload: dict = {
        "version": 1,
        "producer_id": producer_id,
        "producer_sha256": producer_sha256,
        "holdout_id": holdout_id,
        "gate_verdict": gate_verdict,
        "promotion_allowed": gate_verdict == "PASS",
        "contract_digest": contract_digest,
        "evidence_digest": evidence_digest,
    }
    if evidence_refs is not None:
        payload["evidence_refs"] = sorted({str(r) for r in evidence_refs if str(r)})
    payload_sha = canonical_digest(payload)
    sig = hmac.new(
        gate_signing_key.encode("utf-8"),
        payload_sha.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "version": 1,
        "signed_payload": payload,
        "signed_payload_sha256": payload_sha,
        "signature": sig,
    }


def sign_lockbox_override(
    *,
    override_signing_key: str,
    override_id: str,
    approved_by: str,
    reason: str,
    producer_sha256: str,
    holdout_sha256: str,
    gate_receipt_sha256: str | None = None,
    producer_id: str | None = None,
    holdout_id: str | None = None,
) -> dict:
    """Create an audited single-use operator override authorizing one lockbox epoch or reseal."""
    payload: dict = {
        "version": 1,
        "override_id": override_id,
        "approved_by": approved_by,
        "reason": reason,
        "producer_sha256": producer_sha256,
        "holdout_sha256": holdout_sha256,
    }
    if gate_receipt_sha256 is not None:
        payload["gate_receipt_sha256"] = gate_receipt_sha256
    if producer_id is not None:
        payload["producer_id"] = producer_id
    if holdout_id is not None:
        payload["holdout_id"] = holdout_id
    payload_sha = canonical_digest(payload)
    sig = hmac.new(
        override_signing_key.encode("utf-8"),
        payload_sha.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "version": 1,
        "payload": payload,
        "payload_sha256": payload_sha,
        "signature": sig,
    }


_LANDLOCK_LAUNCHER_CODE = """\
import ctypes, json, os, stat, sys

with open(sys.argv[1], "r", encoding="utf-8") as _cfg_fh:
    cfg = json.load(_cfg_fh)
target_argv = sys.argv[2:]

FS_EXECUTE = 1 << 0
FS_WRITE_FILE = 1 << 1
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
FS_REMOVE_DIR = 1 << 4
FS_REMOVE_FILE = 1 << 5
FS_MAKE_CHAR = 1 << 6
FS_MAKE_DIR = 1 << 7
FS_MAKE_REG = 1 << 8
FS_MAKE_SOCK = 1 << 9
FS_MAKE_FIFO = 1 << 10
FS_MAKE_BLOCK = 1 << 11
FS_MAKE_SYM = 1 << 12
FS_TRUNCATE = 1 << 14

abi = int(cfg["abi"])
extra = FS_TRUNCATE if abi >= 3 else 0
rw_dir = (
    FS_EXECUTE | FS_READ_FILE | FS_READ_DIR | FS_WRITE_FILE | FS_REMOVE_DIR | FS_REMOVE_FILE
    | FS_MAKE_CHAR | FS_MAKE_DIR | FS_MAKE_REG | FS_MAKE_SOCK | FS_MAKE_FIFO | FS_MAKE_BLOCK
    | FS_MAKE_SYM | extra
)
file_mask = FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | extra

class RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]

class PathBeneathAttr(ctypes.Structure):
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]

lib = ctypes.CDLL(None, use_errno=True)
attr = RulesetAttr(handled_access_fs=rw_dir)
ctypes.set_errno(0)
rfd = lib.syscall(ctypes.c_long(444), ctypes.byref(attr), ctypes.c_size_t(ctypes.sizeof(attr)), ctypes.c_uint32(0))
if rfd < 0:
    sys.stderr.write(f"lockbox landlock_create_ruleset failed: {os.strerror(ctypes.get_errno())}\\n")
    sys.exit(126)

try:
    for p in cfg["allow_paths"]:
        try:
            pfd = os.open(p, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            st_mode = os.fstat(pfd).st_mode
            if stat.S_ISLNK(st_mode):
                continue
            is_dir = stat.S_ISDIR(st_mode)
            rule = PathBeneathAttr(allowed_access=(rw_dir if is_dir else (rw_dir & file_mask)), parent_fd=pfd)
            lib.syscall(
                ctypes.c_long(445),
                ctypes.c_int(rfd),
                ctypes.c_uint32(1),
                ctypes.byref(rule),
                ctypes.c_uint32(0),
            )
        finally:
            os.close(pfd)

    ctypes.set_errno(0)
    if lib.prctl(ctypes.c_int(38), ctypes.c_ulong(1), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)) != 0:
        sys.stderr.write(f"lockbox prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(ctypes.get_errno())}\\n")
        sys.exit(126)
    ctypes.set_errno(0)
    if lib.syscall(ctypes.c_long(446), ctypes.c_int(rfd), ctypes.c_uint32(0)) != 0:
        sys.stderr.write(f"lockbox landlock_restrict_self failed: {os.strerror(ctypes.get_errno())}\\n")
        sys.exit(126)
finally:
    os.close(rfd)

os.execvpe(target_argv[0], target_argv, os.environ)
"""


def _vault_complement_paths(vault_resolved: Path, extra_allow: list[Path]) -> list[str]:
    """Enumerate sibling paths along ``vault_resolved``'s ancestor chain, omitting ``vault_resolved``
    and any symlink resolving to ``vault_resolved`` or any of its ancestors/descendants."""
    parts = vault_resolved.parts
    ancestors = {Path(*parts[:i]) for i in range(1, len(parts) + 1)}
    seen: set[str] = set()
    ordered: list[str] = []

    def _safe_add(candidate: str | Path) -> None:
        try:
            real = Path(os.path.realpath(candidate))
        except OSError:
            return
        if real in ancestors or vault_resolved in real.parents:
            return
        rs = str(real)
        if rs not in seen:
            seen.add(rs)
            ordered.append(rs)

    cur = Path(parts[0])
    for child_name in parts[1:]:
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if entry.name == child_name:
                        continue
                    _safe_add(entry.path)
        except OSError:
            pass
        cur = cur / child_name

    for extra in extra_allow:
        _safe_add(extra)
    return ordered


def run_under_training_lockbox_fence(
    vault_dir: Path,
    argv: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 10.0,
    principal_wrapper: list[str] | None = None,
    allow_degraded_hook_only: bool = False,
) -> subprocess.CompletedProcess:
    """Execute a training/candidate command isolated from ``vault_dir``.

    Enforces ``close_fds=True``, kernel Landlock path-beneath exclusion on Linux (inherited across
    ``fork`` and ``execve``, covering ``python -S``, ``python -I``, native binaries and ``openat``),
    and optional OS ``principal_wrapper``; ``sitecustomize.py`` provides defense-in-depth audit-hook
    refusal messages when Python loads ``site``. Fails closed if neither Landlock nor a principal
    wrapper is available unless ``allow_degraded_hook_only=True`` is explicitly requested.
    """
    if not argv:
        raise LockboxAccessDenied("fence_invalid_argv", "training lockbox fence requires non-empty argv")
    vault_path = Path(vault_dir)
    vault_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    vault_resolved = vault_path.resolve()
    probe = probe_training_lockbox_isolation(principal_wrapper=principal_wrapper)
    if not probe["os_isolation_available"] and not allow_degraded_hook_only:
        raise LockboxAccessDenied(
            "isolation_unavailable",
            "OS-level lockbox isolation (Linux Landlock or principal_wrapper) is unavailable on "
            "this host; sitecustomize audit hooks alone can be bypassed by python -S/-I or native "
            "children",
        )

    with tempfile.TemporaryDirectory(prefix="looplab-lockbox-fence-") as root_tmp:
        root_tmp_path = Path(root_tmp).resolve()
        fence_dir = root_tmp_path / "site"
        scratch_dir = root_tmp_path / "scratch"
        fence_dir.mkdir(mode=0o700)
        scratch_dir.mkdir(mode=0o700)
        site_file = fence_dir / "sitecustomize.py"
        site_file.write_text(
            "import os, sys\n"
            f"_VAULT = {str(vault_resolved)!r}\n"
            "def _touches_vault(p):\n"
            "    if not isinstance(p, (str, bytes, os.PathLike)):\n"
            "        return False\n"
            "    try:\n"
            "        real = os.path.realpath(os.fsdecode(p))\n"
            "    except Exception:\n"
            "        return False\n"
            "    return real == _VAULT or real.startswith(_VAULT + os.sep)\n"
            "def _hook(event, args):\n"
            "    if event in ('open', 'os.listdir', 'os.scandir', 'os.chmod', 'os.stat') and args:\n"
            "        if _touches_vault(args[0]):\n"
            "            raise PermissionError('lockbox vault access denied to training principal')\n"
            "sys.addaudithook(_hook)\n",
            encoding="utf-8",
        )
        try:
            os.chmod(site_file, 0o444)
        except OSError:
            pass

        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{fence_dir}{os.pathsep}{existing_pp}" if existing_pp else str(fence_dir)
        env["CUDA_VISIBLE_DEVICES"] = ""
        env["TMPDIR"] = str(scratch_dir)
        env["TEMP"] = str(scratch_dir)
        env["TMP"] = str(scratch_dir)

        exec_argv = [str(a) for a in argv]
        abi = probe["landlock_abi"]
        if abi is not None and abi >= 1:
            extra_allow = [root_tmp_path, fence_dir, scratch_dir]
            if cwd is not None:
                extra_allow.append(Path(cwd))
            cfg_file = fence_dir / "landlock_cfg.json"
            cfg_file.write_text(
                json.dumps({
                    "abi": abi,
                    "allow_paths": _vault_complement_paths(vault_resolved, extra_allow),
                }),
                encoding="utf-8",
            )
            try:
                os.chmod(cfg_file, 0o444)
            except OSError:
                pass
            exec_argv = [
                sys.executable,
                "-I",
                "-S",
                "-c",
                _LANDLOCK_LAUNCHER_CODE,
                str(cfg_file),
                *exec_argv,
            ]
        if principal_wrapper:
            exec_argv = [*[str(x) for x in principal_wrapper], *exec_argv]

        return subprocess.run(
            exec_argv,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            close_fds=True,
        )


def _write_immutable_blob(blob_file: Path, ciphertext: bytes) -> None:
    """Write an immutable sealed version blob via temp file + fsync + no-replace link, then 0o000."""
    blob_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if blob_file.exists():
        return
    fd, tmp_name = tempfile.mkstemp(prefix=".seal-", suffix=".tmp", dir=str(blob_file.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(ciphertext)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, 0o000)
        except OSError:
            pass
        durable_no_replace_rename(tmp_path, blob_file, label="lockbox sealed blob")
        strict_fsync_parent(blob_file)
    finally:
        if tmp_path.exists():
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            try:
                tmp_path.unlink()
            except OSError:
                pass


class LockboxDisclosureGuard:
    """Crash-safe one-shot holdout disclosure guard with versioned seal blobs and pre-read intent."""

    def __init__(
        self,
        vault_dir: Path,
        *,
        seal_key: str,
        gate_signing_key: str,
        evaluator_token: str,
        override_signing_key: str | None = None,
    ):
        if not seal_key or not gate_signing_key or not evaluator_token:
            raise ValueError("seal_key, gate_signing_key and evaluator_token must be non-empty")
        self.vault_dir = Path(vault_dir)
        self._seal_key = seal_key.encode("utf-8")
        self._gate_key = gate_signing_key.encode("utf-8")
        self._evaluator_token_sha = hashlib.sha256(evaluator_token.encode("utf-8")).hexdigest()
        self._override_key = (override_signing_key or gate_signing_key).encode("utf-8")
        self.sealed_dir = self.vault_dir / ".sealed"
        self.versions_dir = self.sealed_dir / "versions"
        self.blob_path = self.sealed_dir / "holdout.sealed"
        self.meta_path = self.sealed_dir / "metadata.json"
        self.state_path = self.vault_dir / "disclosure_state.json"
        self.audit_path = self.vault_dir / "disclosure_audit.jsonl"
        self.lock_path = self.vault_dir / ".lockbox.lock"

    def _audit(self, event: str, details: dict) -> None:
        self.vault_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        row = {
            "timestamp": time.time(),
            "event": event,
            **{
                k: (redact_persisted_text(v, max_chars=240) if isinstance(v, str) else v)
                for k, v in details.items()
            },
        }
        append_jsonl_bytes_locked(
            self.audit_path,
            json.dumps(row, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n",
        )

    def _blob_for_meta(self, meta: dict) -> Path:
        rel = meta.get("blob_relpath")
        if isinstance(rel, str) and rel:
            rel_path = Path(rel)
            if not rel_path.is_absolute() and ".." not in rel_path.parts:
                return self.sealed_dir / rel_path
            raise LockboxAccessDenied("vault_tampered", "invalid sealed blob_relpath")
        return self.blob_path

    def seal_holdout(
        self,
        *,
        holdout_id: str,
        source_file: Path,
        remove_plaintext_source: bool = False,
        operator_override: dict | None = None,
    ) -> dict:
        """Encrypt and publish an immutable versioned holdout blob behind ``metadata.json``.

        Re-sealing the identical ``(holdout_id, holdout_sha256)`` is idempotent and leaves both the
        sealed blob and disclosure state untouched. Replacing the sealed source with new bytes or a
        new ``holdout_id`` requires an unconsumed signed ``operator_override`` binding the new
        ``holdout_sha256`` and publishes a new immutable version before flipping ``metadata.json``.
        """
        if not isinstance(holdout_id, str) or not _ID_RE.fullmatch(holdout_id):
            raise LockboxAccessDenied("holdout_invalid", "invalid holdout_id")
        src = Path(source_file)
        if is_reparse(src.lstat()) or not src.is_file():
            raise LockboxAccessDenied("holdout_invalid", "holdout source must be a regular file")
        plaintext = src.read_bytes()
        holdout_sha = hashlib.sha256(plaintext).hexdigest()

        with _vault_interprocess_lock(self.lock_path):
            self.sealed_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            existing_meta = _read_vault_record(self.meta_path) if self.meta_path.exists() else None
            existing_state = _read_vault_record(self.state_path, state=True) if self.state_path.exists() else None

            if existing_meta is not None:
                if (existing_meta.get("holdout_id") == holdout_id
                        and existing_meta.get("holdout_sha256") == holdout_sha):
                    blob_check = self._blob_for_meta(existing_meta)
                    if not blob_check.exists():
                        raise LockboxAccessDenied("vault_tampered", "sealed blob missing on replay")
                    seal_ver = int(existing_meta.get("seal_version", 1))
                    if (existing_state is None or int(existing_state.get("seal_version", 1)) != seal_ver):
                        raise LockboxAccessDenied(
                            "vault_commit_mismatch",
                            "lockbox state and metadata name different seal versions",
                        )
                    if remove_plaintext_source:
                        src.unlink()
                    self._audit("holdout_seal_replayed", {
                        "holdout_id": holdout_id,
                        "holdout_sha256": holdout_sha,
                        "seal_version": seal_ver,
                    })
                    return {
                        "holdout_id": holdout_id,
                        "holdout_sha256": holdout_sha,
                        "seal_version": seal_ver,
                        "replayed": True,
                    }

                if operator_override is None:
                    self._audit("access_denied", {
                        "code": "reseal_forbidden",
                        "holdout_id": holdout_id,
                    })
                    raise LockboxAccessDenied(
                        "reseal_forbidden",
                        "vault already holds a different sealed holdout; pass a signed "
                        "operator_override binding the new holdout_sha256 to authorize a new epoch",
                    )

            override_payload = None
            if existing_meta is not None and operator_override is not None:
                override_payload = self._verify_override(
                    operator_override,
                    producer_sha256=str((operator_override.get("payload") or {}).get("producer_sha256") or ""),
                    holdout_sha256=holdout_sha,
                    holdout_id=holdout_id,
                    allow_reseal_sentinel=True,
                )
                consumed = (existing_state or {}).get("consumed_overrides") or {}
                if override_payload["override_id"] in consumed:
                    self._audit("access_denied", {
                        "code": "override_already_consumed",
                        "override_id": override_payload["override_id"],
                    })
                    raise LockboxAccessDenied(
                        "override_already_consumed",
                        f"operator_override {override_payload['override_id']!r} was already consumed",
                    )

            seal_version = int((existing_meta or {}).get("seal_version", 0)) + 1
            nonce = os.urandom(16)
            ciphertext = _stream_xor(plaintext, self._seal_key, nonce)
            mac = hmac.digest(self._seal_key, nonce + ciphertext, "sha256").hex()
            blob_relpath = f"versions/{seal_version:06d}-{holdout_sha[:16]}.sealed"
            version_blob = self.sealed_dir / blob_relpath
            _write_immutable_blob(version_blob, ciphertext)

            if existing_state is None:
                next_state = {
                    "version": 2,
                    "seal_version": seal_version,
                    "status": "sealed",
                    "disclosed": False,
                    "epoch": 0,
                    "disclosures_consumed": 0,
                    "confirmed_reads": 0,
                    "physical_read_count": 0,
                    "active_receipt": None,
                    "claims": {},
                    "consumed_overrides": {},
                    "seal_history": [],
                }
            else:
                prior_summary = {
                    "seal_version": existing_state.get("seal_version", 1),
                    "holdout_id": (existing_meta or {}).get("holdout_id"),
                    "holdout_sha256": (existing_meta or {}).get("holdout_sha256"),
                    "status": existing_state.get("status", "disclosed" if existing_state.get("disclosed") else "sealed"),
                    "epoch": existing_state.get("epoch", 0),
                    "archived_claims": existing_state.get("claims", {}),
                }
                consumed_map = dict(existing_state.get("consumed_overrides") or {})
                if override_payload is not None:
                    consumed_map[override_payload["override_id"]] = {
                        "claim_key": f"reseal:{seal_version}",
                        "triple_sha256": f"reseal:{holdout_sha}",
                        "seal_version": seal_version,
                        "approved_by": override_payload["approved_by"],
                    }
                next_state = {
                    "version": 2,
                    "seal_version": seal_version,
                    "status": "sealed",
                    "disclosed": False,
                    "epoch": int(existing_state.get("epoch", 0)),
                    "disclosures_consumed": int(
                        existing_state.get("disclosures_consumed", existing_state.get("physical_read_count", 0))
                    ),
                    "confirmed_reads": int(
                        existing_state.get("confirmed_reads", existing_state.get("physical_read_count", 0))
                    ),
                    "physical_read_count": int(
                        existing_state.get("confirmed_reads", existing_state.get("physical_read_count", 0))
                    ),
                    "active_receipt": None,
                    "claims": {},
                    "consumed_overrides": consumed_map,
                    "seal_history": [*(existing_state.get("seal_history") or []), prior_summary],
                }

            meta = {
                "version": 2,
                "seal_version": seal_version,
                "blob_relpath": blob_relpath,
                "holdout_id": holdout_id,
                "holdout_sha256": holdout_sha,
                "nonce_hex": nonce.hex(),
                "ciphertext_mac": mac,
                "byte_length": len(plaintext),
            }
            strict_atomic_write_text(self.state_path, json.dumps(next_state, sort_keys=True))
            strict_fsync_parent(self.state_path)
            strict_atomic_write_text(self.meta_path, json.dumps(meta, sort_keys=True))
            strict_fsync_parent(self.meta_path)
            if remove_plaintext_source:
                src.unlink()
            self._audit("holdout_sealed", {
                "holdout_id": holdout_id,
                "holdout_sha256": holdout_sha,
                "seal_version": seal_version,
                **({"override_id": override_payload["override_id"]} if override_payload else {}),
            })
        return {
            "holdout_id": holdout_id,
            "holdout_sha256": holdout_sha,
            "seal_version": seal_version,
            "replayed": False,
        }

    def _read_unsealed_bytes_locked(self, meta: dict) -> bytes:
        blob = self._blob_for_meta(meta)
        if is_reparse(blob.lstat()):
            raise LockboxAccessDenied("vault_tampered", "sealed holdout blob may not be a symlink")
        try:
            os.chmod(blob, 0o400)
        except OSError:
            pass
        try:
            ciphertext = blob.read_bytes()
        finally:
            try:
                os.chmod(blob, 0o000)
            except OSError:
                pass
        nonce = bytes.fromhex(meta["nonce_hex"])
        expected_mac = meta["ciphertext_mac"]
        actual_mac = hmac.digest(self._seal_key, nonce + ciphertext, "sha256").hex()
        if not hmac.compare_digest(actual_mac, expected_mac):
            raise LockboxAccessDenied("vault_tampered", "sealed holdout MAC verification failed")
        plaintext = _stream_xor(ciphertext, self._seal_key, nonce)
        if hashlib.sha256(plaintext).hexdigest() != meta["holdout_sha256"]:
            raise LockboxAccessDenied("vault_tampered", "unsealed holdout SHA256 mismatch")
        return plaintext

    def _verify_gate_receipt(
        self,
        gate_receipt: dict,
        *,
        producer: dict,
        holdout_id: str,
        invalidated_subjects: set[str],
        computed_gate_verdict: dict | None = None,
    ) -> str:
        if not isinstance(gate_receipt, dict):
            raise LockboxAccessDenied("gate_receipt_invalid", "gate_receipt must be an object")
        payload = gate_receipt.get("signed_payload")
        payload_sha = gate_receipt.get("signed_payload_sha256")
        signature = gate_receipt.get("signature")
        if (not _matches_payload_digest(payload, payload_sha)
                or not isinstance(signature, str) or not _HEX64.fullmatch(signature)):
            raise LockboxAccessDenied("gate_receipt_invalid", "malformed Dev Gate receipt")
        expected_sig = hmac.new(
            self._gate_key, payload_sha.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected_sig, signature):
            raise LockboxAccessDenied("gate_signature_invalid", "Dev Gate receipt signature is invalid")
        if payload.get("gate_verdict") != "PASS" or payload.get("promotion_allowed") is not True:
            raise LockboxAccessDenied(
                "dev_gate_not_passed",
                f"Lockbox requires Dev Composite Gate PASS, got {payload.get('gate_verdict')!r}",
            )
        if (payload.get("producer_id") != producer.get("producer_id")
                or payload.get("producer_sha256") != producer.get("weights_sha256")
                or payload.get("holdout_id") != holdout_id):
            raise LockboxAccessDenied(
                "gate_binding_mismatch",
                "Dev Gate receipt does not match the requested (producer, holdout) pair",
            )
        if computed_gate_verdict is not None:
            if not isinstance(computed_gate_verdict, dict):
                raise LockboxAccessDenied("gate_receipt_invalid", "computed_gate_verdict must be an object")
            if (computed_gate_verdict.get("gate_verdict") != "PASS"
                    or computed_gate_verdict.get("promotion_allowed") is not True):
                raise LockboxAccessDenied(
                    "dev_gate_not_passed",
                    f"computed Composite Gate verdict is {computed_gate_verdict.get('gate_verdict')!r}",
                )
            if (payload.get("contract_digest") != computed_gate_verdict.get("contract_digest")
                    or payload.get("evidence_digest") != computed_gate_verdict.get("evidence_digest")):
                raise LockboxAccessDenied(
                    "gate_binding_mismatch",
                    "signed Dev Gate receipt digests do not match computed evaluate_gate_contract output",
                )

        refs_to_check = {
            str(producer.get("producer_id") or ""),
            f"gate:{payload_sha}",
            f"evidence:{payload.get('evidence_digest')}",
        }
        for extra_refs in (producer.get("evidence_refs"), payload.get("evidence_refs")):
            if isinstance(extra_refs, (list, tuple, set, frozenset)):
                refs_to_check.update(str(r) for r in extra_refs if str(r))
        hit = sorted(r for r in refs_to_check if r and r in invalidated_subjects)
        if hit:
            raise LockboxAccessDenied(
                "producer_invalidated",
                f"cannot disclose lockbox for invalidated/withdrawn evidence: {', '.join(hit)}",
            )
        return payload_sha

    def _verify_override(
        self,
        override: dict,
        *,
        producer_sha256: str,
        holdout_sha256: str,
        gate_receipt_sha256: str | None = None,
        producer_id: str | None = None,
        holdout_id: str | None = None,
        allow_reseal_sentinel: bool = False,
    ) -> dict:
        if not isinstance(override, dict):
            raise LockboxAccessDenied("override_invalid", "operator_override must be an object")
        payload = override.get("payload")
        payload_sha = override.get("payload_sha256")
        sig = override.get("signature")
        if (not _matches_payload_digest(payload, payload_sha)
                or not isinstance(sig, str) or not _HEX64.fullmatch(sig)):
            raise LockboxAccessDenied("override_invalid", "malformed operator_override")
        expected = hmac.new(self._override_key, payload_sha.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise LockboxAccessDenied("override_signature_invalid", "operator_override signature invalid")
        expected_prod_ok = (
            (allow_reseal_sentinel and isinstance(payload.get("producer_sha256"), str) and bool(payload.get("producer_sha256")))
            or payload.get("producer_sha256") == producer_sha256
        )
        if (not expected_prod_ok
                or payload.get("holdout_sha256") != holdout_sha256
                or not str(payload.get("override_id") or "").strip()
                or not str(payload.get("approved_by") or "").strip()
                or not str(payload.get("reason") or "").strip()):
            raise LockboxAccessDenied(
                "override_binding_mismatch",
                "operator_override does not bind exact producer and holdout",
            )
        if ("gate_receipt_sha256" in payload and gate_receipt_sha256 is not None
                and payload.get("gate_receipt_sha256") != gate_receipt_sha256):
            raise LockboxAccessDenied(
                "override_binding_mismatch",
                "operator_override gate_receipt_sha256 does not match requested gate receipt",
            )
        if ("producer_id" in payload and producer_id is not None
                and payload.get("producer_id") != producer_id):
            raise LockboxAccessDenied(
                "override_binding_mismatch",
                "operator_override producer_id does not match requested producer",
            )
        if ("holdout_id" in payload and holdout_id is not None
                and payload.get("holdout_id") != holdout_id):
            raise LockboxAccessDenied(
                "override_binding_mismatch",
                "operator_override holdout_id does not match requested holdout",
            )
        return payload

    @staticmethod
    def _state_counters(state: dict) -> tuple[int, int]:
        confirmed = int(state.get("confirmed_reads", state.get("physical_read_count", 0)))
        consumed = int(state.get("disclosures_consumed", confirmed))
        return consumed, confirmed

    def _format_replayed_outcome(self, record: dict, state: dict) -> dict:
        consumed, confirmed = self._state_counters(state)
        raw_status = record.get("status", "disclosed")
        is_unknown = raw_status in ("disclosing", "outcome_unknown")
        status = "outcome_unknown" if is_unknown else "disclosed"
        return {
            **record,
            "status": status,
            "outcome_unknown": is_unknown,
            "replayed": True,
            "disclosures_consumed": consumed,
            "confirmed_reads": confirmed,
            "physical_read_count": confirmed,
        }

    def disclose_and_score_once(
        self,
        *,
        claim_key: str,
        principal: str,
        evaluator_token: str | None,
        producer: dict,
        holdout_id: str,
        signed_gate_receipt: dict,
        scorer_fn: Callable[[bytes], dict],
        invalidated_subjects: set[str] | None = None,
        computed_gate_verdict: dict | None = None,
        require_invalidation_ledger: bool = False,
        operator_override: dict | None = None,
        split_mode: str | None = None,
        _fault_after_read: Callable[[bytes], None] | None = None,
    ) -> dict:
        """Verify principal + Dev Gate PASS and execute ``scorer_fn(holdout_bytes)`` at most once.

        Persists and fsyncs a ``disclosing`` intent before reading plaintext. If ``scorer_fn`` or
        commit fails, any subsequent retry or cold-restart recovery returns ``status="outcome_unknown"``
        without re-reading sealed bytes.
        """
        if split_mode is not None and (split_mode != "final_one_shot" or operator_override is not None):
            raise LockboxAccessDenied("split_mode_invalid", "external sealed disclosure is strictly one-shot")
        if not isinstance(claim_key, str) or not _ID_RE.fullmatch(claim_key):
            raise LockboxAccessDenied("claim_invalid", "invalid claim_key")
        if principal != "lockbox_evaluator":
            self._audit("access_denied", {"claim_key": claim_key, "principal": principal,
                                          "code": "principal_forbidden"})
            raise LockboxAccessDenied(
                "principal_forbidden",
                f"principal {principal!r} is forbidden from accessing the sealed lockbox",
            )
        token_sha = (hashlib.sha256(evaluator_token.encode("utf-8", errors="surrogatepass")).hexdigest()
                     if isinstance(evaluator_token, str) else "")
        if not evaluator_token or not hmac.compare_digest(token_sha, self._evaluator_token_sha):
            self._audit("access_denied", {"claim_key": claim_key, "principal": principal,
                                          "code": "evaluator_credential_invalid"})
            raise LockboxAccessDenied("evaluator_credential_invalid", "invalid lockbox evaluator token")

        if (not isinstance(producer, dict)
                or not isinstance(producer.get("producer_id"), str)
                or not isinstance(producer.get("weights_sha256"), str)
                or not _HEX64.fullmatch(producer["weights_sha256"])):
            raise LockboxAccessDenied("producer_invalid", "producer requires producer_id and weights_sha256")

        if require_invalidation_ledger and invalidated_subjects is None:
            self._audit("access_denied", {"claim_key": claim_key, "code": "invalidation_ledger_missing"})
            raise LockboxAccessDenied(
                "invalidation_ledger_missing",
                "authoritative Invalidation Ledger projection is required for sealed disclosure",
            )

        with _vault_interprocess_lock(self.lock_path):
            meta = _read_vault_record(self.meta_path)
            state = _read_vault_record(self.state_path, state=True)
            if int(state.get("seal_version", 1)) != int(meta.get("seal_version", 1)):
                raise LockboxAccessDenied(
                    "vault_commit_mismatch",
                    "lockbox state and metadata name different seal versions; disclosure is refused",
                )

            if meta.get("holdout_id") != holdout_id:
                self._audit("access_denied", {"claim_key": claim_key, "code": "holdout_mismatch"})
                raise LockboxAccessDenied("holdout_mismatch", "requested holdout_id does not match vault")

            try:
                gate_sha = self._verify_gate_receipt(
                    signed_gate_receipt,
                    producer=producer,
                    holdout_id=holdout_id,
                    invalidated_subjects=set(invalidated_subjects or ()),
                    computed_gate_verdict=computed_gate_verdict,
                )
            except LockboxAccessDenied as exc:
                self._audit("access_denied", {"claim_key": claim_key, "code": exc.code,
                                              "producer_id": producer["producer_id"]})
                raise

            seal_version = int(meta.get("seal_version", 1))
            triple = {
                "seal_version": seal_version,
                "producer_id": producer["producer_id"],
                "producer_sha256": producer["weights_sha256"],
                "holdout_id": holdout_id,
                "holdout_sha256": meta["holdout_sha256"],
                "gate_receipt_sha256": gate_sha,
            }
            if split_mode is not None:
                triple["split_mode"] = split_mode
            triple_sha = canonical_digest(triple)

            state.setdefault("claims", {})
            state.setdefault("consumed_overrides", {})

            existing_claim = state["claims"].get(claim_key)
            if existing_claim is not None:
                if existing_claim["triple_sha256"] != triple_sha:
                    self._audit("access_denied", {"claim_key": claim_key, "code": "claim_conflict"})
                    raise LockboxAccessDenied(
                        "claim_conflict", "claim_key already bound to a different lockbox triple"
                    )
                if operator_override is not None:
                    ovr_check = self._verify_override(
                        operator_override,
                        producer_sha256=producer["weights_sha256"],
                        holdout_sha256=meta["holdout_sha256"],
                        gate_receipt_sha256=gate_sha,
                        producer_id=producer["producer_id"],
                        holdout_id=holdout_id,
                    )
                    if existing_claim.get("override_id") != ovr_check["override_id"]:
                        self._audit("access_denied", {"claim_key": claim_key, "code": "override_conflict"})
                        raise LockboxAccessDenied(
                            "override_conflict",
                            "claim_key already recorded under a different override identity",
                        )
                if existing_claim.get("status") == "disclosing":
                    existing_claim = {**existing_claim, "status": "outcome_unknown", "outcome_unknown": True}
                    state["claims"][claim_key] = existing_claim
                    if (state.get("active_receipt") or {}).get("claim_key") == claim_key:
                        state["active_receipt"] = existing_claim
                    state["status"] = "outcome_unknown"
                    strict_atomic_write_text(self.state_path, json.dumps(state, sort_keys=True))
                    strict_fsync_parent(self.state_path)
                    self._audit("disclosure_outcome_unknown", {
                        "claim_key": claim_key,
                        "triple_sha256": triple_sha,
                    })
                else:
                    self._audit("disclosure_replayed", {
                        "claim_key": claim_key,
                        "triple_sha256": triple_sha,
                        "status": existing_claim.get("status", "disclosed"),
                    })
                return self._format_replayed_outcome(existing_claim, state)

            override_payload = None
            if state.get("disclosed"):
                active = state.get("active_receipt") or {}
                if active.get("triple_sha256") == triple_sha and operator_override is None:
                    if active.get("status") in ("disclosing", "outcome_unknown"):
                        settled_unknown = {
                            **active,
                            "status": "outcome_unknown",
                            "outcome_unknown": True,
                        }
                        state["status"] = "outcome_unknown"
                        state["active_receipt"] = settled_unknown
                        state["claims"][claim_key] = settled_unknown
                        strict_atomic_write_text(self.state_path, json.dumps(state, sort_keys=True))
                        strict_fsync_parent(self.state_path)
                        self._audit("disclosure_outcome_unknown", {
                            "claim_key": claim_key,
                            "triple_sha256": triple_sha,
                        })
                        return self._format_replayed_outcome(settled_unknown, state)
                    state["claims"][claim_key] = active
                    strict_atomic_write_text(self.state_path, json.dumps(state, sort_keys=True))
                    strict_fsync_parent(self.state_path)
                    self._audit("disclosure_replayed", {"claim_key": claim_key, "triple_sha256": triple_sha})
                    return self._format_replayed_outcome(active, state)
                if operator_override is None:
                    self._audit("access_denied", {
                        "claim_key": claim_key,
                        "code": "lockbox_already_spent",
                        "producer_id": producer["producer_id"],
                    })
                    raise LockboxAccessDenied(
                        "lockbox_already_spent",
                        "lockbox was already disclosed; a second model requires a signed operator_override",
                    )
                try:
                    override_payload = self._verify_override(
                        operator_override,
                        producer_sha256=producer["weights_sha256"],
                        holdout_sha256=meta["holdout_sha256"],
                        gate_receipt_sha256=gate_sha,
                        producer_id=producer["producer_id"],
                        holdout_id=holdout_id,
                    )
                except LockboxAccessDenied as exc:
                    self._audit("access_denied", {"claim_key": claim_key, "code": exc.code})
                    raise
                if override_payload["override_id"] in state["consumed_overrides"]:
                    self._audit("access_denied", {
                        "claim_key": claim_key,
                        "code": "override_already_consumed",
                        "override_id": override_payload["override_id"],
                    })
                    raise LockboxAccessDenied(
                        "override_already_consumed",
                        f"operator_override {override_payload['override_id']!r} was already consumed "
                        "and cannot authorize another claim or lockbox triple",
                    )
            elif operator_override is not None:
                try:
                    override_payload = self._verify_override(
                        operator_override,
                        producer_sha256=producer["weights_sha256"],
                        holdout_sha256=meta["holdout_sha256"],
                        gate_receipt_sha256=gate_sha,
                        producer_id=producer["producer_id"],
                        holdout_id=holdout_id,
                    )
                except LockboxAccessDenied as exc:
                    self._audit("access_denied", {"claim_key": claim_key, "code": exc.code})
                    raise
                if override_payload["override_id"] in state["consumed_overrides"]:
                    self._audit("access_denied", {
                        "claim_key": claim_key,
                        "code": "override_already_consumed",
                        "override_id": override_payload["override_id"],
                    })
                    raise LockboxAccessDenied(
                        "override_already_consumed",
                        f"operator_override {override_payload['override_id']!r} was already consumed",
                    )

            # P0-01 + C5-03: Persist and fsync the durable `disclosing` intent (consuming the
            # disclosure slot and any single-use override_id) BEFORE touching unsealed bytes!
            prev_consumed, prev_confirmed = self._state_counters(state)
            epoch = int(state.get("epoch", 0)) + 1
            disclosures_consumed = prev_consumed + 1
            intent = {
                "version": 1,
                "status": "disclosing",
                "outcome_unknown": True,
                "disclosure_id": f"lockbox-epoch-{epoch}",
                "epoch": epoch,
                "seal_version": seal_version,
                "claim_key": claim_key,
                "triple": triple,
                "triple_sha256": triple_sha,
                "metrics": None,
                "override_id": override_payload["override_id"] if override_payload else None,
                "started_at": time.time(),
            }
            state["disclosed"] = True
            state["status"] = "disclosing"
            state["epoch"] = epoch
            state["disclosures_consumed"] = disclosures_consumed
            state["confirmed_reads"] = prev_confirmed
            state["physical_read_count"] = prev_confirmed
            state["active_receipt"] = intent
            state["claims"][claim_key] = intent
            if override_payload is not None:
                state["consumed_overrides"][override_payload["override_id"]] = {
                    "claim_key": claim_key,
                    "triple_sha256": triple_sha,
                    "epoch": epoch,
                    "seal_version": seal_version,
                    "approved_by": override_payload["approved_by"],
                }
            strict_atomic_write_text(self.state_path, json.dumps(state, sort_keys=True))
            strict_fsync_parent(self.state_path)
            self._audit("disclosure_intent_recorded", {
                "claim_key": claim_key,
                "epoch": epoch,
                "producer_id": producer["producer_id"],
                "triple_sha256": triple_sha,
                "disclosures_consumed": disclosures_consumed,
                **({"override_id": override_payload["override_id"]} if override_payload else {}),
            })

            committed = False
            try:
                plaintext = self._read_unsealed_bytes_locked(meta)
                if _fault_after_read is not None:
                    _fault_after_read(plaintext)
                metrics = scorer_fn(plaintext)
                if not isinstance(metrics, dict):
                    raise LockboxAccessDenied(
                        "scorer_invalid", "lockbox scorer_fn must return a metrics dict"
                    )

                confirmed_reads = prev_confirmed + 1
                receipt = {
                    "version": 1,
                    "status": "disclosed",
                    "outcome_unknown": False,
                    "disclosure_id": f"lockbox-epoch-{epoch}",
                    "epoch": epoch,
                    "seal_version": seal_version,
                    "claim_key": claim_key,
                    "triple": triple,
                    "triple_sha256": triple_sha,
                    "metrics": metrics,
                    "override_id": override_payload["override_id"] if override_payload else None,
                    "disclosed_at": time.time(),
                }
                state["status"] = "disclosed"
                state["confirmed_reads"] = confirmed_reads
                state["physical_read_count"] = confirmed_reads
                state["active_receipt"] = receipt
                state["claims"][claim_key] = receipt
                strict_atomic_write_text(self.state_path, json.dumps(state, sort_keys=True))
                strict_fsync_parent(self.state_path)
                committed = True
            finally:
                if not committed:
                    unknown_record = {
                        **intent,
                        "status": "outcome_unknown",
                        "outcome_unknown": True,
                    }
                    state["status"] = "outcome_unknown"
                    state["active_receipt"] = unknown_record
                    state["claims"][claim_key] = unknown_record
                    try:
                        strict_atomic_write_text(self.state_path, json.dumps(state, sort_keys=True))
                        strict_fsync_parent(self.state_path)
                        self._audit("disclosure_outcome_unknown", {
                            "claim_key": claim_key,
                            "epoch": epoch,
                            "triple_sha256": triple_sha,
                        })
                    except OSError:
                        pass

            self._audit(
                "operator_override_disclosed" if override_payload else "lockbox_disclosed",
                {
                    "claim_key": claim_key,
                    "epoch": epoch,
                    "producer_id": producer["producer_id"],
                    "triple_sha256": triple_sha,
                    "disclosures_consumed": disclosures_consumed,
                    "confirmed_reads": confirmed_reads,
                    **({"override_id": override_payload["override_id"],
                        "approved_by": override_payload["approved_by"]}
                       if override_payload else {}),
                },
            )
            return {
                **receipt,
                "replayed": False,
                "disclosures_consumed": disclosures_consumed,
                "confirmed_reads": confirmed_reads,
                "physical_read_count": confirmed_reads,
            }


__all__ = [
    "LockboxAccessDenied",
    "LockboxDisclosureGuard",
    "probe_training_lockbox_isolation",
    "run_under_training_lockbox_fence",
    "sign_dev_gate_receipt",
    "sign_lockbox_override",
]
