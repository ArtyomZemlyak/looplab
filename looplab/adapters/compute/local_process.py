"""POSIX process supervision and durable, fenced execution custody."""

from __future__ import annotations

import ctypes
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import lru_cache
from math import isfinite
from pathlib import Path
from threading import Thread
from typing import TypedDict

import psutil

from looplab.protocol.dto import (
    BoundaryRef, CancelReceipt, ComputeCapabilities, ExecutionFence, ExecutionGrant,
    ExecutionLookup, ExecutionObservation, ExecutionRef, JSONMap, LaunchReceipt, PoolRef, ReleaseProof,
    ReservationRef, ResourceSpec, StageSpec, StageState, canonical_json, content_digest,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

from .accelerators import AcceleratorVendor, accelerator_environment
from .allocator import GangResourceAllocator, _requirements

_TERMINAL = {StageState.SUCCEEDED, StageState.FAILED, StageState.CANCELLED, StageState.CRASHED}
_POLL_S = 0.025
_CUSTODY_ENV = "_LOOPLAB_CUSTODY_TOKEN"
_RESERVED_ENV_EXACT = frozenset({
    _CUSTODY_ENV, "LD_PRELOAD", "PYTHONSTARTUP",
    "MASTER_PORT", "MASTER_ADDR", "PET_MASTER_PORT", "PET_MASTER_ADDR", "PET_RDZV_ENDPOINT",
    "LOOPLAB_GPU_INDICES", "LOOPLAB_MASTER_PORT",
})
_RESERVED_ENV_SUFFIXES = ("_VISIBLE_DEVICES", "_VISIBLE_CHIPS", "_DEVICE_ORDINAL")


def _sanitize_prepared_environment(raw: Mapping[str, str] | None) -> dict[str, str]:
    """Filter reserved custody, loader, and accelerator-isolation keys from prepared env."""
    if not raw:
        return {}
    cleaned: dict[str, str] = {}
    for key, val in raw.items():
        k_str = str(key)
        k_up = k_str.upper()
        if (
            k_str in _RESERVED_ENV_EXACT
            or k_up.startswith("_LOOPLAB_")
            or k_up.endswith(_RESERVED_ENV_SUFFIXES)
        ):
            continue
        cleaned[k_str] = str(val)
    return cleaned
_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from looplab.adapters.compute.local_process import _supervise; _supervise()"
)


class _StageConfig(TypedDict):
    argv: Sequence[str]
    cwd: str
    timeout_s: float | None
    grace_s: float


def _unknown(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.EXECUTION_UNKNOWN, message, retryable=True)


def _check_grant(grant: ExecutionGrant, evaluator: tuple[str, ...] | None = None) -> None:
    if not grant.invocation_key or not grant.fence.store_incarnation_id or (
        type(grant.fence.execution_fence) is not int or grant.fence.execution_fence < 1
    ):
        raise _unknown("Execution grant has an invalid fence")
    stage = grant.stage
    if not stage.valid_environment():
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid or reserved stage environment")
    argv = evaluator if evaluator is not None else stage.argv
    if evaluator is not None and (stage.role != "score" or stage.argv or not stage.evaluator_ref):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Evaluator argv require an authority-bound score stage")
    if not isinstance(argv, tuple) or not argv or not argv[0] or not stage.cwd or any(
        not isinstance(item, str) or "\0" in item for item in (*argv, stage.cwd)
    ) or stage.timeout_s is not None and (type(stage.timeout_s) not in (int, float)
                                         or not isfinite(stage.timeout_s) or stage.timeout_s <= 0):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Execution requires valid argv, cwd, and timeout")
    try:
        _requirements(stage.resources)
    except ValueError as exc:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, str(exc)) from exc
    if grant.request_digest != content_digest(stage):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Execution grant does not match the stage digest")


def _write(path: Path, value: object) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        try:
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(canonical_json(value))
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(descriptor)
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return None


