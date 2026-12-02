"""Zero-rewrite external command attempts with durable idempotency receipts.

A receipt is the authority for one invocation, not a native LoopLab run or an evaluator-verified
result. Claims are serialized across processes; retries return the original outcome and never
spawn twice. The child inherits no secret-named environment, while persisted output is screened
independently by the standard redactor.
"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import signal
import stat
import sys
import time
import uuid
from collections.abc import Mapping
from pathlib import Path

from looplab.core.admission_registry import AdmissionRefusal, check_pre_lease_admission
from looplab.core.artifact_manifest import verify_file
from looplab.core.attempt_identity import redact_argv, resolved_launch
from looplab.core.atomicio import atomic_write_text, same_file_kind
from looplab.core.envsafe import is_secret_env
from looplab.core.errors import ConfigRefusal
from looplab.core.external_telemetry import (
    CliTelemetryCapture,
    cli_agent_family,
    normalize_cli_revision,
    read_cli_revision,
)
from looplab.core.pathsafe import is_reparse
from looplab.core.redact import redact_output_tail
from looplab.core.runtime_build import attempt_runtime_builds
from looplab.events.eventstore import interprocess_lock

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_TERMINAL = {"succeeded", "failed", "aborted", "outcome_unknown"}
_RETRY_UNKNOWN_AFTER_S = 30.0
_RETRY_WAIT_CAP_S = 86400.0


class ExternalAttemptRefusal(ConfigRefusal):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def _profile(value) -> dict:
    if value in ("default", "agent-minimal", "cpu", "gpu-smoke"):
        timeout = {"default": 86400.0, "agent-minimal": 86400.0,
                   "cpu": 3600.0, "gpu-smoke": 300.0}[value]
        return {"name": value, "wall_timeout_s": timeout,
                "max_gpu_seconds": timeout, "max_attempts": 1}
    path = Path(value)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExternalAttemptRefusal("profile_unavailable", f"invalid wrap profile {value!r}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ExternalAttemptRefusal("profile_invalid", "a wrap profile must be a JSON object")
    out = {"name": str(path.resolve()), "wall_timeout_s": raw.get("wall_timeout_s"),
           "max_gpu_seconds": raw.get("max_gpu_seconds"), "max_attempts": raw.get("max_attempts", 1)}
    for key in ("wall_timeout_s", "max_gpu_seconds"):
        number = out[key]
        if type(number) not in (int, float) or isinstance(number, bool) \
                or not math.isfinite(number) or number <= 0:
            raise ExternalAttemptRefusal("budget_refused", f"wrap profile needs positive {key}")
        out[key] = float(number)
    if type(out["max_attempts"]) is not int or out["max_attempts"] != 1:
        raise ExternalAttemptRefusal("budget_refused", "wrap currently permits exactly one attempt per key")
    out["wall_timeout_s"] = min(out["wall_timeout_s"], 86400.0)
    return out


def _receipt_path(run_root: Path, name: str, key: str) -> Path:
    return run_root / name / "attempts" / f"{_digest(key)[:32]}.json"


def _open_contained_attempts_dir(run_root: Path, name: str) -> tuple[Path, int | None, tuple[int, ...]]:
    """Create and verify `<run_root>/<name>/attempts` without following symlinks or reparse points."""
    raw_root = Path(run_root)
    try:
        raw_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root_lst = raw_root.lstat()
        if is_reparse(root_lst) or not stat.S_ISDIR(root_lst.st_mode):
            raise ExternalAttemptRefusal(
                "receipt_path_unsafe", f"run_root {raw_root} must be a plain directory"
            )
        canonical_root = raw_root.resolve(strict=True)
        canon_lst = canonical_root.lstat()
        if is_reparse(canon_lst) or not stat.S_ISDIR(canon_lst.st_mode):
            raise ExternalAttemptRefusal(
                "receipt_path_unsafe", f"resolved run_root {canonical_root} is not a plain directory"
            )
    except ExternalAttemptRefusal:
        raise
    except OSError as exc:
        raise ExternalAttemptRefusal(
            "receipt_path_unsafe", f"cannot prepare run_root {raw_root}: {exc}"
        ) from exc

    attempts_path = canonical_root / name / "attempts"
    if os.name == "nt":
        cur = canonical_root
        for comp in (name, "attempts"):
            cur = cur / comp
            try:
                cur.mkdir(mode=0o700)
            except FileExistsError:
                pass
            st = cur.lstat()
            if is_reparse(st) or not stat.S_ISDIR(st.st_mode):
                raise ExternalAttemptRefusal(
                    "receipt_path_unsafe", f"attempt path component {cur} is not a plain directory"
                )
        resolved = attempts_path.resolve(strict=True)
        if canonical_root not in resolved.parents:
            raise ExternalAttemptRefusal(
                "receipt_path_unsafe", f"attempts directory {attempts_path} escapes run_root"
            )
        return attempts_path, None, same_file_kind(attempts_path.lstat())

    dir_flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    geteuid = getattr(os, "geteuid", None)
    try:
        parent_fd = os.open(canonical_root, dir_flags)
    except OSError as exc:
        raise ExternalAttemptRefusal(
            "receipt_path_unsafe", f"cannot open run_root {canonical_root}: {exc}"
        ) from exc
    try:
        for comp in (name, "attempts"):
            try:
                os.mkdir(comp, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            try:
                lst = os.stat(comp, dir_fd=parent_fd, follow_symlinks=False)
            except OSError as exc:
                raise ExternalAttemptRefusal(
                    "receipt_path_unsafe", f"cannot inspect {comp} under {canonical_root}: {exc}"
                ) from exc
            if is_reparse(lst) or not stat.S_ISDIR(lst.st_mode):
                raise ExternalAttemptRefusal(
                    "receipt_path_unsafe",
                    f"attempt directory component {comp!r} must be a plain directory, not a symlink",
                )
            child_fd = os.open(comp, dir_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = child_fd
            fst = os.fstat(parent_fd)
            if (is_reparse(fst) or not stat.S_ISDIR(fst.st_mode)
                    or same_file_kind(fst) != same_file_kind(lst)):
                raise ExternalAttemptRefusal(
                    "receipt_path_unsafe",
                    f"attempt directory component {comp!r} changed identity during open",
                )
            if geteuid is not None and fst.st_uid != geteuid():
                raise ExternalAttemptRefusal(
                    "receipt_path_unsafe",
                    f"attempt directory component {comp!r} belongs to uid {fst.st_uid}",
                )
        path_lst = attempts_path.lstat()
        fst = os.fstat(parent_fd)
        resolved = attempts_path.resolve(strict=True)
        if (is_reparse(path_lst) or same_file_kind(path_lst) != same_file_kind(fst)
                or canonical_root not in resolved.parents):
            raise ExternalAttemptRefusal(
                "receipt_path_unsafe",
                f"attempts directory {attempts_path} failed containment or identity verification",
            )
        return attempts_path, parent_fd, same_file_kind(fst)
    except BaseException:
        os.close(parent_fd)
        raise


def _verify_attempts_dir_unchanged(
    path: Path, dir_fd: int | None, dir_kind: tuple[int, ...] | None
) -> None:
    if dir_kind is None:
        return
    try:
        lst = path.parent.lstat()
    except OSError as exc:
        raise ExternalAttemptRefusal(
            "receipt_path_unsafe", f"attempts directory {path.parent} became unreadable: {exc}"
        ) from exc
    if is_reparse(lst) or not stat.S_ISDIR(lst.st_mode) or same_file_kind(lst) != dir_kind:
        raise ExternalAttemptRefusal(
            "receipt_path_unsafe",
            f"attempts directory {path.parent} was replaced or converted to a link",
        )
    for entry_name in (path.name, f"{path.name}.lock"):
        try:
            est = (
                os.stat(entry_name, dir_fd=dir_fd, follow_symlinks=False)
                if dir_fd is not None and os.name != "nt"
                else (path.parent / entry_name).lstat()
            )
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ExternalAttemptRefusal(
                "receipt_path_unsafe", f"cannot inspect receipt entry {entry_name}: {exc}"
            ) from exc
        if is_reparse(est) or not stat.S_ISREG(est.st_mode):
            raise ExternalAttemptRefusal(
                "receipt_path_unsafe",
                f"receipt entry {entry_name} is not a plain regular file",
            )


def _read(path: Path, *, dir_fd: int | None = None, dir_kind: tuple[int, ...] | None = None) -> dict:
    _verify_attempts_dir_unchanged(path, dir_fd, dir_kind)
    try:
        if dir_fd is not None and os.name != "nt":
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            fd = os.open(path.name, flags, dir_fd=dir_fd)
            try:
                fst = os.fstat(fd)
                if is_reparse(fst) or not stat.S_ISREG(fst.st_mode):
                    raise ExternalAttemptRefusal(
                        "receipt_path_unsafe", f"receipt {path} is not a regular file"
                    )
                with os.fdopen(fd, "r", encoding="utf-8") as fh:
                    fd = -1
                    raw_text = fh.read()
            finally:
                if fd >= 0:
                    os.close(fd)
            row = json.loads(raw_text)
        else:
            if path.is_symlink():
                raise ExternalAttemptRefusal(
                    "receipt_path_unsafe", f"receipt {path} may not be a symlink"
                )
            row = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ExternalAttemptRefusal:
        raise
    except (OSError, ValueError) as exc:
        if isinstance(exc, OSError) and exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
            raise ExternalAttemptRefusal(
                "receipt_path_unsafe", f"receipt {path} may not be a symlink"
            ) from exc
        raise ExternalAttemptRefusal("receipt_unreadable", f"cannot read external receipt {path}: {exc}") from exc
    if not isinstance(row, dict) or not isinstance(row.get("request_digest"), str):
        raise ExternalAttemptRefusal("receipt_invalid", f"invalid external receipt {path}")
    return row


def _write(
    path: Path,
    row: dict,
    *,
    dir_fd: int | None = None,
    dir_kind: tuple[int, ...] | None = None,
) -> None:
    _verify_attempts_dir_unchanged(path, dir_fd, dir_kind)
    payload = json.dumps(row, sort_keys=True, ensure_ascii=False).encode("utf-8")
    if dir_fd is not None and os.name != "nt":
        tmp_name = f".{path.name}.{uuid.uuid4().hex}.tmp"
        flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        fd = os.open(tmp_name, flags, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            _verify_attempts_dir_unchanged(path, dir_fd, dir_kind)
            os.replace(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        finally:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        return
    atomic_write_text(path, payload.decode("utf-8"), mode=0o600)


def _unlink_receipt(
    path: Path, *, dir_fd: int | None = None, dir_kind: tuple[int, ...] | None = None
) -> None:
    _verify_attempts_dir_unchanged(path, dir_fd, dir_kind)
    if dir_fd is not None and os.name != "nt":
        try:
            os.unlink(path.name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
    else:
        path.unlink(missing_ok=True)


def _mark_unknown(
    path: Path,
    row: dict,
    reason: str,
    *,
    only_if_same=False,
    dir_fd: int | None = None,
    dir_kind: tuple[int, ...] | None = None,
) -> dict:
    _verify_attempts_dir_unchanged(path, dir_fd, dir_kind)
    with interprocess_lock(Path(str(path) + ".lock"), required=True):
        current = _read(path, dir_fd=dir_fd, dir_kind=dir_kind)
        if current.get("status") in _TERMINAL or (only_if_same and any(
                current.get(key) != row.get(key) for key in ("status", "pid", "pid_starttime"))):
            return current
        current.update({"status": "outcome_unknown", "exit_code": None,
                        "unknown_reason": reason[:500], "finished_at": time.time()})
        _write(path, current, dir_fd=dir_fd, dir_kind=dir_kind)
        return current


def _windows_process_snapshot(pid: int) -> tuple[bool | None, int | None]:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    get_times = kernel32.GetProcessTimes
    get_times.argtypes = [wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME) for _ in range(4))]
    get_times.restype = wintypes.BOOL
    get_exit = kernel32.GetExitCodeProcess
    get_exit.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    get_exit.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    ctypes.set_last_error(0)
    handle = open_process(0x1000, False, pid)
    if not handle:
        return (False, None) if ctypes.get_last_error() == 87 else (None, None)
    try:
        creation, exit_, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not get_times(handle, *(ctypes.byref(value) for value in (creation, exit_, kernel, user))):
            return None, None
        exit_code = wintypes.DWORD()
        if not get_exit(handle, ctypes.byref(exit_code)):
            return None, None
        started = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return exit_code.value == 259, started
    finally:
        close_handle(handle)


class _ProcessResourceTracker:
    """Collect Windows job totals or the platform's fallback process counters."""

    def __init__(self) -> None:
        self._win_handle = None
        self._rusage_before = None
        if os.name != "nt":
            try:
                import resource
                self._rusage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
            except (OSError, ValueError, AttributeError, ImportError):
                self._rusage_before = None

    def attach(self, pid: int) -> None:
        if os.name != "nt" or type(pid) is not int or pid <= 0:
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_process = kernel32.OpenProcess
            open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_process.restype = wintypes.HANDLE
            handle = open_process(0x1000, False, pid)
            if handle:
                self._win_handle = handle
        except (OSError, ValueError, TypeError, AttributeError, ImportError):
            self._win_handle = None

    def collect_and_close(self, job_usage: dict | None = None) -> dict | None:
        if os.name == "nt":
            handle = self._win_handle
            self._win_handle = None
            if not handle:
                return job_usage
            try:
                import ctypes
                from ctypes import wintypes

                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                get_times = kernel32.GetProcessTimes
                get_times.argtypes = [
                    wintypes.HANDLE,
                    *(ctypes.POINTER(wintypes.FILETIME) for _ in range(4)),
                ]
                get_times.restype = wintypes.BOOL
                close_handle = kernel32.CloseHandle
                close_handle.argtypes = [wintypes.HANDLE]
                close_handle.restype = wintypes.BOOL

                class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                    _fields_ = [
                        ("cb", wintypes.DWORD),
                        ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t),
                    ]

                try:
                    peak_rss: int | None = None
                    counters = _PROCESS_MEMORY_COUNTERS()
                    counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
                    get_mem = getattr(kernel32, "K32GetProcessMemoryInfo", None)
                    if get_mem is None:
                        psapi = ctypes.WinDLL("psapi", use_last_error=True)
                        get_mem = psapi.GetProcessMemoryInfo
                    get_mem.argtypes = [
                        wintypes.HANDLE,
                        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
                        wintypes.DWORD,
                    ]
                    get_mem.restype = wintypes.BOOL
                    if get_mem(handle, ctypes.byref(counters), counters.cb):
                        peak_rss = int(counters.PeakWorkingSetSize)
                    if job_usage is not None:
                        if job_usage.get("peak_rss_bytes") is None and peak_rss is not None:
                            job_usage = dict(job_usage, peak_rss_bytes=peak_rss)
                        return job_usage
                    creation, exit_, kernel, user = (wintypes.FILETIME() for _ in range(4))
                    if not get_times(
                        handle, *(ctypes.byref(v) for v in (creation, exit_, kernel, user))
                    ):
                        return None
                    kernel_s = ((kernel.dwHighDateTime << 32) | kernel.dwLowDateTime) * 1e-7
                    user_s = ((user.dwHighDateTime << 32) | user.dwLowDateTime) * 1e-7
                    return {
                        "cpu_user_seconds": round(user_s, 6),
                        "cpu_system_seconds": round(kernel_s, 6),
                        "cpu_total_seconds": round(user_s + kernel_s, 6),
                        "peak_rss_bytes": peak_rss,
                        "source": "win32_process_times",
                    }
                finally:
                    close_handle(handle)
            except (OSError, ValueError, TypeError, AttributeError, ImportError):
                return job_usage

        if self._rusage_before is None:
            return None
        try:
            import resource

            after = resource.getrusage(resource.RUSAGE_CHILDREN)
            user_s = max(0.0, float(after.ru_utime - self._rusage_before.ru_utime))
            sys_s = max(0.0, float(after.ru_stime - self._rusage_before.ru_stime))
            scale = 1 if sys.platform == "darwin" else 1024
            peak_rss = int(after.ru_maxrss) * scale if after.ru_maxrss > 0 else None
            return {
                "cpu_user_seconds": round(user_s, 6),
                "cpu_system_seconds": round(sys_s, 6),
                "cpu_total_seconds": round(user_s + sys_s, 6),
                "peak_rss_bytes": peak_rss,
                "source": "posix_rusage_children",
            }
        except (OSError, ValueError, TypeError, AttributeError, ImportError):
            return None