def _port_free(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", port))
            return True
    except OSError:
        return False


class _Custody:
    """Store adapter-owned records outside the working directory."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)

    @contextmanager
    def locked(self, invocation: str) -> Iterator[Path]:
        stem = self.path / content_digest(invocation)
        fd = os.open(stem.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield stem.with_suffix(".json")
        finally:
            os.close(fd)

    def _active_ports(self) -> dict[str, int]:
        index_path = self.path / ".active_ports"
        cached = _read(index_path)
        if isinstance(cached, dict) and all(isinstance(k, str) and type(v) is int for k, v in cached.items()):
            return dict(cached)
        rebuilt: dict[str, int] = {}
        for entry in self.path.glob("*.json"):
            if entry.name.startswith("."):
                continue
            with suppress(OSError, ValueError, TypeError):
                active = _read(entry)
                if (
                    isinstance(active, dict)
                    and not active.get("settled")
                    and type(active.get("master_port")) is int
                ):
                    rebuilt[entry.stem] = active["master_port"]
        _write(index_path, rebuilt)
        return rebuilt

    def release_port(self, path: Path) -> None:
        index_path = self.path / ".active_ports"
        if not index_path.exists():
            return
        fd = os.open(self.path / ".ports.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            ports = self._active_ports()
            if path.stem in ports:
                del ports[path.stem]
                _write(index_path, ports)
        finally:
            os.close(fd)

    def write_preparing(
        self, path: Path, record: dict[str, object], *, allocate_port: bool,
    ) -> dict[str, object]:
        if not allocate_port:
            _write(path, record)
            return record
        fd = os.open(self.path / ".ports.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            ports = self._active_ports()
            ports.pop(path.stem, None)
            held = set(ports.values())
            port = next((candidate for candidate in range(29500, 32768)
                         if candidate not in held and _port_free(candidate)), None)
            if port is None:
                raise ProtocolError(ErrorCode.RESOURCE_BUSY, "No free local rendezvous port", retryable=True)
            ports[path.stem] = port
            _write(self.path / ".active_ports", ports)
            updated = {**record, "master_port": port}
            _write(path, updated)
            return updated
        finally:
            os.close(fd)


def _boot_id() -> str:
    if sys.platform == "linux":
        native = Path("/proc/sys/kernel/random/boot_id")
        if native.is_file():
            return native.read_text().strip()
    if sys.platform == "darwin":
        with suppress(OSError, subprocess.SubprocessError):
            native_id = subprocess.check_output(
                ("sysctl", "-n", "kern.bootsessionuuid"), text=True, timeout=2,
                stderr=subprocess.DEVNULL,
            ).strip()
            if native_id:
                return native_id
    try:
        started = psutil.boot_time()
    except PermissionError:
        # Some sandboxes deny the boot sysctl but expose the native init process.
        started = psutil.Process(1).create_time()
    return content_digest((os.uname().nodename, started))


def _process(pid: int, started: float) -> psutil.Process | None:
    try:
        process = psutil.Process(pid)
        if process.create_time() == started and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
            return process
    except psutil.NoSuchProcess:
        return None
    return None


def _pid_reused(pid: int, started: float) -> bool:
    with suppress(psutil.NoSuchProcess):
        return psutil.Process(pid).create_time() != started
    return False


@lru_cache(maxsize=1)
def _darwin_proc() -> ctypes.CDLL:
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    libproc.proc_listpids.argtypes = (ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int)
    libproc.proc_listchildpids.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
    return libproc


def _darwin_pids(parent: int | None = None) -> tuple[int, ...]:
    native = _darwin_proc()
    query = native.proc_listpids if parent is None else native.proc_listchildpids
    args = (1, 0) if parent is None else (parent,)  # PROC_ALL_PIDS
    width = ctypes.sizeof(ctypes.c_int)
    units = width if parent is None else 1  # proc_listpids returns bytes, proc_listchildpids returns PIDs.
    capacity = max(64, query(*args, None, 0) // units + 32)
    while True:
        buffer = (ctypes.c_int * capacity)()
        ctypes.set_errno(0)
        written = query(*args, buffer, ctypes.sizeof(buffer))
        error = ctypes.get_errno()
        if written < 0 or written == 0 and error:
            raise OSError(error, os.strerror(error))
        count = written // units
        if count < capacity:
            return tuple(pid for pid in buffer[:count] if pid > 0)
        capacity *= 2


def _all_pids() -> tuple[int, ...]:
    try:
        pids = tuple(pid for pid in psutil.pids() if pid > 0)
    except PermissionError:
        if sys.platform != "darwin":
            raise
        pids = _darwin_pids()
    if os.getpid() not in pids:
        raise PermissionError("Process enumeration did not include the local runner")
    return pids


def _session_members(session: int) -> dict[int, float]:
    members = {}
    for pid in _all_pids():
        if pid <= 0:
            continue
        try:
            if os.getsid(pid) == session:
                process = psutil.Process(pid)
                if process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                    members[pid] = process.create_time()
        except (ProcessLookupError, psutil.NoSuchProcess):
            continue
        except PermissionError:
            # POSIX can hide sessions owned by other users.
            continue
    return members


def _token_members(token: str) -> dict[int, float]:
    """Find surviving processes carrying this invocation's unforgeable custody token."""
    if not token:
        return {}
    needle = f"{_CUSTODY_ENV}={token}".encode("utf-8")
    uid = os.geteuid()
    found: dict[int, float] = {}
    for pid in _all_pids():
        if pid <= 0 or pid == os.getpid():
            continue
        try:
            proc_env = Path(f"/proc/{pid}/environ")
            if sys.platform == "linux" and proc_env.exists():
                if proc_env.stat().st_uid != uid:
                    continue
                raw = proc_env.read_bytes()
                if needle not in raw.split(b"\0"):
                    continue
                process = psutil.Process(pid)
            else:
                process = psutil.Process(pid)
                if process.uids().effective != uid or process.environ().get(_CUSTODY_ENV) != token:
                    continue
            if process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                found[pid] = process.create_time()
        except (OSError, ProcessLookupError, psutil.Error):
            continue
    return found


def _signal_members(members: Mapping[int, float], sig: signal.Signals) -> bool:
    delivered = False
    for pid, started in members.items():
        if pid <= 0:
            continue
        with suppress(ProcessLookupError, psutil.NoSuchProcess, PermissionError):
            if (process := _process(pid, started)) is not None:
                with suppress(ProcessLookupError, PermissionError):
                    if os.getpgid(pid) == pid:
                        os.killpg(pid, sig)
                        delivered = True
                        continue
                process.send_signal(sig)
                delivered = True
    return delivered


def _subreaper() -> None:
    if sys.platform == "linux":
        # The supervisor becomes the parent of orphaned grandchildren, including new sessions.
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))


def _descendants(parent: psutil.Process) -> Iterator[psutil.Process]:
    try:
        yield from parent.children(recursive=True)
    except (psutil.NoSuchProcess, ProcessLookupError):
        return
    except PermissionError:
        if sys.platform != "darwin":
            raise
        pending = list(_darwin_pids(parent.pid))
        seen = {parent.pid}
        while pending:
            pid = pending.pop()
            if pid in seen:
                continue
            seen.add(pid)
            with suppress(psutil.NoSuchProcess, ProcessLookupError):
                yield psutil.Process(pid)
                pending.extend(_darwin_pids(pid))


def _supervised_tree(
    parent: psutil.Process, tracked: dict[int, float], *, settling: bool = False,
) -> dict[int, float]:
    if settling:
        tracked.update(_session_members(parent.pid))
    for process in _descendants(parent):
        with suppress(psutil.NoSuchProcess):
            tracked[process.pid] = process.create_time()
    tracked.pop(parent.pid, None)
    live = {pid: started for pid, started in tracked.items() if _process(pid, started) is not None}
    tracked.clear()
    tracked.update(live)
    return live