def _capture_attempt_outputs(
    working: Path,
    metrics_file: str | Path | None,
    per_query_file: str | Path | None,
    slice_key: str = "family",
) -> dict:
    """Read optional scalar `--metrics-file` and `--per-query-file` outputs produced by `wrap`."""
    import csv

    captured: dict = {}
    if metrics_file:
        mpath = Path(metrics_file)
        if not mpath.is_absolute():
            mpath = working / mpath
        try:
            mpath = mpath.resolve(strict=True)
            if is_reparse(mpath.lstat()) or not mpath.is_file():
                raise ValueError("metrics_file must be a regular file")
            raw_bytes = mpath.read_bytes()
            parsed = json.loads(raw_bytes.decode("utf-8"),
                                parse_constant=lambda val: (_ for _ in ()).throw(ValueError(val)))
            if not isinstance(parsed, dict):
                raise ValueError("metrics_file must contain a JSON object")
            scalars = {
                str(k): float(v)
                for k, v in parsed.items()
                if type(v) in (int, float) and not isinstance(v, bool) and math.isfinite(v)
            }
            captured["metrics"] = scalars
            captured["metrics_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        except (OSError, ValueError) as exc:
            captured["metrics_error"] = redact_output_tail(str(exc), entropy=True, env=os.environ)

    if per_query_file:
        pqpath = Path(per_query_file)
        if not pqpath.is_absolute():
            pqpath = working / pqpath
        try:
            pqpath = pqpath.resolve(strict=True)
            if is_reparse(pqpath.lstat()) or not pqpath.is_file():
                raise ValueError("per_query_file must be a regular file")
            raw_bytes = pqpath.read_bytes()
            text = raw_bytes.decode("utf-8-sig")
            suf = pqpath.suffix.lower()
            if suf in (".csv", ".tsv"):
                delim = "\t" if suf == ".tsv" else ","
                rows = [dict(r) for r in csv.DictReader(text.splitlines(), delimiter=delim)]
            elif suf == ".jsonl":
                rows = [json.loads(line) for line in text.splitlines() if line.strip()]
            else:
                obj = json.loads(text)
                rows = list(obj["rows"]) if isinstance(obj, dict) and isinstance(obj.get("rows"), list) else obj
            if not isinstance(rows, list) or not rows or any(not isinstance(r, dict) for r in rows):
                raise ValueError("per_query_file must contain row objects")
            numeric_cols: dict[str, list[float]] = {}
            slice_buckets: dict[str, dict[str, list[float]]] = {}
            for row in rows:
                cohort = str(row.get(slice_key) or "").strip() if slice_key else ""
                for col, val in row.items():
                    if col in ("id", "key", "keys", "query", "arena", "side", "split", slice_key):
                        continue
                    try:
                        num = float(val) if type(val) in (int, float, str) and str(val).strip() != "" else None
                    except ValueError:
                        num = None
                    if num is not None and math.isfinite(num):
                        numeric_cols.setdefault(col, []).append(num)
                        if cohort:
                            slice_buckets.setdefault(cohort, {}).setdefault(col, []).append(num)
            summary: dict = {
                "n_queries": len(rows),
                "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                "means": {col: round(sum(vals) / len(vals), 6) for col, vals in sorted(numeric_cols.items()) if vals},
            }
            if slice_buckets:
                summary["slices"] = {
                    cohort: {
                        col: round(sum(vals) / len(vals), 6)
                        for col, vals in sorted(cols.items())
                        if vals
                    }
                    for cohort, cols in sorted(slice_buckets.items())
                }
            captured["per_query_summary"] = summary
        except (OSError, ValueError) as exc:
            captured["per_query_error"] = redact_output_tail(str(exc), entropy=True, env=os.environ)

    return captured


def _pid_alive(row: dict) -> bool | None:
    """False only when this exact PID/starttime is gone; None means unsupported/unreadable."""
    pid, start = row.get("pid"), row.get("pid_starttime")
    if type(pid) is not int:
        return None
    if os.name == "nt":
        active, actual_start = _windows_process_snapshot(pid)
        if active is False:
            return False
        if active is None or type(start) is not int:
            return None
        return bool(active and actual_start == start)
    if not sys.platform.startswith("linux") or type(start) is not int:
        return None
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        fields = raw[raw.rindex(b")") + 2:].split()
        if int(fields[19]) != start:
            return False
        return fields[0] != b"Z"
    except (ValueError, IndexError):
        return None


def _replay(
    path: Path,
    digest: str,
    *,
    sleep=time.sleep,
    clock=time.monotonic,
    dir_fd: int | None = None,
    dir_kind: tuple[int, ...] | None = None,
) -> dict:
    started = clock()
    while True:
        row = _read(path, dir_fd=dir_fd, dir_kind=dir_kind)
        if row.get("request_digest") != digest:
            raise ExternalAttemptRefusal(
                "idempotency_conflict", "this idempotency key already names a different invocation")
        if row.get("status") in _TERMINAL:
            out_row = {**row, "replayed": True, "spawned": False}
            from looplab.harness import evaluation_faithfulness as faithfulness
            c_sidecar = faithfulness.external_contract_sidecar(path)
            if c_sidecar.is_file() and not c_sidecar.is_symlink():
                try:
                    binding = json.loads(c_sidecar.read_text(encoding="utf-8"))
                    out_row["evaluation_contract_binding"] = binding
                    out_row["evaluation_contract_verdict"] = faithfulness.external_receipt_verdict(
                        path, binding, observed_digests={}
                    )
                except (OSError, ValueError):
                    pass
            return out_row
        alive = _pid_alive(row)
        age = time.time() - float(row.get("claimed_at", time.time()))
        # A child reaps just BEFORE its parent writes the terminal receipt. Do not turn that tiny
        # settlement race into outcome_unknown; only a persistently unreconciled process is unknown.
        if alive is False and age >= _RETRY_UNKNOWN_AFTER_S:
            return {**_mark_unknown(path, row, "the recorded process exited without a terminal receipt",
                                     only_if_same=True, dir_fd=dir_fd, dir_kind=dir_kind),
                    "replayed": True, "spawned": False}
        if row.get("status") == "claimed" and alive is False and age >= _RETRY_UNKNOWN_AFTER_S:
            return {**_mark_unknown(path, row, "the claimant exited before recording a spawn",
                                     only_if_same=True, dir_fd=dir_fd, dir_kind=dir_kind),
                    "replayed": True, "spawned": False}
        if clock() - started >= _RETRY_WAIT_CAP_S:
            return {**row, "replayed": True, "spawned": False,
                    "unknown_reason": "the retry wait expired without a terminal receipt"}
        sleep(0.05)


def _gpu_request(spec: str, allocator=None) -> dict | None:
    text = str(spec if spec is not None else "auto:0").strip()
    if not text or text.lower() == "auto:0":
        return None
    if text.lower().startswith("auto:"):
        try:
            count = int(text.split(":", 1)[1])
        except ValueError as exc:
            raise ExternalAttemptRefusal("gpu_spec_invalid", f"invalid --gpus {spec!r}") from exc
        if count < 0:
            raise ExternalAttemptRefusal("gpu_spec_invalid", f"invalid --gpus {spec!r}")
        return None if count == 0 else {"count": count}
    if text.lower() == "all":
        if allocator is None:
            return {"all": True}
        count = len(allocator.inventory)
        if count <= 0:
            raise ExternalAttemptRefusal("gpu_unavailable", "no physical GPUs are visible")
        return {"count": count}
    parts = [part.strip() for part in text.split(",")]
    if not parts or any(not part for part in parts):
        raise ExternalAttemptRefusal("gpu_spec_invalid", f"invalid --gpus {spec!r}")
    return {"devices": parts}


def _environment(lease) -> dict:
    if lease is None:
        return {"CUDA_VISIBLE_DEVICES": ""}
    return {"CUDA_VISIBLE_DEVICES": lease.cuda_visible_devices,
            **getattr(lease, "group_env", {})}


def _external_score_spec(spec, working: Path) -> dict | None:
    """Validate the JSON policy early; credentials are resolved only for a fresh execution."""
    if spec is None:
        return None
    try:
        if not isinstance(spec, dict) or set(spec) - {"split_mode", "metric", "allow", "env", "lockbox"}:
            raise ValueError("invalid external score fields")
        normalized = json.loads(json.dumps(spec, allow_nan=False))
        split_mode = normalized.get("split_mode")
        if split_mode not in ("exploratory_reusable", "final_one_shot"):
            raise ValueError("invalid external score split mode")
        if not isinstance(normalized.get("metric", {}), dict):
            raise ValueError("external score metric reader must be an object")
        if not isinstance(normalized.get("env", {}), dict):
            raise ValueError("external score env must be an object")
        allow = []
        for entry in normalized.get("allow", []):
            if (not isinstance(entry, list) or len(entry) != 2
                    or not isinstance(entry[0], str) or not entry[0]
                    or entry[1] not in ("read", "readwrite")):
                raise ValueError("invalid external score allow entry")
            path = Path(entry[0])
            allow.append([str(path if path.is_absolute() else working / path), entry[1]])
        normalized["allow"] = allow
        lockbox = normalized.get("lockbox")
        if split_mode == "exploratory_reusable":
            if lockbox is not None:
                raise ValueError("exploratory score cannot declare a sealed lockbox")
            return normalized
        if not isinstance(lockbox, dict) or set(lockbox) - {
                "vault_dir", "holdout_id", "claim_key", "producer", "signed_gate_receipt",
                "invalidated_subjects", "computed_gate_verdict", "require_invalidation_ledger",
                "credentials_env"}:
            raise ValueError("final score requires a valid lockbox policy")
        for field in ("vault_dir", "holdout_id", "claim_key"):
            if not isinstance(lockbox.get(field), str) or not lockbox[field]:
                raise ValueError(f"lockbox {field} is required")
        for field in ("producer", "signed_gate_receipt"):
            if not isinstance(lockbox.get(field), dict):
                raise ValueError(f"lockbox {field} must be an object")
        vault = Path(lockbox["vault_dir"])
        lockbox["vault_dir"] = str(vault if vault.is_absolute() else working / vault)
        credentials = lockbox.get("credentials_env", {})
        if (not isinstance(credentials, dict) or any(
                not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name)
                for name in credentials.values())):
            raise ValueError("lockbox credentials must name environment variables")
        return normalized
    except (TypeError, ValueError) as exc:
        raise ExternalAttemptRefusal("external_score_invalid", str(exc)) from exc


def _external_score_runtime(spec: dict, working: Path) -> dict:
    from looplab.core.lockbox import LockboxDisclosureGuard
    from looplab.runtime.command_eval import read_metric

    def read_scores(output):
        value = read_metric(output, str(working), spec.get("metric") or {"kind": "stdout_json"})
        if value is None:
            raise RuntimeError("external scorer produced no valid metric")
        return {"metric": float(value)}

    result = {"split_mode": spec["split_mode"], "read_scores": read_scores,
              "env": spec.get("env") or {},
              "allow": [(Path(path), mode) for path, mode in spec.get("allow", [])]}
    if spec["split_mode"] == "exploratory_reusable":
        return result
    lockbox = spec["lockbox"]
    names = lockbox.get("credentials_env") or {}
    env_names = {"seal_key": "LOOPLAB_LOCKBOX_SEAL_KEY",
                 "gate_signing_key": "LOOPLAB_LOCKBOX_GATE_KEY",
                 "evaluator_token": "LOOPLAB_LOCKBOX_EVALUATOR_TOKEN", **names}
    values = {field: os.environ.get(name, "") for field, name in env_names.items()}
    if any(not values[field] for field in ("seal_key", "gate_signing_key", "evaluator_token")):
        raise ExternalAttemptRefusal(
            "external_score_credentials", "external final score credentials are unavailable")
    guard = LockboxDisclosureGuard(
        Path(lockbox["vault_dir"]), seal_key=values["seal_key"],
        gate_signing_key=values["gate_signing_key"], evaluator_token=values["evaluator_token"])
    disclosure = {field: lockbox[field] for field in
                  ("claim_key", "producer", "holdout_id", "signed_gate_receipt")}
    disclosure.update(principal="lockbox_evaluator", evaluator_token=values["evaluator_token"])
    for field in ("invalidated_subjects", "computed_gate_verdict", "require_invalidation_ledger"):
        if field in lockbox:
            disclosure[field] = lockbox[field]
    return {**result, "guard": guard, "disclosure": disclosure}