def _reap_adopted() -> bool:
    """Return whether the kernel confirms there are no remaining children."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if not pid:
            return False


def _wait_for_stage(
    child: subprocess.Popen[bytes], parent: psutil.Process, tracked: dict[int, float],
    result_path: Path, timeout: float | None, stopping: Callable[[], bool],
) -> tuple[StageState, bool]:
    """Wait for exit, cancellation, or timeout while journaling detached processes."""
    launched = heartbeat_at = time.monotonic()
    _write(result_path.with_suffix(".running"), {"monotonic": launched})
    current_timeout = timeout
    deadline = None if current_timeout is None else launched + current_timeout
    deadline_path = result_path.with_suffix(".deadline")
    last_deadline_mtime_ns = -1
    scan_at = 0.0
    detached_path = result_path.with_suffix(".detached")
    detached: dict[str, float] = {}
    while (code := child.poll()) is None:
        if stopping():
            return StageState.CANCELLED, False
        now = time.monotonic()
        try:
            dl_stat = deadline_path.stat()
            if dl_stat.st_mtime_ns != last_deadline_mtime_ns:
                last_deadline_mtime_ns = dl_stat.st_mtime_ns
                dl_doc = _read(deadline_path)
                if isinstance(dl_doc, Mapping):
                    raw_t = dl_doc.get("timeout_s")
                    if type(raw_t) in (int, float) and isfinite(raw_t) and float(raw_t) > 0:
                        new_t = float(raw_t)
                        if current_timeout is None or new_t > current_timeout:
                            current_timeout = new_t
                            deadline = launched + current_timeout
                            heartbeat_at = min(heartbeat_at, now)
        except FileNotFoundError:
            pass
        except OSError:
            pass
        if deadline is not None and now >= deadline:
            return StageState.FAILED, True
        if now >= heartbeat_at:
            _write(result_path.with_suffix(".heartbeat"), {
                "monotonic": now, "elapsed_s": now - launched, "timeout_s": current_timeout,
                "utc": time.strftime("%FT%TZ", time.gmtime()),
            })
            heartbeat_at = now + 30
        if now >= scan_at:
            newly_detached = {}
            for pid, started in _supervised_tree(parent, tracked).items():
                with suppress(ProcessLookupError):
                    if os.getsid(pid) != parent.pid and detached.get(str(pid)) != started:
                        newly_detached[str(pid)] = started
            if newly_detached:
                detached.update(newly_detached)
                _write(detached_path, detached)
            scan_at = now + 0.1
        time.sleep(_POLL_S)
    if stopping():
        return StageState.CANCELLED, False
    return (StageState.SUCCEEDED if code == 0 else StageState.FAILED), False


def _drain_stage(
    child: subprocess.Popen[bytes], parent: psutil.Process, tracked: dict[int, float], grace: float,
    result_path: Path | None = None,
) -> int:
    """Terminate remaining descendants and reap the stage and adopted children."""
    if sys.platform == "linux" and child.poll() is not None and _reap_adopted():
        # The subreaper now has no children, so a host-wide process scan
        # adds no evidence. Retain the slower fenced path for detached work.
        return child.wait()
    detached_path = result_path.with_suffix(".detached") if result_path is not None else None
    detached: dict[str, float] = dict(_read(detached_path) or {}) if detached_path is not None else {}
    settle_at = time.monotonic() + grace
    sent: set[tuple[int, float]] = set()
    try:
        while members := _supervised_tree(parent, tracked, settling=True):
            if detached_path is not None:
                newly_detached = {}
                for pid, started in members.items():
                    with suppress(ProcessLookupError):
                        if os.getsid(pid) != parent.pid and detached.get(str(pid)) != started:
                            newly_detached[str(pid)] = started
                if newly_detached:
                    detached.update(newly_detached)
                    with suppress(OSError):
                        _write(detached_path, detached)
            child.poll()
            force = time.monotonic() >= settle_at
            new = members if force else {pid: started for pid, started in members.items()
                                         if (pid, started) not in sent}
            _signal_members(new, signal.SIGKILL if force else signal.SIGTERM)
            sent.update(new.items())
            time.sleep(_POLL_S)
    finally:
        # The direct child is still ours to reap if session enumeration fails.
        if child.poll() is None:
            child.kill()
        code = child.wait()
        _reap_adopted()
    return code


def _supervise() -> None:
    """The launcher fsyncs native custody before allowing this process to start the stage."""
    result_path = Path(sys.argv[1])
    with sys.stdin.buffer as gate:
        raw = gate.readline()
    if not raw:
        _write(result_path, {"state": StageState.CRASHED, "never_spawned": True})
        return
    config: _StageConfig = json.loads(raw)
    cancel_path = result_path.with_suffix(".cancel")
    cancelled = False

    def request_cancel(_signal: int, _frame: object) -> None:
        nonlocal cancelled
        cancelled = True

    def stopping() -> bool:
        return cancelled or cancel_path.exists()

    signal.signal(signal.SIGTERM, request_cancel)
    if stopping():
        _write(result_path, {"state": StageState.CANCELLED, "never_spawned": True})
        return
    parent = psutil.Process()
    tracked: dict[int, float] = {}
    try:
        _subreaper()
        child = subprocess.Popen(config["argv"], cwd=config["cwd"], stdin=subprocess.DEVNULL)
    except OSError as exc:
        _write(result_path, {"state": StageState.FAILED, "never_spawned": True})
        print(f"Stage could not start: {exc}", file=sys.stderr)
        return
    launched_at = time.monotonic()
    try:
        outcome, timed_out = _wait_for_stage(child, parent, tracked, result_path, config["timeout_s"], stopping)
    finally:
        code = _drain_stage(child, parent, tracked, config["grace_s"], result_path)
    _write(result_path, {"state": outcome, "exit_code": code, "timed_out": timed_out,
                         "elapsed_s": time.monotonic() - launched_at})


@dataclass(frozen=True, slots=True)
class ProcessTelemetry:
    process_count: int
    rss_bytes: int
    cpu_seconds: float
    elapsed_s: float


class LocalProcessBackend:
    """Supervise a POSIX session in a process that survives the launching daemon.

    Share the custody directory and allocator database across daemon restarts. On Linux
    the supervisor also adopts detached descendants. On other POSIX hosts the session
    and descendants observed by the supervisor are tracked. A new boot or unverified
    native identity leaves the reservation held.
    """

    def __init__(
        self, state_dir: str | Path, allocator: GangResourceAllocator | None = None, *,
        term_grace_s: float = 3.0, store_incarnation: Callable[[], str] | None = None,
        telemetry_cache_ttl_s: float = 5.0,
        on_exit: Callable[[], None] | None = None,
        local_inventory: object | None = None,
        min_free_disk_gib: float | None = None,
        min_root_free_gib: float | None = None,
        min_shm_free_gib: float | None = None,
        min_state_free_gib: float | None = None,
        disk_health_provider: Callable[[], Mapping[str, object]] | None = None,
    ) -> None:
        if not isfinite(term_grace_s) or term_grace_s < 0:
            raise ValueError("Termination grace must be finite and nonnegative")
        if not isfinite(telemetry_cache_ttl_s) or telemetry_cache_ttl_s < 0:
            raise ValueError("Telemetry cache TTL must be finite and nonnegative")
        self._custody = _Custody(state_dir)
        self._runner_id = "local:" + content_digest(str(self._custody.path))
        self._allocator = allocator
        self._local_inventory = local_inventory
        self._term_grace_s = term_grace_s
        self._store_incarnation = store_incarnation
        self._boot = _boot_id()
        self._telemetry_cache_ttl_s = float(telemetry_cache_ttl_s)
        self._telemetry_cache: dict[tuple[str, ExecutionFence, ExecutionRef | None], tuple[float, ProcessTelemetry]] = {}
        self._capabilities_cache: tuple[float, tuple[AcceleratorVendor, ...]] | None = None
        self._exit_listeners: list[Callable[[], None]] = []
        self._min_free_disk_gib = float(min_free_disk_gib) if min_free_disk_gib is not None else None
        self._min_root_free_gib = float(min_root_free_gib) if min_root_free_gib is not None else None
        self._min_shm_free_gib = float(min_shm_free_gib) if min_shm_free_gib is not None else None
        self._min_state_free_gib = float(min_state_free_gib) if min_state_free_gib is not None else None
        self._disk_health_provider = disk_health_provider if callable(disk_health_provider) else None
        if callable(on_exit):
            self._exit_listeners.append(on_exit)

    def check_disk_pressure(self) -> dict[str, object]:
        """Re-evaluate disk free space against configured thresholds immediately before spawn."""
        if self._disk_health_provider is not None:
            raw = self._disk_health_provider()
            if isinstance(raw, Mapping):
                return dict(raw)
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
                state_free = round(shutil.disk_usage(self._custody.path).free / (1024**3), 2)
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

    def _enforce_disk_pressure_before_spawn(self) -> None:
        if (
            self._disk_health_provider is None
            and self._min_root_free_gib is None
            and self._min_shm_free_gib is None
            and self._min_state_free_gib is None
            and self._min_free_disk_gib is None
        ):
            return
        health = self.check_disk_pressure()
        if health.get("disk_pressure") is True or health.get("admitting") is False:
            raw_reasons = health.get("reasons")
            if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, (str, bytes)) and raw_reasons:
                detail = "; ".join(str(r) for r in raw_reasons)
            else:
                detail = "disk pressure threshold breached"
            err = ProtocolError(
                ErrorCode.RESOURCE_BUSY,
                f"Spawn refused due to disk pressure: {detail}",
                retryable=True,
            )
            err.never_spawned = True  # type: ignore[attr-defined]
            raise err

    def add_exit_listener(self, callback: Callable[[], None]) -> None:
        """Register a fast wake callback invoked immediately when a supervised stage exits."""
        if callable(callback) and callback not in self._exit_listeners:
            self._exit_listeners.append(callback)

    def _notify_exit_listeners(self) -> None:
        for listener in tuple(self._exit_listeners):
            with suppress(Exception):
                listener()

    def capabilities(self) -> ComputeCapabilities:
        features = (
            "process_session", "durable_custody", "timeout", "extend_timeout", "telemetry", "same_node_groups",
        )
        if sys.platform == "linux":
            features += ("subreaper",)
        now = time.monotonic()
        if self._capabilities_cache is not None and (now - self._capabilities_cache[0]) < 30.0:
            cached_vendors = self._capabilities_cache[1]
            return ComputeCapabilities(("local-process",), cached_vendors, features)
        vendors = {AcceleratorVendor.CPU}
        local_rows: Sequence[Mapping[str, object]] = ()
        if self._local_inventory is not None and callable(getattr(self._local_inventory, "resources", None)):
            local_rows = self._local_inventory.resources(PoolRef("local"))  # type: ignore[attr-defined]
        elif self._allocator is not None:
            providers = self._allocator.provider
            local_res_fn = getattr(providers, "local_resources", None)
            if callable(local_res_fn):
                local_rows = local_res_fn(PoolRef("local"))
            else:
                local_rows = providers.resources(PoolRef("local"))
        for device in local_rows:
            if device.get("kind") == "accelerator" and device.get("node") == "local":
                vendors.add(AcceleratorVendor(str(device["vendor"])))
        resolved_vendors = tuple(sorted(vendors))
        self._capabilities_cache = (now, resolved_vendors)
        return ComputeCapabilities(("local-process",), resolved_vendors, features)

    def _validate_fence(self, invocation: str, fence: ExecutionFence) -> None:
        if self._store_incarnation is not None and fence.store_incarnation_id != self._store_incarnation():
            raise _unknown("The execution fence belongs to a prior store incarnation")
        if self._allocator is not None:
            self._allocator.validate_fence(invocation, fence)

    def launch(self, grant: ExecutionGrant) -> LaunchReceipt:
        return self._launch(grant)

    def launch_prepared(
        self, grant: ExecutionGrant, cwd: Path, environment: dict[str, str], *,
        evaluator: tuple[str, ...] | None = None,
    ) -> LaunchReceipt:
        """Launch from the runtime-owned workspace while retaining the original grant."""
        return self._launch(grant, prepared=(cwd, environment), evaluator=evaluator)

    def _launch(
        self, grant: ExecutionGrant, *, assigned_devices: tuple[JSONMap, ...] | None = None,
        rank_environment: dict[str, str] | None = None,
        prepared: tuple[Path, dict[str, str]] | None = None, evaluator: tuple[str, ...] | None = None,
    ) -> LaunchReceipt:
        # Remote coordinators use native scheduler bindings under their own custody.
        if self._allocator is not None and assigned_devices is not None:
            raise ValueError("A local allocator owns the device binding")
        _check_grant(grant, evaluator)
        self._validate_fence(grant.invocation_key, grant.fence)
        with self._custody.locked(grant.invocation_key) as path:
            previous = _read(path)
            launch_identity = grant if assigned_devices is None and prepared is None else (
                grant, assigned_devices, rank_environment, str(prepared[0]) if prepared else None,
            )
            digest = content_digest(launch_identity if evaluator is None else (launch_identity, evaluator))
            if previous is not None:
                if previous["grant_digest"] != digest or previous["boot_id"] != self._boot or not previous.get("ref"):
                    raise _unknown("Stored invocation requires reconciliation before launch")
                return LaunchReceipt(ExecutionRef(**previous["ref"]), grant.fence)
            self._enforce_disk_pressure_before_spawn()
            needs = _requirements(grant.stage.resources)
            devices = assigned_devices
            if devices is None:
                devices = () if self._allocator is None else self._allocator.leased_devices(grant.reservation)
            if len(devices) != needs.count or any(row["node"] != "local" for row in devices) or (
                needs.vendor is not None and any(row["vendor"] != needs.vendor for row in devices)
            ):
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "This host cannot bind the reserved devices")

            custody_token = content_digest((grant.invocation_key, grant.fence, self._boot))
            record = self._custody.write_preparing(
                path,
                {"invocation_key": grant.invocation_key, "grant_digest": digest, "fence": grant.fence,
                 "reservation": grant.reservation, "resources": grant.stage.resources, "boot_id": self._boot,
                 "custody_token": custody_token, "cooperative_cancel": True, "phase": "PREPARING"},
                allocate_port=bool(devices) and rank_environment is None,
            )
            if self._allocator is not None:
                try:
                    self._allocator.bind_execution(grant.reservation, grant.invocation_key, grant.fence,
                                                   grant.stage.resources, runner_id=self._runner_id)
                except ProtocolError:
                    self._custody.release_port(path)
                    path.unlink(missing_ok=True)
                    raise
            safe_prepared_env = _sanitize_prepared_environment(prepared[1] if prepared else None)
            host_id_val = safe_prepared_env.get("LOOPLAB_HOST_ID") or "local"
            slot_env: dict[str, str] = {_CUSTODY_ENV: custody_token, "LOOPLAB_HOST_ID": host_id_val}
            indices = [str(row["gpu_index"]) for row in devices if type(row.get("gpu_index")) is int]
            if indices:
                slot_env["LOOPLAB_GPU_INDICES"] = ",".join(indices)
            if type(record.get("master_port")) is int:
                port_text = str(record["master_port"])
                slot_env["LOOPLAB_MASTER_PORT"] = port_text
                slot_env.update(MASTER_ADDR="127.0.0.1", MASTER_PORT=port_text,
                                PET_MASTER_ADDR="127.0.0.1", PET_MASTER_PORT=port_text)
            base_stage_env = {
                **{k: v for k, v in os.environ.items()
                   if k in {"PATH", "LANG", "LC_ALL", "TZ", "HOME", "TMPDIR"}},
                **_sanitize_prepared_environment(grant.stage.env),
                **safe_prepared_env,
            }
            # Apply accelerator isolation, rank bindings, and custody slot_env LAST so prepared[1] cannot override them.
            launch_env = {
                **accelerator_environment(devices, base_stage_env),
                **(rank_environment or {}),
                **slot_env,
            }
            try:
                self._validate_fence(grant.invocation_key, grant.fence)
                with path.with_suffix(".log").open("ab") as log:
                    runner = subprocess.Popen(
                        (sys.executable, "-c", _BOOTSTRAP, str(Path(__file__).resolve().parents[3]),
                         str(path.with_suffix(".result"))),
                        stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                        env=launch_env,
                    )
                    native = self._open_launch_gate(
                        runner, path, record, grant, cwd=prepared[0] if prepared else None, evaluator=evaluator,
                        prepared_env={**safe_prepared_env, **slot_env},
                    )
            except OSError as exc:
                raise _unknown("The supervisor could not start") from exc
            return LaunchReceipt(native, grant.fence)

    @staticmethod
    def _expand_prepared_argv(
        argv: tuple[str, ...], prepared_env: Mapping[str, str] | None,
    ) -> tuple[str, ...]:
        """Resolve $LOOPLAB_*, ${LOOPLAB_*}, and {looplab_*} references inside stage argv tokens."""
        if not prepared_env:
            return argv
        env_pattern = re.compile(r"\$\{(LOOPLAB_[A-Z0-9_]+)\}|\$(LOOPLAB_[A-Z0-9_]+)")
        brace_pattern = re.compile(
            r"\{(looplab_(?:out_dir|stage_dir|run_dir|metrics_path|progress_path|host_id)"
            r"|looplab_input\.[a-zA-Z0-9_.-]+)\}"
        )
        inputs_map: dict[str, str] = {}
        raw_inputs = prepared_env.get("LOOPLAB_STAGE_INPUTS")
        if raw_inputs:
            with suppress(ValueError, TypeError):
                parsed = json.loads(raw_inputs)
                if isinstance(parsed, Mapping):
                    inputs_map = {str(k): str(v) for k, v in parsed.items()}

        def replace_env(match: re.Match[str]) -> str:
            key = match.group(1) or match.group(2)
            return prepared_env.get(key, match.group(0))

        def replace_brace(match: re.Match[str]) -> str:
            tok = match.group(1)
            if tok.startswith("looplab_input."):
                label = tok.removeprefix("looplab_input.")
                if label in inputs_map:
                    return inputs_map[label]
                clean = re.sub(r"[^A-Za-z0-9]+", "_", label).upper().strip("_")
                return prepared_env.get(f"LOOPLAB_INPUT_{clean}", match.group(0))
            env_key = tok.upper()
            return prepared_env.get(env_key, match.group(0))

        return tuple(brace_pattern.sub(replace_brace, env_pattern.sub(replace_env, token)) for token in argv)

    def _open_launch_gate(
        self, runner: subprocess.Popen[bytes], path: Path, record: dict[str, object], grant: ExecutionGrant,
        *, cwd: Path | None = None, evaluator: tuple[str, ...] | None = None,
        prepared_env: Mapping[str, str] | None = None,
    ) -> ExecutionRef:
        """Start reaping and persist supervisor identity before sending the stage."""
        reaping = False
        if runner.stdin is None:
            raise _unknown("Supervisor stdin pipe is unavailable")
        try:
            with runner.stdin as gate:
                try:
                    def _reap_and_wake() -> None:
                        runner.wait()
                        self._notify_exit_listeners()

                    Thread(target=_reap_and_wake, daemon=True).start()
                except RuntimeError as exc:
                    raise _unknown("The supervisor reaper could not start") from exc
                reaping = True
                started = psutil.Process(runner.pid).create_time()
                native = ExecutionRef(grant.invocation_key, f"{runner.pid}:{started!r}", self._boot)
                _write(path, {**record, "phase": "SPAWN_INTENT", "pid": runner.pid, "started": started, "ref": native})
                raw_argv = evaluator if evaluator is not None else grant.stage.argv
                config: _StageConfig = {
                    "argv": self._expand_prepared_argv(raw_argv, prepared_env),
                    "cwd": str(cwd) if cwd is not None else grant.stage.cwd,
                    "timeout_s": grant.stage.timeout_s, "grace_s": self._term_grace_s,
                }
                gate.write(canonical_json(config) + b"\n")
        except (OSError, psutil.Error) as exc:
            raise _unknown("Supervisor launch requires reconciliation") from exc
        finally:
            if not reaping:
                # The gate never sent a stage, so the launcher can reap the supervisor directly.
                runner.kill()
                runner.wait()
        return native

    def _stop_by_invocation(self, lookup: ExecutionLookup) -> ExecutionObservation:
        """Stop an authenticated remote invocation across a lost launch reply."""
        self._validate_fence(lookup.invocation_key, lookup.fence)
        with self._custody.locked(lookup.invocation_key) as path:
            record = self._checked(path, lookup)
            if record is None:
                if lookup.native_ref is not None:
                    return ExecutionObservation(lookup.invocation_key, lookup.fence, StageState.UNKNOWN)
                record = {"invocation_key": lookup.invocation_key, "grant_digest": None,
                          "fence": lookup.fence, "boot_id": self._boot,
                          "settled": {"state": StageState.CANCELLED, "never_spawned": True}}
                _write(path, record)
            observation = self._observe(path, lookup, record, announce_unknown=False)
            if observation.ref is None or observation.release_proof is not None:
                return observation
        self.cancel(observation.ref, lookup.fence)
        return self.reconcile(lookup)

    @staticmethod
    def _native(record: dict) -> ExecutionRef | None:
        return ExecutionRef(**record["ref"]) if record.get("ref") else None

    def _checked(self, path: Path, lookup: ExecutionLookup) -> dict | None:
        record = _read(path)
        if record is not None and (ExecutionFence(**record["fence"]) != lookup.fence or (
            lookup.native_ref is not None and self._native(record) != lookup.native_ref
        )):
            raise _unknown("Execution lookup does not hold this native identity and fence")
        return record

    def _mark(self, record: dict, lookup: ExecutionLookup, unknown: bool) -> None:
        if self._allocator is not None:
            self._allocator.mark_unknown(ReservationRef(**record["reservation"]), lookup.invocation_key,
                                         lookup.fence, unknown)

    def _evict_telemetry_cache(self, invocation_key: str) -> None:
        stale = [k for k in self._telemetry_cache if k[0] == invocation_key]
        for k in stale:
            self._telemetry_cache.pop(k, None)

    def _terminal(
        self, path: Path, record: dict, lookup: ExecutionLookup, result: dict, announce_unknown: bool,
    ) -> ExecutionObservation:
        self._evict_telemetry_cache(lookup.invocation_key)
        absent = bool(result.get("never_spawned"))
        ref = self._native(record)
        state = StageState(result["state"])
        if state == StageState.CRASHED and announce_unknown and not record.get("unknown_observed"):
            _write(path, {**record, "unknown_observed": True})
            self._mark(record, lookup, True)
            return ExecutionObservation(lookup.invocation_key, lookup.fence, StageState.UNKNOWN, ref)
        if state != StageState.CRASHED or record.get("unknown_observed"):
            if not record.get("settled"):
                _write(path, {**record, "settled": result})
            if type(record.get("master_port")) is int:
                self._custody.release_port(path)
        evidence = "local:" + content_digest((lookup.invocation_key, lookup.fence, ref, result))
        proof = ReleaseProof(lookup.invocation_key, lookup.fence, evidence,
                             tree_terminated=not absent, never_spawned=absent)
        return ExecutionObservation(
            lookup.invocation_key, lookup.fence, state, ref,
            exit_code=result.get("exit_code"), release_proof=proof,
            elapsed_s=result.get("elapsed_s"), timed_out=bool(result.get("timed_out")),
        )

    def _observe(
        self, path: Path, lookup: ExecutionLookup, record: dict | None, *, announce_unknown: bool = True,
    ) -> ExecutionObservation:
        if record is None:
            return ExecutionObservation(lookup.invocation_key, lookup.fence, StageState.UNKNOWN)
        ref = self._native(record)
        unknown = ExecutionObservation(lookup.invocation_key, lookup.fence, StageState.UNKNOWN, ref)
        if record.get("settled"):
            return self._terminal(path, record, lookup, record["settled"], announce_unknown)
        if record["boot_id"] != self._boot:
            self._mark(record, lookup, True)
            return unknown
        if ref is None:
            if record.get("phase") == "SPAWN_INTENT":
                return unknown
            # No process can start the stage before its fingerprint is durable.
            if self._allocator is not None:
                self._allocator.bind_execution(ReservationRef(**record["reservation"]), lookup.invocation_key,
                                               lookup.fence, ResourceSpec(**record["resources"]),
                                               runner_id=self._runner_id)
            result = {"state": StageState.CRASHED, "never_spawned": True}
            return self._terminal(path, record, lookup, result, announce_unknown)
        try:
            if _pid_reused(record["pid"], record["started"]):
                self._mark(record, lookup, True)
                return unknown
            if _process(record["pid"], record["started"]) is not None:
                self._mark(record, lookup, False)
                state = StageState.RUNNING if path.with_suffix(".running").is_file() else StageState.STARTING
                return ExecutionObservation(lookup.invocation_key, lookup.fence, state, ref)
            result_exists = path.with_suffix(".result").is_file()
            if self._members(path, record, scan_env=not result_exists):
                # A dead supervisor with a live session or detached orphan requires explicit reaping.
                self._mark(record, lookup, True)
                return unknown
        except (PermissionError, psutil.AccessDenied):
            self._mark(record, lookup, True)
            return unknown
        result = _read(path.with_suffix(".result"))
        if result is None:
            terminal = StageState.CANCELLED if record.get("forced_cancel_delivered") else StageState.CRASHED
            heartbeat = _read(path.with_suffix(".heartbeat")) or {}
            result = {"state": terminal, "elapsed_s": heartbeat.get("elapsed_s", 0.0)}
        return self._terminal(path, record, lookup, result, announce_unknown)

    def reconcile(self, lookup: ExecutionLookup) -> ExecutionObservation:
        self._validate_fence(lookup.invocation_key, lookup.fence)
        with self._custody.locked(lookup.invocation_key) as path:
            return self._observe(path, lookup, self._checked(path, lookup))

    @staticmethod
    def _read_proc_pss_bytes(pid: int) -> int | None:
        """Read kernel-aggregated PSS from /proc/<pid>/smaps_rollup (~0.21 ms vs ~15 s for full smaps scan)."""
        try:
            with open(f"/proc/{int(pid)}/smaps_rollup", "r", encoding="ascii", errors="ignore") as f:
                for line in f:
                    if line.startswith("Pss:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return int(parts[1]) * 1024
        except (OSError, ValueError):
            return None
        return None

    @staticmethod
    def _read_proc_status_mem_bytes(pid: int) -> tuple[int, int] | None:
        """Read lock-free O(1) RssAnon and shared (RssFile + RssShmem) bytes from /proc/<pid>/status."""
        anon_kb: int | None = None
        file_kb = 0
        shmem_kb = 0
        vm_rss_kb: int | None = None
        try:
            with open(f"/proc/{int(pid)}/status", "r", encoding="ascii", errors="ignore") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            vm_rss_kb = int(parts[1])
                    elif line.startswith("RssAnon:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            anon_kb = int(parts[1])
                    elif line.startswith("RssFile:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            file_kb = int(parts[1])
                    elif line.startswith("RssShmem:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            shmem_kb = int(parts[1])
        except (OSError, ValueError):
            return None
        if anon_kb is not None:
            return anon_kb * 1024, (file_kb + shmem_kb) * 1024
        if vm_rss_kb is not None:
            return vm_rss_kb * 1024, 0
        return None

    def telemetry(self, lookup: ExecutionLookup) -> ProcessTelemetry | None:
        self._validate_fence(lookup.invocation_key, lookup.fence)
        cache_key = (lookup.invocation_key, lookup.fence, lookup.native_ref)
        with self._custody.locked(lookup.invocation_key) as path:
            custody_path = path
            record = self._checked(path, lookup)
            if not record or record["boot_id"] != self._boot or not record.get("pid"):
                self._evict_telemetry_cache(lookup.invocation_key)
                return None
            running = _read(path.with_suffix(".running"))
            if running is None or _pid_reused(record["pid"], record["started"]):
                self._evict_telemetry_cache(lookup.invocation_key)
                return None
            now = time.monotonic()
            if self._telemetry_cache_ttl_s > 0.0:
                cached = self._telemetry_cache.get(cache_key)
                if cached is not None and (now - cached[0]) < self._telemetry_cache_ttl_s:
                    return cached[1]
            running_mono = float(running["monotonic"])
        # Perform /proc enumeration outside the custody flock so reconcile/cancel never block on telemetry.
        elapsed = max(0.0, time.monotonic() - running_mono)
        anon_rss, shared_max, fallback_rss, cpu, count = 0, 0, 0, 0.0, 0
        for pid, started in self._members(custody_path, record).items():
            with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                if (process := _process(pid, started)) is None:
                    continue
                with process.oneshot():
                    usage = process.cpu_times()
                    status_mem = self._read_proc_status_mem_bytes(pid)
                    if status_mem is not None:
                        anon_rss += status_mem[0]
                        if status_mem[1] > shared_max:
                            shared_max = status_mem[1]
                    else:
                        mem_bytes = self._read_proc_pss_bytes(pid)
                        if mem_bytes is None:
                            mem_bytes = process.memory_info().rss
                        fallback_rss += mem_bytes
                cpu += usage.user + usage.system
                count += 1
        rss = anon_rss + shared_max + fallback_rss
        sample = ProcessTelemetry(count, rss, cpu, elapsed)
        if self._telemetry_cache_ttl_s > 0.0:
            self._telemetry_cache[cache_key] = (time.monotonic(), sample)
        return sample

    def update_deadline(self, invocation_key: str, fence: ExecutionFence, timeout_s: float) -> bool:
        """Atomically extend a running or granted invocation's deadline via durable .deadline sidecar."""
        if type(timeout_s) not in (int, float) or not isfinite(timeout_s) or float(timeout_s) <= 0:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Extended timeout_s must be finite and positive")
        self._validate_fence(invocation_key, fence)
        with self._custody.locked(invocation_key) as path:
            record = self._checked(path, ExecutionLookup(invocation_key, fence))
            if record is not None and record.get("settled"):
                return False
            deadline_path = path.with_suffix(".deadline")
            existing_dl = _read(deadline_path)
            if isinstance(existing_dl, Mapping):
                prev_t = existing_dl.get("timeout_s")
                if type(prev_t) in (int, float) and isfinite(prev_t) and float(prev_t) >= float(timeout_s):
                    return True
            _write(deadline_path, {
                "invocation_key": invocation_key,
                "fence": fence,
                "timeout_s": float(timeout_s),
                "updated_utc": time.strftime("%FT%TZ", time.gmtime()),
            })
            return True

    def read_log_tail(
        self, invocation_key: str, *, max_bytes: int = 4096, max_lines: int = 20,
    ) -> str | None:
        """Read a symlink-safe bounded tail of an invocation's process log."""
        log_path = self._custody.path / (content_digest(invocation_key) + ".log")
        try:
            if log_path.is_symlink() or not log_path.is_file():
                return None
            size = log_path.stat().st_size
            bounded = max(256, min(262144, int(max_bytes)))
            with log_path.open("rb") as stream:
                stream.seek(max(0, size - bounded))
                raw = stream.read(bounded)
        except OSError:
            return None
        text = raw.decode("utf-8", errors="replace")
        if max_lines > 0:
            lines = text.splitlines()
            if len(lines) > max_lines:
                return "\n".join(lines[-max_lines:])
        return text

    def cancel(self, target: ExecutionRef, fence: ExecutionFence) -> CancelReceipt:
        self._evict_telemetry_cache(target.invocation_key)
        lookup = ExecutionLookup(target.invocation_key, fence, target)
        self._validate_fence(lookup.invocation_key, fence)
        with self._custody.locked(target.invocation_key) as path:
            record = self._checked(path, lookup)
            if record is None:
                return CancelReceipt(True)
            initial = self._observe(path, lookup, record, announce_unknown=False)
            if initial.release_proof is not None:
                return CancelReceipt(True, termination_confirmed=True, evidence_ref=initial.release_proof.evidence_ref)
            if record["boot_id"] != self._boot:
                return CancelReceipt(True)
            delivered = self._terminate(path, record)
            final = self._observe(path, lookup, _read(path), announce_unknown=False)
            proof = final.release_proof
            return CancelReceipt(True, delivered, proof is not None,
                                 evidence_ref=proof.evidence_ref if proof else None)

    @staticmethod
    def _members(path: Path, record: dict, *, scan_env: bool = False) -> dict[int, float]:
        members = _session_members(record["pid"])
        detached_path = path.with_suffix(".detached")
        persisted = dict(_read(detached_path) or {})
        for raw_pid, started in persisted.items():
            pid = int(raw_pid)
            if _process(pid, started) is not None:
                members[pid] = started
        if sup := _process(record["pid"], record["started"]):
            for child in _descendants(sup):
                with suppress(psutil.NoSuchProcess):
                    started = child.create_time()
                    if child.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                        members[child.pid] = started
        if scan_env and isinstance(token := record.get("custody_token"), str) and token:
            newly_found: dict[str, float] = {}
            for pid, started in _token_members(token).items():
                members[pid] = started
                if pid != record["pid"] and persisted.get(str(pid)) != started:
                    newly_found[str(pid)] = started
            if newly_found:
                persisted.update(newly_found)
                with suppress(OSError):
                    _write(detached_path, persisted)
        return members

    def _terminate(self, path: Path, record: dict) -> bool:
        pid = record["pid"]
        delivered = False
        for sig, duration in ((signal.SIGTERM, self._term_grace_s + 1.5), (signal.SIGKILL, 3.0)):
            try:
                if _pid_reused(pid, record["started"]):
                    return delivered
                if _process(pid, record["started"]) is None:
                    # Check each surviving session or detached member's birth fingerprint before signaling.
                    delivered = _signal_members(self._members(path, record, scan_env=True), sig) or delivered
                elif sig == signal.SIGTERM and record.get("cooperative_cancel"):
                    # The supervisor may still be starting. A durable request
                    # gives it a chance to confirm that the stage never ran.
                    try:
                        _write(path.with_suffix(".cancel"), {"requested": True})
                    except OSError as exc:
                        raise _unknown("The cancellation request could not be recorded") from exc
                    delivered = True
                else:
                    # Supervisors started by older daemons or exceeding grace still need a signal.
                    if sig == signal.SIGKILL:
                        # Snapshot and kill all subreaper descendants BEFORE killing the subreaper itself,
                        # giving the subreaper a brief window to reap its adopted children cleanly without zombies.
                        live_children = {
                            child_pid: started
                            for child_pid, started in self._members(path, record, scan_env=True).items()
                            if child_pid != pid
                        }
                        if live_children:
                            detached_path = path.with_suffix(".detached")
                            persisted = dict(_read(detached_path) or {})
                            persisted.update({str(k): v for k, v in live_children.items()})
                            with suppress(OSError):
                                _write(detached_path, persisted)
                            delivered = _signal_members(live_children, sig) or delivered
                            reap_deadline = time.monotonic() + 0.4
                            while time.monotonic() < reap_deadline:
                                if _process(pid, record["started"]) is None:
                                    break
                                remaining = {
                                    cpid: st for cpid, st in self._members(path, record, scan_env=False).items()
                                    if cpid != pid
                                }
                                if not remaining:
                                    break
                                time.sleep(_POLL_S)
                    if _process(pid, record["started"]) is not None:
                        with suppress(ProcessLookupError):
                            os.killpg(pid, sig)
                            delivered = True
                    if sig == signal.SIGKILL:
                        post_children = {
                            child_pid: started
                            for child_pid, started in self._members(path, record, scan_env=True).items()
                            if child_pid != pid
                        }
                        if post_children:
                            _signal_members(post_children, sig)
                        if delivered:
                            _write(path, {**(_read(path) or record), "forced_cancel_delivered": True})
                deadline = time.monotonic() + duration
                while time.monotonic() < deadline:
                    if not self._members(path, record, scan_env=sig == signal.SIGKILL):
                        return delivered
                    time.sleep(_POLL_S)
            except (PermissionError, psutil.AccessDenied):
                return delivered
        return delivered

    def recover_orphans(self, *, reap: bool = False) -> tuple[ExecutionObservation, ...]:
        """Reconcile the custody journal, optionally stopping verified live sessions.

        The caller commits observations before forwarding each release proof to the allocator.
        """
        observations = []
        for path in sorted(self._custody.path.glob("*.json")):
            if path.name.startswith("."):
                continue
            record = _read(path)
            if record is None:
                continue
            ref = self._native(record)
            lookup = ExecutionLookup(record["invocation_key"], ExecutionFence(**record["fence"]), ref)
            observation = self.reconcile(lookup)
            if reap and observation.ref is not None and observation.state in (
                StageState.STARTING, StageState.RUNNING, StageState.UNKNOWN
            ):
                self.cancel(observation.ref, lookup.fence)
                observation = self.reconcile(lookup)
            observations.append(observation)
        return tuple(observations)