def run_argv(*args, **kwargs):
    """Late-bound runtime seam (kept patchable for admission-refusal tests)."""
    from looplab.runtime.sandbox import run_argv as implementation
    return implementation(*args, **kwargs)


def process_start_time(pid: int):
    if os.name == "nt":
        _active, started = _windows_process_snapshot(pid)
        return started
    from looplab.runtime.sandbox import process_start_time as implementation
    return implementation(pid)


def wrap_cli_telemetry_inputs(argv, working: Path, harness_meta, usage_jsonl) -> dict | None:
    if harness_meta is None and not (usage_jsonl or cli_agent_family(argv)):
        return None
    metadata = {}
    if harness_meta is not None:
        try:
            metadata = (normalize_cli_revision(harness_meta) if isinstance(harness_meta, Mapping)
                        else read_cli_revision(working / harness_meta))
        except (OSError, ValueError):
            raise ExternalAttemptRefusal(
                "harness_meta_invalid", "wrap needs JSON harness metadata with safe identifiers and SHA-256 fingerprints"
            ) from None
    return {"harness_meta": metadata, "usage_jsonl": str(working / usage_jsonl) if usage_jsonl else None}


def _settle_tree(ownership: dict, timeout: float) -> bool:
    from looplab.runtime.sandbox import owned_process_alive, process_ownership_alive

    def alive():
        leader = ownership.get("leader")
        return (bool(leader and owned_process_alive(*leader) is not False)
                or process_ownership_alive(ownership))

    deadline = time.monotonic() + timeout
    while alive():
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(left, 0.1))
    return True


def _record_quarantine_release(path, incarnation, acquired_at, devices, queued_at) -> None:
    from looplab.harness.gpu_telemetry import integrate_device_reservations

    path = Path(path)
    _, fd, kind = _open_contained_attempts_dir(path.parent.parent.parent, path.parent.parent.name)
    try:
        _verify_attempts_dir_unchanged(path, fd, kind)
        with interprocess_lock(Path(str(path) + ".lock"), required=True):
            row = _read(path, dir_fd=fd, dir_kind=kind)
            if row.get("incarnation") == incarnation:
                costs = integrate_device_reservations([{
                    "devices": devices, "queued_at": queued_at, "acquired_at": acquired_at,
                    "released_at": max(acquired_at, time.monotonic()),
                }])
                row.update(lease_released=True, descendants_settled=True,
                           gpu_hours=costs["gpu_hours"],
                           queue_wait_seconds=costs["queue_wait_seconds"])
                _write(path, row, dir_fd=fd, dir_kind=kind)
    finally:
        if fd is not None:
            os.close(fd)


def _quarantine_worker(ownership, descriptors, release_args) -> None:
    while not _settle_tree(ownership, 60):
        pass
    for descriptor in descriptors:
        os.close(descriptor)
    _record_quarantine_release(*release_args)


def _quarantine_lease(lease, ownership, release_args, on_released) -> None:
    import subprocess
    import threading

    guardian = None
    if sys.platform.startswith("linux") and hasattr(lease, "_handles"):
        # flock follows the open file descriptions into the guardian. Closing our copies without
        # LOCK_UN lets the quarantine survive the one-shot CLI returning its UNKNOWN receipt.
        handles = [*lease._handles, lease._global_handle]
        handles = [handle for handle in handles if handle is not None]
        descriptors = tuple(handle.fileno() for handle in handles)
        entry = ("import json,sys; from looplab.harness.external_attempts import _quarantine_worker; "
                 "_quarantine_worker(*json.loads(sys.argv[1]))")
        try:
            guardian = subprocess.Popen(
                [sys.executable, "-c", entry, json.dumps([ownership, descriptors, release_args])],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=descriptors, start_new_session=True,
            )
        except OSError:
            pass
        if guardian is not None:
            for handle in handles:
                handle.close()

    def reap():
        if guardian is not None:
            if guardian.wait() != 0:
                return
        else:
            while not _settle_tree(ownership, 60):
                pass
            lease.release()
            _record_quarantine_release(*release_args)
        if on_released is not None:
            on_released()

    threading.Thread(target=reap, name="looplab-attempt-quarantine", daemon=True).start()