def _ssh_worker() -> None:
    """Remote entry point for the SSH adapter's JSON request over standard input."""
    request = json.load(sys.stdin)
    backend = LocalProcessBackend(request["state_dir"], term_grace_s=float(request.get("term_grace_s", 1.0)))
    method = request["method"]
    payload = request["payload"]
    fence = ExecutionFence(**payload["fence"])
    if method == "launch":
        stage = dict(payload["stage"])
        stage["resources"] = ResourceSpec(**stage["resources"])
        grant = ExecutionGrant(
            payload["invocation_key"], payload["request_digest"], fence,
            ReservationRef(**payload["reservation"]), BoundaryRef(**payload["boundary"]),
            StageSpec(**stage),
        )
        if "assigned_devices" in request:
            reply = backend._launch(grant, assigned_devices=tuple(request["assigned_devices"]),
                                    rank_environment=request["rank_environment"])
        else:
            reply = backend.launch(grant)
    elif method in ("reconcile", "stop"):
        ref = ExecutionRef(**payload["native_ref"]) if payload["native_ref"] else None
        lookup = ExecutionLookup(payload["invocation_key"], fence, ref)
        reply = backend._stop_by_invocation(lookup) if method == "stop" else backend.reconcile(lookup)
    elif method == "cancel":
        reply = backend.cancel(ExecutionRef(**payload["target"]), fence)
    else:
        raise ValueError("Unknown compute operation")
    sys.stdout.buffer.write(canonical_json(reply))