def attempt_abort(path: Path, *, attempt_id: str, expected_incarnation: str) -> dict:
    """Request cancellation of one exact live invocation via its supervising wrapper."""
    path = Path(path)
    if path.parent.name != "attempts":
        raise ExternalAttemptRefusal("abort_invalid", "expected a wrapped attempt receipt")
    _, fd, kind = _open_contained_attempts_dir(path.parent.parent.parent, path.parent.parent.name)
    try:
        _verify_attempts_dir_unchanged(path, fd, kind)
        with interprocess_lock(Path(str(path) + ".lock"), required=True):
            row = _read(path, dir_fd=fd, dir_kind=kind)
            if (not attempt_id or not expected_incarnation or row.get("attempt_id") != attempt_id
                    or row.get("incarnation") != expected_incarnation):
                raise ExternalAttemptRefusal("attempt_changed", "attempt identity or incarnation changed")
            if row.get("abort_requested_at") is None:
                if row.get("status") != "running":
                    raise ExternalAttemptRefusal("attempt_not_running", "attempt is no longer running")
                row["abort_requested_at"] = time.time()
                _write(path, row, dir_fd=fd, dir_kind=kind)
            return {"attempt_id": attempt_id, "incarnation": expected_incarnation,
                    "status": row["status"], "abort_requested": True}
    finally:
        if fd is not None:
            os.close(fd)


def wrap_command(*, name: str, argv: list[str], run_root="runs", gpus: str = "auto:0",
                 profile: str = "default", idempotency_key: str = "", cwd=None,
                 allocator_factory=None, sleep=time.sleep, clock=time.monotonic,
                 config_files=None, data_slice=None, admission_registry=None,
                 stage: str = "fit", hypothesis: dict | None = None,
                 admission_audit_log=None, gpu_sampler=None,
                 telemetry_interval_s: float = 2.0,
                 max_gpu_seconds_cap: float | None = None,
                 on_lease_released=None,
                 metrics_file: str | Path | None = None,
                 per_query_file: str | Path | None = None,
                 harness_meta: str | Path | Mapping | None = None,
                 usage_jsonl: str | Path | None = None,
                 slice_key: str = "family", descendant_settle_timeout: float = 10.0,
                 arm_id: str | None = None, continuation: dict | None = None,
                 source_roots=(), evaluator_files=(), resolved_config: dict | None = None,
                 env_allowlist=("SEED", "ARM", "LCAP"), gpu_groups=None,
                 rendezvous_ports=None, rendezvous_host="127.0.0.1", legacy_mask=None,
                 external_score: dict | None = None,
                 evaluation_contract: dict | None = None) -> dict:
    """Execute argv exactly once under an external attempt receipt and return that receipt."""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or ".." in name:
        raise ExternalAttemptRefusal("name_invalid", "--name must be a safe 1-64 character slug")
    if not argv or not argv[0] or any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
        raise ExternalAttemptRefusal("argv_invalid", "wrap needs a non-empty argv after --")
    if (type(descendant_settle_timeout) not in (int, float)
            or not math.isfinite(descendant_settle_timeout) or descendant_settle_timeout < 0):
        raise ExternalAttemptRefusal("settle_invalid", "descendant settle timeout must be finite and nonnegative")
    if arm_id is not None and (not isinstance(arm_id, str) or not _NAME_RE.fullmatch(arm_id)):
        raise ExternalAttemptRefusal("arm_invalid", "arm_id must be a safe slug")
    working = Path(cwd) if cwd is not None else Path.cwd()
    try:
        working = working.resolve(strict=True)
    except OSError as exc:
        raise ExternalAttemptRefusal("cwd_unavailable", f"cannot resolve wrap cwd {working}: {exc}") from exc
    if not working.is_dir():
        raise ExternalAttemptRefusal("cwd_unavailable", f"wrap cwd is not a directory: {working}")
    telemetry_inputs = wrap_cli_telemetry_inputs(argv, working, harness_meta, usage_jsonl)
    cli_capture = telemetry_inputs is not None
    usage_path = telemetry_inputs["usage_jsonl"] if cli_capture else None
    prof = _profile(profile)
    config_files = config_files or []
    data_slice = data_slice or {}
    if not isinstance(config_files, list) or not isinstance(data_slice, dict):
        raise ExternalAttemptRefusal("launch_inputs_invalid",
                                     "config_files must be a list and data_slice an object")
    for cfg_row in config_files:
        if not isinstance(cfg_row, dict):
            raise ExternalAttemptRefusal("launch_inputs_invalid", "config_files entries must be objects")
        try:
            verify_file(working, cfg_row)
        except (OSError, ValueError) as exc:
            raise ExternalAttemptRefusal(
                "config_file_invalid",
                redact_output_tail(f"invalid config file: {exc}", entropy=True, env=os.environ),
            ) from exc
    gpu_spec = str(gpus if gpus is not None else "auto:0")
    want_gpu = _gpu_request(gpu_spec) is not None
    if max_gpu_seconds_cap is not None:
        if (type(max_gpu_seconds_cap) not in (int, float) or isinstance(max_gpu_seconds_cap, bool)
                or not math.isfinite(max_gpu_seconds_cap) or max_gpu_seconds_cap <= 0):
            raise ExternalAttemptRefusal("budget_refused", "max_gpu_seconds_cap must be positive")
    if want_gpu and prof["max_gpu_seconds"] < prof["wall_timeout_s"]:
        raise ExternalAttemptRefusal(
            "budget_refused", "GPU wall timeout exceeds the profile's max_gpu_seconds")
    external_score = _external_score_spec(external_score, working)
    if external_score is not None and (stage != "score" or cli_capture):
        raise ExternalAttemptRefusal(
            "external_score_invalid", "protected external scoring needs a score stage without CLI capture")
    validated_contract = None
    if evaluation_contract is not None:
        from pydantic import ValidationError
        from looplab.harness import evaluation_faithfulness as faithfulness
        try:
            if not isinstance(evaluation_contract, dict):
                raise ValueError("evaluation_contract must be an object")
            validated_contract = faithfulness.EvaluationContract.model_validate(evaluation_contract)
        except (TypeError, ValueError, ValidationError) as exc:
            raise ExternalAttemptRefusal("evaluation_contract_invalid", str(exc)) from exc
        prelim = faithfulness.verify(
            validated_contract,
            job_role=stage,
            expected_direction=None,
            execution_integrity_verified=None,
        )
        if prelim.get("status") == "rejected":
            raise ExternalAttemptRefusal(
                "evaluation_contract_rejected",
                str(prelim.get("reason") or "evaluation contract rejected before launch"),
            )
    try:
        launch_config = dict(resolved_config) if resolved_config is not None else {}
        if external_score is not None:
            launch_config["external_score"] = external_score
        if validated_contract is not None:
            launch_config["evaluation_contract"] = validated_contract.model_dump()
        launch = resolved_launch(
            argv=argv, cwd=working, env=dict(os.environ), config_files=config_files,
            data_slice=data_slice, source_roots=source_roots, evaluator_files=evaluator_files,
            resolved_config=launch_config or None, env_allowlist=env_allowlist,
            withhold_argv=cli_capture,
        )
    except (OSError, TypeError, ValueError) as exc:
        raise ExternalAttemptRefusal(
            "launch_inputs_invalid",
            redact_output_tail(f"invalid launch content: {exc}", entropy=True, env=os.environ),
        ) from exc
    admission_receipt = None
    if admission_registry is not None:
        h_spec = hypothesis if isinstance(hypothesis, dict) else {}
        admission_receipt = check_pre_lease_admission(
            admission_registry,
            stage=stage,
            factors=h_spec.get("factors"),
            new_factors=h_spec.get("new_factors"),
            operator_override=h_spec.get("operator_override"),
            technical_retry=bool(h_spec.get("technical_retry", False)),
            audit_log=admission_audit_log,
        )
    request = {"name": name, "argv": list(argv), "cwd": str(working),
               "gpus": gpu_spec, "profile": prof}
    if gpu_groups is not None:
        request["gpu_groups"] = gpu_groups
    if rendezvous_ports is not None:
        request["rendezvous_ports"] = rendezvous_ports
    if rendezvous_host != "127.0.0.1":
        request["rendezvous_host"] = rendezvous_host
    if legacy_mask is not None:
        request["legacy_mask"] = legacy_mask
    if arm_id is not None:
        request["arm_id"] = arm_id
    if descendant_settle_timeout != 10.0:
        request["descendant_settle_timeout"] = descendant_settle_timeout
    if continuation is not None:
        if continuation.get("arm_id") != arm_id or continuation.get("verdict") != "switch_runtime":
            raise ExternalAttemptRefusal("switch_invalid", "continuation does not bind the same arm")
        request["resumes_attempt_id"] = continuation["attempt_id"]
        request["resume_step"] = continuation["resume_step"]
        request["fullstate_sha256"] = continuation["fullstate"]["sha256"]
        request["prior_gpu_hours"] = continuation.get("prior_gpu_hours")
    identity = {**request, "resolved_launch": launch}
    if cli_capture:
        identity = {**identity, **telemetry_inputs}
    key = idempotency_key or _digest(identity)
    if len(key) > 200 or "\x00" in key:
        raise ExternalAttemptRefusal("key_invalid", "idempotency key is empty or too long")
    digest = _digest(identity)
    public_request = {**request, "argv": ["<withheld>"] if cli_capture else redact_argv(argv, os.environ),
                      "cwd": redact_output_tail(str(working), entropy=True, env=os.environ),
                      "profile": {**prof, "name": redact_output_tail(
                          prof["name"], entropy=True, env=os.environ)},
                      "resolved_launch": launch}
    attempts_dir, attempts_fd, attempts_kind = _open_contained_attempts_dir(Path(run_root), name)
    path = attempts_dir / f"{_digest(key)[:32]}.json"
    try:
        _verify_attempts_dir_unchanged(path, attempts_fd, attempts_kind)
        with interprocess_lock(Path(str(path) + ".lock"), required=True):
            existing = _read(path, dir_fd=attempts_fd, dir_kind=attempts_kind)
            if existing:
                replay = True
            else:
                replay = False
                row = {"version": 1, "trust": "external_observed", "status": "claimed",
                       "attempt_id": f"{name}:{path.stem}", "incarnation": uuid.uuid4().hex,
                       "key_digest": _digest(key), "artifacts_durable": False,
                       "request_digest": digest, **public_request,
                       **({"admission": admission_receipt} if admission_receipt is not None else {}),
                       "claimed_at": time.time(), "runtime_builds": attempt_runtime_builds(),
                       "pid": os.getpid(), "pid_starttime": process_start_time(os.getpid())}
                _write(path, row, dir_fd=attempts_fd, dir_kind=attempts_kind)
        if replay:
            return _replay(
                path, digest, sleep=sleep, clock=clock, dir_fd=attempts_fd, dir_kind=attempts_kind
            )

        # Deferred by layering and fast-path replay: load sandbox/allocator only when spawning.
        from looplab.runtime.sandbox import GpuPinUnenforceable

        lease = None
        lease_allocator = None
        ownership = {}
        settled = None
        spawn_started = False
        queue_started_at = clock()
        lease_acquired_at = None
        collector = None
        effective_wall_timeout_s = float(prof["wall_timeout_s"])
        try:
            score_runtime = (_external_score_runtime(external_score, working)
                             if external_score is not None else None)
            if want_gpu:
                from looplab.engine.resources import (
                    PerDeviceGpuAllocator,
                    default_gpu_host_lease_path,
                )
                if allocator_factory is None:
                    allocator_factory = PerDeviceGpuAllocator
                lease_allocator = allocator_factory(default_gpu_host_lease_path())
                request_gpu = _gpu_request(gpu_spec, lease_allocator)
                req_n = int(request_gpu.get("count") or len(request_gpu.get("devices") or ()) or 1)
                if max_gpu_seconds_cap is not None:
                    effective_wall_timeout_s = min(
                        effective_wall_timeout_s,
                        float(max_gpu_seconds_cap) / float(max(1, req_n)),
                    )
                deadline = clock() + effective_wall_timeout_s
                acquire_options = {**request_gpu, "attempt_id": row["attempt_id"],
                                   "incarnation": row["incarnation"]}
                for option, value in (("gpu_groups", gpu_groups),
                                      ("rendezvous_ports", rendezvous_ports),
                                      ("legacy_mask", legacy_mask)):
                    if value is not None:
                        acquire_options[option] = value
                if rendezvous_host != "127.0.0.1":
                    acquire_options["rendezvous_host"] = rendezvous_host
                while lease is None:
                    try:
                        lease = lease_allocator.acquire(**acquire_options)
                    except GpuPinUnenforceable as exc:
                        raise ExternalAttemptRefusal(
                            "gpu_unavailable" if "visible" in str(exc) else "gpu_spec_invalid",
                            str(exc)) from exc
                    if lease is None:
                        if clock() >= deadline:
                            raise ExternalAttemptRefusal(
                                "gpu_unavailable", "GPU lease did not become available within the budget")
                        sleep(0.05)
                lease_acquired_at = clock()
                if max_gpu_seconds_cap is not None and lease.physical_ids:
                    effective_wall_timeout_s = min(
                        float(prof["wall_timeout_s"]),
                        float(max_gpu_seconds_cap) / float(len(lease.physical_ids)),
                    )

            # Re-verify admission registry right before spawn so any critical bug or Kill-List
            # entry added while waiting in the GPU queue blocks execution and releases the lease.
            if admission_registry is not None and want_gpu:
                h_spec = hypothesis if isinstance(hypothesis, dict) else {}
                admission_receipt = check_pre_lease_admission(
                    admission_registry,
                    stage=stage,
                    factors=h_spec.get("factors"),
                    new_factors=h_spec.get("new_factors"),
                    operator_override=h_spec.get("operator_override"),
                    technical_retry=bool(h_spec.get("technical_retry", False)),
                    audit_log=admission_audit_log,
                )

            effective_sampler = gpu_sampler
            if want_gpu and effective_sampler is None:
                from looplab.harness.gpu_telemetry import nvidia_smi_gpu_sampler
                effective_sampler = nvidia_smi_gpu_sampler
            elif effective_sampler is False:
                effective_sampler = None

            effective_tel_interval = (
                float(telemetry_interval_s)
                if type(telemetry_interval_s) in (int, float)
                and not isinstance(telemetry_interval_s, bool)
                and math.isfinite(telemetry_interval_s)
                and telemetry_interval_s > 0
                else 2.0
            )
            if want_gpu and effective_sampler is not None and lease is not None and lease.physical_ids:
                from looplab.harness.gpu_telemetry import AttemptGpuTelemetryCollector
                collector = AttemptGpuTelemetryCollector(
                    attempt_id=f"{name}:{path.stem}",
                    phase=stage,
                    devices=list(lease.physical_ids),
                    expected_cadence_s=effective_tel_interval,
                    max_sample_gap_s=max(effective_tel_interval * 3.0, 0.5),
                )

            resource_tracker = _ProcessResourceTracker()
            launch_receipt = {}
            from looplab.harness.gpu_telemetry import attempt_telemetry_path

            log_path = path.with_suffix(".combined.log")
            telemetry_path = attempt_telemetry_path(path)
            for sidecar in (log_path, telemetry_path):
                fd = os.open(sidecar.name if attempts_fd is not None else sidecar,
                             os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=attempts_fd)
                os.close(fd)

            def spawned(proc):
                cancellation.process = proc
                resource_tracker.attach(proc.pid)
                start = process_start_time(proc.pid)
                if sys.platform.startswith("linux") and start is not None:
                    ownership["leader"] = (proc.pid, start)
                _verify_attempts_dir_unchanged(path, attempts_fd, attempts_kind)
                with interprocess_lock(Path(str(path) + ".lock"), required=True):
                    row = _read(path, dir_fd=attempts_fd, dir_kind=attempts_kind)
                    row.update({"status": "running", "child_pid": proc.pid,
                                "pid": proc.pid, "pid_starttime": start, "spawned_at": time.time()})
                    _write(path, row, dir_fd=attempts_fd, dir_kind=attempts_kind)

            env = _environment(lease)
            try:
                current_launch = resolved_launch(
                    argv=argv, cwd=working, env=dict(os.environ), config_files=config_files,
                    data_slice=data_slice, source_roots=source_roots, evaluator_files=evaluator_files,
                    resolved_config=launch_config or None, env_allowlist=env_allowlist,
                    withhold_argv=cli_capture,
                )
            except (OSError, TypeError, ValueError) as exc:
                raise ExternalAttemptRefusal(
                    "launch_content_changed",
                    redact_output_tail(str(exc), entropy=True, env=os.environ)) from exc
            if current_launch != launch:
                raise ExternalAttemptRefusal(
                    "launch_content_changed", "launch content changed while waiting for execution")
            if hasattr(lease_allocator, "verify_authority"):
                lease_allocator.verify_authority()
            _verify_attempts_dir_unchanged(path, attempts_fd, attempts_kind)
            with interprocess_lock(Path(str(path) + ".lock"), required=True):
                row = _read(path, dir_fd=attempts_fd, dir_kind=attempts_kind)
                row.update(status="running", log_path=log_path.name,
                           telemetry_path=telemetry_path.name,
                           devices=list(lease.physical_ids) if lease is not None else [],
                           lease_released=False if lease is not None else None)
                if admission_receipt is not None:
                    row["admission"] = admission_receipt
                _write(path, row, dir_fd=attempts_fd, dir_kind=attempts_kind)
            spawn_started = True
            stop_telemetry = None
            telemetry_thread = None
            if not cli_capture or collector is not None:
                import threading
                from looplab.harness.gpu_telemetry import append_telemetry, tail_bytes

                stop_telemetry = threading.Event()

                def _telemetry_loop():
                    previous_step = None
                    while not stop_telemetry.is_set():
                        tick = (collector.poll_once(effective_sampler, timestamp=clock())
                                if collector is not None else {"timestamp": clock()})
                        tail = tail_bytes(log_path, 8192).decode("utf-8", "replace")
                        matches = re.findall(r'["\']?\b(?:global_step|step)["\']?\s*[:= ]\s*(\d{1,15})', tail)
                        if matches:
                            step = int(matches[-1])
                            if step != previous_step:
                                tick["step"] = previous_step = step
                        if collector is not None and previous_step is not None:
                            tick["step"] = previous_step
                        if collector is not None or "step" in tick:
                            append_telemetry(telemetry_path, tick)
                        if stop_telemetry.wait(effective_tel_interval):
                            break

                telemetry_thread = threading.Thread(
                    target=_telemetry_loop, name=f"looplab-gpu-tel-{name}", daemon=True
                )
                telemetry_thread.start()
            cli_telemetry = CliTelemetryCapture(argv) if cli_capture else None
            capture_options = {}
            if not cli_capture:
                capture_options["log_path"] = str(log_path)
            if cli_telemetry is not None:
                capture_options["capture_output"] = False
                if usage_path is None:
                    capture_options["stdout_consumer"] = cli_telemetry.feed
            class Cancellation:
                applied = False
                process = None
                grace_end = None

                def is_set(self):
                    if self.grace_end is not None:
                        return time.monotonic() >= self.grace_end
                    current = _read(path, dir_fd=attempts_fd, dir_kind=attempts_kind)
                    self.applied = current.get("abort_requested_at") is not None
                    if not self.applied:
                        return False
                    self.grace_end = time.monotonic() + 0.5
                    if self.process is not None and os.name == "posix":
                        try:
                            os.killpg(self.process.pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        return False
                    return True

            cancellation = Cancellation()
            score_outcome = None
            try:
                if score_runtime is not None:
                    from looplab.engine.holdout import run_external_score

                    score_outcome = run_external_score(
                        stage=stage, argv=argv, cwd=working,
                        timeout=effective_wall_timeout_s, engine_env=env, **score_runtime,
                        launch_options={"on_spawn": spawned, "process_ownership": ownership,
                                        "cancel": cancellation, "launch_receipt": launch_receipt,
                                        **capture_options},
                    )
                    metrics = score_outcome.get("metrics")
                    rc = 0 if isinstance(metrics, dict) else None
                    out, err, timed_out = json.dumps(metrics or {}), "", False
                else:
                    rc, out, err, timed_out = run_argv(
                        argv, str(working), effective_wall_timeout_s, env,
                        max_output_bytes=65536, on_spawn=spawned,
                        process_ownership=ownership, cancel=cancellation,
                        launch_receipt=launch_receipt,
                        **capture_options,
                    )
            finally:
                resource_usage = resource_tracker.collect_and_close(
                    launch_receipt.pop("resource_usage", None))
                if stop_telemetry is not None:
                    stop_telemetry.set()
                if telemetry_thread is not None:
                    telemetry_thread.join(timeout=max(1.0, effective_tel_interval * 2.0))
            if collector is not None and effective_sampler is not None:
                collector.poll_once(effective_sampler, timestamp=clock())
            settled = _settle_tree(ownership, descendant_settle_timeout)
            captured_outputs = _capture_attempt_outputs(
                working, metrics_file, per_query_file, slice_key=slice_key
            ) if settled and not cancellation.applied else {}
            if cli_telemetry is not None:
                if usage_path is not None:
                    cli_telemetry.read(Path(usage_path))
                captured_outputs["harness_telemetry"] = cli_telemetry.finish(
                    telemetry_inputs["harness_meta"], source_id=f"{name}:{path.stem}")
            if score_outcome is not None:
                if isinstance(score_outcome.get("metrics"), dict):
                    captured_outputs["metrics"] = score_outcome["metrics"]
                for field in ("split_mode", "untouched_holdout"):
                    captured_outputs[field] = score_outcome[field]
            _verify_attempts_dir_unchanged(path, attempts_fd, attempts_kind)
            with interprocess_lock(Path(str(path) + ".lock"), required=True):
                row = _read(path, dir_fd=attempts_fd, dir_kind=attempts_kind)
                declared_credentials = set()
                if external_score is not None and external_score.get("lockbox") is not None:
                    declared_credentials = {
                        "LOOPLAB_LOCKBOX_SEAL_KEY", "LOOPLAB_LOCKBOX_GATE_KEY",
                        "LOOPLAB_LOCKBOX_EVALUATOR_TOKEN",
                        *((external_score["lockbox"].get("credentials_env") or {}).values()),
                    }
                secret_names = sorted({key for key, value in os.environ.items()
                                       if is_secret_env(key, value) or key in declared_credentials})
                public_env = {} if cli_capture else {
                    key: redact_output_tail(value, entropy=True, env=os.environ)
                    for key, value in os.environ.items()
                    if key not in declared_credentials and not is_secret_env(key, value)
                }
                score_unknown = bool(score_outcome and score_outcome.get("outcome_unknown"))
                status = ("outcome_unknown" if not settled or score_unknown
                          else "aborted" if cancellation.applied
                          else "failed" if rc is None or rc or timed_out else "succeeded")
                row.update({"status": status, "descendants_settled": settled,
                            "gate_verdict": "unverified",
                            "exit_code": rc, "timed_out": bool(timed_out and not cancellation.applied),
                            "process_exited": True,
                            "lease_released": None if lease is None else False,
                            "finished_at": time.time(),
                            "stdout_tail": "" if cli_capture else redact_output_tail(
                                out, entropy=True, env=os.environ),
                            "stderr_tail": "" if cli_capture else redact_output_tail(
                                err, entropy=True, env=os.environ),
                            "environment": public_env, "secret_env_names": secret_names,
                            "devices": lease.physical_ids if lease is not None else []})
                if not settled:
                    row["unknown_reason"] = "process tree did not settle within the configured timeout"
                row.update(launch_receipt)
                if lease is None and continuation is not None:
                    row["cumulative_gpu_hours"] = request["prior_gpu_hours"]
                if resource_usage is not None:
                    row["resource_usage"] = resource_usage
                if captured_outputs:
                    row.update(captured_outputs)
                _write(path, row, dir_fd=attempts_fd, dir_kind=attempts_kind)
        except BaseException as exc:
            try:
                _verify_attempts_dir_unchanged(path, attempts_fd, attempts_kind)
                has_receipt = bool(_read(path, dir_fd=attempts_fd, dir_kind=attempts_kind))
            except ExternalAttemptRefusal:
                has_receipt = False
            if has_receipt:
                if not spawn_started and isinstance(exc, (ExternalAttemptRefusal, AdmissionRefusal)):
                    with interprocess_lock(Path(str(path) + ".lock"), required=True):
                        current = _read(path, dir_fd=attempts_fd, dir_kind=attempts_kind)
                        if current.get("status") == "claimed":
                            _unlink_receipt(path, dir_fd=attempts_fd, dir_kind=attempts_kind)
                else:
                    _mark_unknown(
                        path,
                        _read(path, dir_fd=attempts_fd, dir_kind=attempts_kind),
                        "telemetry-enabled command failed before terminal" if cli_capture else
                        redact_output_tail(f"{type(exc).__name__}: {exc}", entropy=True, env=os.environ),
                        dir_fd=attempts_fd,
                        dir_kind=attempts_kind,
                    )
            if isinstance(exc, (ExternalAttemptRefusal, AdmissionRefusal)):
                raise
            if cli_capture:
                raise ExternalAttemptRefusal(
                    "spawn_failed", "telemetry-enabled command failed before terminal"
                ) from None
            raise ExternalAttemptRefusal("spawn_failed", redact_output_tail(
                f"external attempt failed before terminal: {exc}", entropy=True, env=os.environ)) from exc
        finally:
            if lease_allocator is not None:
                lease_allocator.cancel_pending()
            if lease is not None:
                if settled is True or (settled is None and _settle_tree(ownership, descendant_settle_timeout)):
                    lease.release()
                else:
                    _quarantine_lease(
                        lease, ownership, (str(path), row["incarnation"], lease_acquired_at,
                                           list(lease.physical_ids), queue_started_at),
                        on_lease_released,
                    )
                    lease = None
            if lease is not None:
                lease_released_at = max(lease_acquired_at or queue_started_at, clock())
                from looplab.harness.gpu_telemetry import integrate_device_reservations
                res_info = integrate_device_reservations([{
                    "devices": list(lease.physical_ids),
                    "queued_at": queue_started_at,
                    "acquired_at": lease_acquired_at if lease_acquired_at is not None else queue_started_at,
                    "released_at": lease_released_at,
                }])
                telemetry_summary = None
                if collector is not None:
                    collector.record_reservation(
                        queued_at=queue_started_at,
                        acquired_at=lease_acquired_at if lease_acquired_at is not None else queue_started_at,
                        released_at=lease_released_at,
                        devices=list(lease.physical_ids),
                    )
                    telemetry_summary = collector.summarize()
                try:
                    _verify_attempts_dir_unchanged(path, attempts_fd, attempts_kind)
                    with interprocess_lock(Path(str(path) + ".lock"), required=True):
                        row = _read(path, dir_fd=attempts_fd, dir_kind=attempts_kind)
                        if row:
                            row["lease_released"] = True
                            row["gpu_hours"] = res_info["gpu_hours"]
                            prior_hours = request.get("prior_gpu_hours")
                            if continuation is not None:
                                row["cumulative_gpu_hours"] = (
                                    prior_hours + row["gpu_hours"] if prior_hours is not None else None
                                )
                            row["queue_wait_seconds"] = res_info["queue_wait_seconds"]
                            if telemetry_summary is not None:
                                row["gpu_telemetry"] = telemetry_summary
                            row.setdefault("devices", lease.physical_ids)
                            _write(path, row, dir_fd=attempts_fd, dir_kind=attempts_kind)
                except ExternalAttemptRefusal:
                    pass
                if on_lease_released is not None:
                    on_lease_released()
        contract_extras = {}
        if validated_contract is not None:
            from looplab.harness import evaluation_faithfulness as faithfulness
            try:
                raw_receipt = path.read_bytes()
                binding = faithfulness.bind_external_contract(
                    attempt_id=f"wrap:{name}:{path.stem}",
                    origin="wrap",
                    attempt_sha256=hashlib.sha256(raw_receipt).hexdigest(),
                    contract=validated_contract,
                )
                atomic_write_text(
                    faithfulness.external_contract_sidecar(path),
                    json.dumps(binding, sort_keys=True),
                    mode=0o600,
                )
                contract_extras = {
                    "evaluation_contract_binding": binding,
                    "evaluation_contract_verdict": faithfulness.external_receipt_verdict(
                        path, binding, observed_digests={}
                    ),
                }
            except OSError:
                pass
        return {**row, "replayed": False, "spawned": True, **contract_extras}
    finally:
        if attempts_fd is not None:
            os.close(attempts_fd)


def _node_status_str(node) -> str:
    raw = getattr(node, "status", None)
    return str(getattr(raw, "value", raw) or "")


def _draft_node_commentary(node, baseline_metric: float | None) -> str:
    status = _node_status_str(node)
    metric = getattr(node, "metric", None)
    if status == "failed":
        reason = getattr(node, "failure_reason", None) or "eval_failed"
        return f"Node {node.id} failed ({reason}); inspect stage logs before branching."
    if metric is None:
        return f"Node {node.id} settled ({status}) without a scalar metric."
    if baseline_metric is not None:
        delta = float(metric) - float(baseline_metric)
        return (
            f"Node {node.id} evaluated at metric={metric:.6g} "
            f"(delta={delta:+.6g} vs node 0={baseline_metric:.6g})."
        )
    return f"Node {node.id} evaluated at metric={metric:.6g}."


def wait_for_target(
    source: str | Path,
    *,
    node_id: int | None = None,
    until: str = "settled",
    timeout_s: float = 600.0,
    poll_interval_s: float = 0.25,
    sleep=time.sleep,
    clock=time.monotonic,
) -> dict:
    """Block without shell sleep loops until a native run, node or external attempt settles."""
    if until not in ("settled", "evaluated", "finished"):
        raise ExternalAttemptRefusal("wait_invalid", "--until must be settled, evaluated or finished")
    if type(timeout_s) not in (int, float) or isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or timeout_s < 0:
        raise ExternalAttemptRefusal("wait_invalid", "--timeout must be a non-negative finite number")
    if type(poll_interval_s) not in (int, float) or isinstance(poll_interval_s, bool) or poll_interval_s <= 0:
        raise ExternalAttemptRefusal("wait_invalid", "--poll-interval must be positive")

    target = Path(source)
    deadline = clock() + float(timeout_s)

    def _inspect_once() -> tuple[bool, dict]:
        if target.is_file():
            row = _read(target)
            st = str(row.get("status") or "missing")
            done = st in _TERMINAL
            return done, {
                "kind": "external_attempt",
                "settled": done,
                "status": st,
                "exit_code": row.get("exit_code"),
                "metrics": row.get("metrics"),
                "resource_usage": row.get("resource_usage"),
                "per_query_summary": row.get("per_query_summary"),
            }
        events_path = target / "events.jsonl"
        if events_path.is_file():
            from looplab.events.eventstore import EventStore
            from looplab.events.replay import fold

            state = fold(EventStore(events_path).read_all())
            nodes = state.nodes
            base_node = nodes.get(0)
            base_metric = getattr(base_node, "metric", None) if base_node is not None else None
            if node_id is not None:
                n = nodes.get(int(node_id))
                if n is None:
                    return False, {
                        "kind": "native_run",
                        "settled": False,
                        "node_id": int(node_id),
                        "status": "not_created",
                    }
                n_st = _node_status_str(n)
                done = n_st in ("done", "evaluated", "failed")
                return done, {
                    "kind": "native_run",
                    "settled": done,
                    "node_id": int(node_id),
                    "status": n_st,
                    "metric": n.metric,
                    "extra_metrics": dict(getattr(n, "extra_metrics", {}) or {}),
                    "commentary_draft": _draft_node_commentary(n, base_metric if n.id != 0 else None),
                }
            pending = sorted(
                nid for nid, n in nodes.items() if _node_status_str(n) not in ("done", "evaluated", "failed")
            )
            halted = bool(getattr(state, "halted", False))
            if until == "finished":
                done = halted and not pending
            else:
                done = bool(nodes) and not pending
            latest_id = max(nodes) if nodes else None
            latest = nodes[latest_id] if latest_id is not None else None
            latest_st = _node_status_str(latest) if latest is not None else None
            return done, {
                "kind": "native_run",
                "settled": done,
                "halted": halted,
                "node_count": len(nodes),
                "pending_nodes": pending[:16],
                "latest_node_id": latest_id,
                "latest_status": latest_st,
                "latest_metric": getattr(latest, "metric", None),
                "commentary_draft": (
                    _draft_node_commentary(latest, base_metric if latest.id != 0 else None)
                    if latest is not None and latest_st in ("done", "evaluated", "failed")
                    else None
                ),
            }
        attempts_glob = sorted(target.glob("attempts/*.json")) or sorted(target.glob("*/attempts/*.json"))
        if attempts_glob:
            latest_path = attempts_glob[-1]
            row = _read(latest_path)
            st = str(row.get("status") or "missing")
            done = st in _TERMINAL
            return done, {
                "kind": "external_attempt",
                "settled": done,
                "receipt": latest_path.name,
                "status": st,
                "exit_code": row.get("exit_code"),
                "metrics": row.get("metrics"),
                "resource_usage": row.get("resource_usage"),
            }
        return False, {"kind": "unknown", "settled": False, "status": "waiting_for_source"}

    while True:
        done, summary = _inspect_once()
        if done:
            return {**summary, "timed_out": False}
        if clock() >= deadline:
            return {**summary, "timed_out": True}
        sleep(min(float(poll_interval_s), max(0.01, deadline - clock())))
