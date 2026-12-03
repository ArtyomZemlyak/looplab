"""GPU inventory, footprint clamping, and lifecycle-scoped resource reservations.

The scheduler deals in *logical* GPU ids (the ordinals visible to the engine), while child
processes and Docker need the corresponding physical ids from ``CUDA_VISIBLE_DEVICES``.  Memory
inventory is deliberately optional: if the nvidia-smi inventory cannot be joined losslessly to the
visible logical set, admission falls back to count-only instead of guessing.

TIME IS THE SECOND RESOURCE A LANE RESERVES, and it lives here for that reason: the run's
eval-second ceiling (`max_eval_seconds`) is a pool exactly as the device free-list is, and the
admission that hands out devices is the admission that commits the seconds those devices will
burn.  `eval_time_admission_blocked` is the rule and `_reserve_eval_seconds` /
`_release_eval_seconds` are its ledger — both keyed by the same `(node_id, generation)` lifecycle
the device reservation is keyed by, and both process-local for the same reason (a resume folds the
log and finds a completed charge or nothing at all).
"""
from __future__ import annotations

import errno
import hashlib
import logging
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import uuid as uuidlib
from collections.abc import Mapping
from pathlib import Path
from typing import BinaryIO, Optional

import anyio

from looplab.core.atomicio import same_file_entry
from looplab.core.hardware import detect_gpus, gpu_compute_pids, gpu_group_layout, query_nvidia_smi
from looplab.core.models import effective_card_footprint, normalize_researcher_footprint
from looplab.runtime import lease_supervisor, landlock, read_allowlist, read_fence, seccomp
from looplab.runtime.sandbox import GpuPinUnenforceable, is_secret_env


_LOG = logging.getLogger(__name__)

# The fence warning as an operator reads it (doc 75 UX-03); `docs/guide/installation.md` quotes it
# and `tests/test_entry_page_budgets.py` holds the quote to this text.
READ_FENCE_REDUCED_WARNING = ("running as root or on Windows: native programs that eval code starts "
                              "can overwrite the sandbox read fence (see Installation)")


def read_fence_warning_lines(reduced: str, *, privileged: bool) -> list[tuple[int, str]]:
    """`(log level, message)` for a reduced fence (`read_fence.harden_guarantee`'s sentence).

    The short line NAMES A CAUSE, so it is said only where that cause holds — a root or Windows
    launch, the case it was written for (doc 75 UX-03), with the full sentence at DEBUG. Anywhere
    else (a filesystem that ignores mode bits, a stat that failed) the reduction is unexpected and
    its own sentence IS the warning: "running as root or on Windows" told a non-root operator the
    wrong cause and hid the real one below DEBUG (code review)."""
    if privileged:
        return [(logging.WARNING, READ_FENCE_REDUCED_WARNING), (logging.DEBUG, reduced)]
    return [(logging.WARNING, reduced)]


def _privileged_launch() -> bool:
    """Root, or Windows — the two launches the short fence warning describes."""
    return os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0)

_CUDA_DISABLED_SELECTORS = frozenset({"-1", "none", "nodevfiles", "void"})

# How often a still-blocked host-lease wait repeats its notice.  The wait itself re-polls every 0.5s
# (`_wait_for_gpu_change`), far too often to log; the FIRST tick is announced immediately because that
# is the one which otherwise reads as a hang, and the repeats exist only to prove the process is
# still waiting rather than wedged.
_LEASE_NOTICE_INTERVAL_S = 30.0
# Bounded read of the holder stamp below.  Only this module writes a lease file, so anything longer is
# a foreign/stale file and is reported as an unknown holder instead of being echoed back.
_LEASE_STAMP_BYTES = 64
# The byte the lease is LOCKED on -- beyond the stamp, never inside it. `msvcrt.locking` is a
# MANDATORY byte-range lock on Windows: a blocked peer's read of a locked byte fails with EACCES, so
# while the lock sat on byte 0 the stamp starting there could never be read by the one process it was
# written for -- every blocked wait said "holder unknown" (Windows CI run 35804658308, review
# 2026-09-22 round 2). `serve/scope_report_store.py::_try_lock_scope_action_descriptor` keeps its
# lease byte past its bounded marker for the same reason. Locking past EOF does not extend the file,
# and POSIX `flock` locks the whole file whatever the position. What the lock is checked against is
# the range a read ASKS for, not the bytes that exist -- so the reader must also ASK for no more than
# the stamp; see `describe_gpu_host_lease_holder`.
_LEASE_LOCK_BYTE = _LEASE_STAMP_BYTES + 1
# "this has not been resolved yet", distinct from a real `None` result ("this run has no fence" /
# "this run has no allow-list") — the difference decides whether the memo is a hit or a miss. Shared
# by `_read_fence_dir` and `_landlock_allow`, which memoize the same way for the same reason: both
# are asked once per eval from concurrent workers and both legitimately resolve to None.
_UNRESOLVED_FENCE = object()


def default_gpu_host_lease_path() -> Path:
    """Return the per-OS-user legacy interlock for local physical GPU allocation.

    PerDeviceGpuAllocator holds this file SHARED beside sorted per-UUID locks in ``.devices/``;
    historical whole-pool writers hold it EXCLUSIVELY. Canonicalizing ordinal/UUID aliases before
    locking preserves collision safety without serializing disjoint work. Container/OS-user
    boundaries still need an external scheduler because they need not share this filesystem.
    """
    suffix = str(os.getuid()) if hasattr(os, "getuid") else "user"
    return Path(tempfile.gettempdir()) / f"looplab-gpu-pool-{suffix}.lock"


def _ensure_private_devices_dir(directory: Path) -> tuple[os.stat_result, Optional[int]]:
    """Create `.devices` 0700 or verify an existing one is a plain private directory owned by us.

    Returns `(lstat_info, dir_fd)` where `dir_fd` is a verified `O_DIRECTORY|O_NOFOLLOW` descriptor
    on POSIX (`None` on Windows). Fails closed with `GpuPinUnenforceable` on symlinks/reparse
    points, foreign UIDs, loose group/other mode bits, or concurrent replacement races.
    """
    from looplab.core.atomicio import same_file_kind
    from looplab.core.pathsafe import is_reparse

    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        raise GpuPinUnenforceable(
            f"per-device GPU lease directory {directory} cannot be created: {exc}") from exc
    try:
        st = os.lstat(directory)
    except OSError as exc:
        raise GpuPinUnenforceable(
            f"per-device GPU lease directory {directory} cannot be inspected: {exc}") from exc
    if is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        raise GpuPinUnenforceable(
            f"per-device GPU lease directory {directory} is not a plain directory")
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None:
        if st.st_uid != geteuid():
            raise GpuPinUnenforceable(
                f"per-device GPU lease directory {directory} belongs to uid {st.st_uid}")
        if st.st_mode & 0o077:
            raise GpuPinUnenforceable(
                f"per-device GPU lease directory {directory} is open to other users "
                f"(mode {stat.S_IMODE(st.st_mode):o})")
    if os.name == "nt":
        return st, None
    dir_flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        dfd = os.open(directory, dir_flags)
    except OSError as exc:
        raise GpuPinUnenforceable(
            f"per-device GPU lease directory {directory} cannot be opened safely: {exc}") from exc
    try:
        fst = os.fstat(dfd)
        if (is_reparse(fst) or not stat.S_ISDIR(fst.st_mode)
                or same_file_kind(fst) != same_file_kind(st)):
            raise GpuPinUnenforceable(
                f"per-device GPU lease directory {directory} changed identity during open")
        if geteuid is not None and (fst.st_uid != geteuid() or (fst.st_mode & 0o077)):
            raise GpuPinUnenforceable(
                f"per-device GPU lease directory {directory} has untrusted ownership or mode")
        return fst, dfd
    except BaseException:
        os.close(dfd)
        raise


def _windows_range_lock(handle: BinaryIO, offset: int, *, shared: bool) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    lock_file = kernel32.LockFileEx
    lock_file.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                          wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(Overlapped)]
    lock_file.restype = wintypes.BOOL
    overlap = Overlapped(Offset=offset & 0xFFFFFFFF, OffsetHigh=(offset >> 32) & 0xFFFFFFFF)
    flags = 1 | (0 if shared else 2)
    ctypes.set_last_error(0)
    os_handle = msvcrt.get_osfhandle(handle.fileno())
    if not lock_file(wintypes.HANDLE(os_handle), flags, 0, 1, 0, ctypes.byref(overlap)):
        raise ctypes.WinError(ctypes.get_last_error())


def _windows_range_unlock(handle: BinaryIO, offset: int) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    unlock_file = kernel32.UnlockFileEx
    unlock_file.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                            wintypes.DWORD, ctypes.POINTER(Overlapped)]
    unlock_file.restype = wintypes.BOOL
    overlap = Overlapped(Offset=offset & 0xFFFFFFFF, OffsetHigh=(offset >> 32) & 0xFFFFFFFF)
    os_handle = msvcrt.get_osfhandle(handle.fileno())
    ctypes.set_last_error(0)
    if not unlock_file(wintypes.HANDLE(os_handle), 0, 1, 0, ctypes.byref(overlap)):
        raise ctypes.WinError(ctypes.get_last_error())


def _try_acquire_gpu_host_lease(
    path: Path,
    *,
    shared: bool = False,
    dir_fd: Optional[int] = None,
    entry_name: Optional[str] = None,
) -> Optional[BinaryIO]:
    """Try to lock ``path`` without blocking; return its live descriptor or ``None`` on contention.

    The descriptor is the ownership token: a normal release closes it explicitly and an abrupt process
    exit lets the OS release it.  Unsupported or untrustworthy locking fails closed because silently
    falling back to the process-local free list would reintroduce GPU over-allocation. ``shared`` is
    the per-device mode's interlock with the historical exclusive whole-pool lease.
    """
    from looplab.core.pathsafe import is_reparse

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    use_dir_fd = dir_fd is not None and entry_name is not None and os.name != "nt"
    try:
        if use_dir_fd:
            descriptor = os.open(entry_name, flags, 0o600, dir_fd=dir_fd)
        else:
            descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise GpuPinUnenforceable(
            f"host GPU allocation lease cannot be opened: {exc}") from exc
    try:
        opened = os.fstat(descriptor)
        entry = (
            os.stat(entry_name, dir_fd=dir_fd, follow_symlinks=False)
            if use_dir_fd
            else path.lstat()
        )
        # `same_file_entry` is the REPLACEMENT tier (doc 25 SC-11): the question here is only
        # whether the name we lstat'd is the inode we now hold open, and the lease file's CONTENT
        # legitimately changes under us. A hand-spelled pair is how that vocabulary drifted.
        if (not stat.S_ISREG(opened.st_mode) or is_reparse(entry)
                or same_file_entry(entry) != same_file_entry(opened)):
            raise GpuPinUnenforceable(
                "host GPU allocation lease is not a stable regular file")
        if opened.st_size == 0:
            os.write(descriptor, b"\0")
        os.lseek(descriptor, _LEASE_LOCK_BYTE, os.SEEK_SET)
        handle = os.fdopen(descriptor, "r+b", buffering=0)
        descriptor = -1
        try:
            if os.name == "nt":
                _windows_range_lock(handle, _LEASE_LOCK_BYTE, shared=shared)
            else:
                import fcntl

                fcntl.flock(handle.fileno(),
                            (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except OSError as exc:
            contention = (
                isinstance(exc, BlockingIOError)
                or exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}
                or getattr(exc, "winerror", None) in {33, 36, 158}
            )
            if contention:
                handle.close()
                return None
            raise GpuPinUnenforceable(
                f"host GPU allocation lease is unsupported: {exc}") from exc
        except (ImportError, AttributeError, NotImplementedError, ValueError) as exc:
            raise GpuPinUnenforceable(
                f"host GPU allocation lease is unsupported: {exc}") from exc
        _stamp_gpu_host_lease_holder(handle)
        return handle
    except BaseException:
        try:
            if "handle" in locals():
                handle.close()
            elif descriptor >= 0:
                os.close(descriptor)
        except OSError:
            pass
        raise


def _stamp_gpu_host_lease_holder(handle: BinaryIO) -> None:
    """Record the winning PID in the lease body so a BLOCKED peer can name who it is waiting for.

    Written only AFTER the lock is won: before that the bytes still belong to the live holder and
    overwriting them would erase the very answer this stamp exists to give.  Purely diagnostic — the
    descriptor, not the content, is the ownership token — so every failure is swallowed; a lease that
    could not be stamped simply reports an unknown holder.  The stamp lives in bytes the lock does
    NOT cover (`_LEASE_LOCK_BYTE`), which is what lets a blocked peer read it on Windows, where the
    lock is mandatory; `_release_gpu_host_lease` seeks back to the lock byte itself.
    """
    try:
        handle.seek(0)
        handle.write(f"pid={os.getpid()}\n".encode("ascii"))
        handle.flush()
        handle.truncate()
    except (OSError, ValueError):     # noqa: BLE001 -- a diagnostic stamp never fails a reservation
        pass
    finally:
        try:
            handle.seek(0)
        except (OSError, ValueError):
            pass


def describe_gpu_host_lease_holder(path) -> str:
    """Best-effort "who holds it" phrase for the contention notice.  Never raises.

    The holder is readable because the lease is per-OS-user by construction (`0o600`, uid in the
    name), a flock/`msvcrt` lock does not prevent a reader from opening the file, and the stamp sits
    outside the one byte `msvcrt` locks (`_LEASE_LOCK_BYTE`) — a Windows lock refuses READS of the
    byte it holds, which is why the stamp may never share it.  A stale or
    foreign body (a lease written by an older build, which stamped a single NUL) degrades to an
    honest "holder unknown" rather than echoing junk.

    UNBUFFERED, and that is the other half of the same rule. Windows checks a byte lock against the
    range `ReadFile` is ASKED for, even past EOF, and a buffered `read(64)` asks for a whole buffer
    -- `io.DEFAULT_BUFFER_SIZE`, 8192 bytes, there being no `st_blksize` on Windows -- from offset 0,
    which covers `_LEASE_LOCK_BYTE` however short the file is. So moving the lock past the stamp was
    not enough: every blocked wait still said "holder unknown" (Windows CI run 35817293259, review
    2026-09-22 wave 5, WIN-3). A raw read asks for exactly `_LEASE_STAMP_BYTES`, which ends before
    the lock byte.
    """
    try:
        with open(path, "rb", buffering=0) as handle:
            body = handle.read(_LEASE_STAMP_BYTES)
    except (OSError, ValueError):     # noqa: BLE001 -- diagnostics must not mask the real wait
        return "holder unknown"
    text = body.decode("ascii", "replace").strip("\x00 \t\r\n")
    if text.startswith("pid=") and text[4:].isdecimal():
        # Deliberately NOT liveness-checked: the lock is what proves a holder exists, and a
        # `kill(pid, 0)` race could print a reassuring "dead" for a holder that is very much alive.
        return f"held by pid {text[4:]}"
    return "holder unknown"


# AN ABANDONED LEASE (2026-09-23). `minionerec-backbones-v3` waited 70 minutes before its first eval
# on a lease "held by pid 2496": the v14 engine, whose thread-group leader was a ZOMBIE and whose one
# remaining thread sat in D state on a geesefs FUSE request (`request_wait_answer`). Such a thread
# ignores SIGKILL, so the flock it inherited is never released and every later run waits forever —
# while all four GPUs are idle. `describe_gpu_host_lease_holder` deliberately does not liveness-check
# (a `kill(pid, 0)` race could call a live holder dead); this does not either. It asks three questions
# whose answers cannot race into a false "abandoned": the kernel's own lock table says THIS pid holds
# the flock on THIS inode, the pid's leader is a zombie (it can never run again), and the GPU driver
# lists no compute context for it. Only then is the NAME moved aside — the zombie keeps its lock on the
# old inode, and the next open creates a fresh one. Linux only; anything unreadable answers "no".
_ABANDONED_LEASE_SUFFIX = ".abandoned"


def _flock_holders(path, locks_text: str, *, include_shared: bool = False) -> set[int]:
    """Pids holding `path`'s flock; shared per-device locks included only when requested."""
    try:
        st = os.stat(path)
    except OSError:
        return set()
    holders: set[int] = set()
    for line in locks_text.splitlines():
        parts = line.split()
        # "8: FLOCK  ADVISORY  WRITE 2496 00:95b:404254346 0 EOF"
        if (len(parts) < 6 or parts[1] != "FLOCK"
                or (parts[3] != "WRITE" and not (include_shared and parts[3] == "READ"))
                or not parts[4].isdecimal()):
            continue
        fields = parts[5].split(":")
        if len(fields) != 3:
            continue
        try:
            same = (int(fields[0], 16) == os.major(st.st_dev)
                    and int(fields[1], 16) == os.minor(st.st_dev)
                    and int(fields[2]) == st.st_ino)
        except ValueError:
            continue
        if same:
            holders.add(int(parts[4]))
    return holders


def _process_state(pid: int) -> str | None:
    """The one-letter state in `/proc/<pid>/stat` (read after the `(comm)` field, which may hold
    spaces or parentheses), or None when it cannot be read."""
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    tail = stat_text.rpartition(")")[2].split()
    return tail[0] if tail else None


def abandoned_gpu_host_lease_holder(path, *, locks_text: str | None = None, state_of=None,
                                    gpu_pids=None) -> int | None:
    """The pid of a lease holder that can provably never release it, else None (see above). The
    keyword seams exist for the tests; the engine passes none of them."""
    if locks_text is None:
        try:
            locks_text = Path("/proc/locks").read_text()
        except OSError:
            return None
    holders = _flock_holders(path, locks_text)
    if len(holders) != 1:
        return None
    pid = next(iter(holders))
    if (state_of or _process_state)(pid) != "Z":
        return None
    on_gpu = (gpu_pids or gpu_compute_pids)()
    if on_gpu is None or pid in on_gpu:
        return None
    return pid


def set_aside_abandoned_gpu_host_lease(path, pid: int) -> Path | None:
    """Rename the lease out of the next open's way; the new name, or None when the rename failed."""
    aside = Path(f"{path}{_ABANDONED_LEASE_SUFFIX}-pid{pid}-{int(time.time())}")
    try:
        os.rename(path, aside)
    except OSError:
        return None
    return aside


def _release_gpu_host_lease(handle: BinaryIO) -> None:
    """Release a live host lease; closing the descriptor is the authoritative crash-safe backstop."""
    try:
        handle.seek(_LEASE_LOCK_BYTE)
        if os.name == "nt":
            _windows_range_unlock(handle, _LEASE_LOCK_BYTE)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except (OSError, ImportError, AttributeError, NotImplementedError, ValueError):
        pass
    finally:
        try:
            handle.close()
        except OSError:
            pass


def physical_gpu_identities() -> list[dict]:
    """Visible physical GPUs as canonical ``{index, uuid}`` rows, or fail closed on ambiguity."""
    visible = os.environ.get("CUDA_VISIBLE_DEVICES")
    tokens = cuda_visible_device_tokens(visible) if visible is not None else None
    if tokens == []:
        return []
    rows = query_nvidia_smi("index,uuid", no_devices_empty=True) or []
    allowed = None if tokens is None else {token.lower() for token in tokens}
    out = []
    for fields in rows:
        if len(fields) < 2:
            continue
        try:
            index = int(fields[0])
        except ValueError as exc:
            raise GpuPinUnenforceable(f"invalid GPU ordinal in inventory: {fields[0]!r}") from exc
        uuid = fields[-1].strip()
        if allowed is not None and str(index).lower() not in allowed and uuid.lower() not in allowed:
            continue
        out.append({"index": index, "uuid": uuid})
    return _normalize_gpu_inventory(out)


def _normalize_gpu_inventory(rows) -> list[dict]:
    out, aliases = [], {}
    for row in rows:
        index, uuid = row.get("index"), str(row.get("uuid") or "").strip()
        if type(index) is not int or index < 0 or not uuid:
            raise GpuPinUnenforceable(f"incomplete physical GPU identity: {row!r}")
        canonical = uuid if uuid.lower().startswith(("gpu-", "mig-")) else f"GPU-{uuid}"
        for alias in (str(index), uuid.lower()):
            if alias in aliases and aliases[alias] != canonical:
                raise GpuPinUnenforceable(f"GPU alias {alias!r} is ambiguous")
            aliases[alias] = canonical
        out.append({"index": index, "uuid": canonical})
    out.sort(key=lambda row: row["uuid"])
    if len({row["index"] for row in out}) != len(out) or len({row["uuid"].lower() for row in out}) != len(out):
        raise GpuPinUnenforceable("duplicate physical GPU identity in inventory")
    return out


def allocate_rendezvous_ports(directory: Path, ports, *,
                              host: str = "127.0.0.1") -> tuple[list[int], list, list[Path]]:
    """Reserve ports cooperatively under the same lock root as the device lease."""
    if any(type(port) is not int or not 0 <= port <= 65535 for port in ports):
        raise GpuPinUnenforceable("rendezvous ports must be integers in 0..65535")
    explicit = [port for port in ports if port]
    if len(explicit) != len(set(explicit)):
        raise GpuPinUnenforceable("duplicate rendezvous port")
    chosen, handles, paths = [], [], []
    probes = []
    try:
        for port in ports:
            for _ in range(32):
                probe = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
                try:
                    probe.bind((host, port))
                    actual = probe.getsockname()[1]
                    path = directory / f"port-{actual}.lock"
                    handle = _try_acquire_gpu_host_lease(path)
                    if handle is not None and not lease_supervisor.quarantined(path):
                        probes.append(probe)
                        chosen.append(actual)
                        handles.append(handle)
                        paths.append(path)
                        break
                    if handle is not None:
                        _release_gpu_host_lease(handle)
                except OSError as exc:
                    raise GpuPinUnenforceable(f"rendezvous bind failed for port {port}") from exc
                finally:
                    if probe not in probes:
                        probe.close()
                if port:
                    raise GpuPinUnenforceable(f"rendezvous port {port} is reserved")
            else:
                raise GpuPinUnenforceable("no cooperative rendezvous port available")
    except BaseException:
        for handle in reversed(handles):
            _release_gpu_host_lease(handle)
        raise
    finally:
        for probe in probes:
            probe.close()
    return chosen, handles, paths


class PerDeviceGpuLease:
    """OS-owned reservation of specific physical UUIDs and the shared legacy interlock."""

    def __init__(self, devices: list[dict], handles: list, global_handle):
        self.devices = list(devices)
        self._handles = list(handles)
        self._global_handle = global_handle
        self._spawn_lock = threading.Lock()
        self._started = False
        self._registry = None
        self._record_path = None
        self._resource_paths = []
        self._identity = {}
        self.adopted = False
        self.observation = None
        self.group_env = {}

    @property
    def physical_ids(self) -> list[str]:
        return [row["uuid"] for row in self.devices]

    @property
    def cuda_visible_devices(self) -> str:
        return ",".join(self.physical_ids)

    def release(self) -> None:
        with self._spawn_lock:
            if self._registry is not None and self._registry.get(self.cuda_visible_devices) is self:
                self._registry.pop(self.cuda_visible_devices)
            handles, self._handles = self._handles, []
            if self._global_handle is not None:
                handles.insert(0, self._global_handle)
                self._global_handle = None
            for handle in reversed(handles):
                # LOCK_UN would unlock the supervisor's copy of this open-file description.
                if self._started:
                    handle.close()
                else:
                    _release_gpu_host_lease(handle)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def platform_aware_attempt_lease(record, identity, inventory):
    """Recover an existing attempt as observation only, on any platform."""
    from looplab.core.pathsafe import is_reparse

    try:
        entry = record.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise GpuPinUnenforceable("attempt lease evidence is unreadable") from exc
    if not stat.S_ISREG(entry.st_mode) or is_reparse(entry):
        raise GpuPinUnenforceable("attempt lease evidence must be a plain file")
    observation = lease_supervisor.read_record(record)
    if "request" not in observation:
        raise GpuPinUnenforceable("attempt lease evidence is UNKNOWN")
    incarnation = observation.get("incarnation")
    if (observation.get("attempt_id") != identity["attempt_id"]
            or type(incarnation) is not type(identity["incarnation"])
            or incarnation != identity["incarnation"]):
        raise GpuPinUnenforceable("attempt lease identity conflicts with its incarnation")
    if observation["request"] != identity["request"]:
        raise GpuPinUnenforceable("attempt lease request conflicts with its incarnation")
    requested, wanted, groups, ports, _host = identity["request"]
    devices = observation.get("devices")
    if (not isinstance(devices, list) or len(devices) != wanted
            or any(row not in inventory for row in devices)):
        raise GpuPinUnenforceable("attempt device evidence is UNKNOWN")
    uuids = [row["uuid"] for row in devices]
    if len(set(uuids)) != wanted or (requested and uuids != requested):
        raise GpuPinUnenforceable("attempt device evidence conflicts with its request")
    group_env = observation.get("group_env")
    if not isinstance(group_env, dict):
        raise GpuPinUnenforceable("attempt group evidence is UNKNOWN")
    expected = {}
    chosen = set()
    offset = 0
    for (name, count, ranks), port in zip(groups, ports):
        prefix = f"LOOPLAB_GROUP_{name}_"
        actual = group_env.get(prefix + "MASTER_PORT")
        if (not isinstance(actual, str) or not actual.isascii() or not actual.isdecimal()
                or len(actual) > 5 or not 1 <= int(actual) <= 65535
                or (port and int(actual) != port) or int(actual) in chosen):
            raise GpuPinUnenforceable("attempt rendezvous evidence conflicts with its request")
        chosen.add(int(actual))
        expected.update({prefix + "GPU_UUIDS": ",".join(uuids[offset:offset + count]),
                         prefix + "MASTER_PORT": actual, prefix + "RANKS": str(ranks)})
        offset += count
    if group_env != expected:
        raise GpuPinUnenforceable("attempt group evidence conflicts with its request")
    lease = PerDeviceGpuLease(devices, [], None)
    lease.adopted = True
    lease.observation = observation
    lease.group_env = group_env
    return lease


class PerDeviceGpuAllocator:
    """Fair all-or-nothing cross-process reservation by canonical physical UUID.

    One FIFO ticket admits one request at a time, preventing partial-set starvation. Device locks
    are taken in sorted UUID order; independent holders overlap, aliases collide, and every holder
    shares the global lock that the historical whole-pool mode takes exclusively. A process crash
    closes exactly its own descriptors, never a neighbour's.
    """

    def __init__(self, lease_path=None, *, inventory=None):
        self.lease_path = Path(lease_path) if lease_path is not None else default_gpu_host_lease_path()
        rows = physical_gpu_identities() if inventory is None else inventory
        self.inventory = _normalize_gpu_inventory(rows)
        self._ticket = None
        self._aliases = {}
        for row in self.inventory:
            self._aliases[str(row["index"])] = row["uuid"]
            self._aliases[row["uuid"].lower()] = row["uuid"]

    def _canonical(self, devices) -> list[str]:
        if devices is None:
            return []
        if isinstance(devices, (str, int)):
            devices = [devices]
        out = []
        for value in devices:
            token = str(value).strip()
            if token.isdecimal():
                token = str(int(token))
            canonical = self._aliases.get(token.lower())
            if canonical is None:
                raise GpuPinUnenforceable(f"unknown physical GPU identity: {value!r}")
            if canonical in out:
                raise GpuPinUnenforceable(f"GPU {canonical} was requested twice through aliases")
            out.append(canonical)
        return sorted(out)

    def _device_path(self, uuid: str) -> Path:
        prefix, suffix = uuid.split("-", 1)
        canonical_lock_id = f"{prefix.upper()}-{suffix.lower()}"
        digest = hashlib.sha256(canonical_lock_id.encode("utf-8")).hexdigest()[:32]
        return self.lease_path.with_name(f"{self.lease_path.name}.devices") / f"{digest}.lock"

    def _try_device(self, uuid: str):
        path = self._device_path(uuid)
        _st, dfd = _ensure_private_devices_dir(path.parent)
        try:
            handle = _try_acquire_gpu_host_lease(path, dir_fd=dfd, entry_name=path.name)
            if handle is not None and lease_supervisor.quarantined(path):
                _release_gpu_host_lease(handle)
                return None
            return handle
        finally:
            if dfd is not None:
                os.close(dfd)

    def cancel_pending(self) -> None:
        """Relinquish the caller's FIFO position after giving up admission."""
        if self._ticket is not None:
            self._ticket.release()
            self._ticket = None

    def acquire(self, *, devices=None, count: Optional[int] = None, fair: bool = True,
                gpu_groups=None, rendezvous_ports=None, rendezvous_host="127.0.0.1",
                attempt_id=None, incarnation=None, legacy_mask=None):
        """Return a `PerDeviceGpuLease`, or None on contention; invalid identity/count raises."""
        requested = self._canonical(devices)
        if devices is not None and not requested:
            raise GpuPinUnenforceable("an explicit GPU request may not be empty")
        if count is not None and (type(count) is not int or count <= 0):
            raise GpuPinUnenforceable("GPU count must be a positive integer")
        if requested and count is not None and len(requested) != count:
            raise GpuPinUnenforceable("GPU selectors and count disagree")
        wanted = len(requested) if requested else count
        if wanted is None:
            raise GpuPinUnenforceable("name GPU UUIDs/ordinals or a positive count")
        if wanted > len(self.inventory):
            raise GpuPinUnenforceable(f"requested {wanted} GPUs from {len(self.inventory)} visible")
        try:
            groups = gpu_group_layout(gpu_groups, wanted) if gpu_groups is not None else []
        except ValueError as exc:
            raise GpuPinUnenforceable(str(exc)) from exc
        ports = rendezvous_ports if rendezvous_ports is not None else [0] * len(groups)
        if not isinstance(ports, (list, tuple)) or len(ports) != len(groups):
            raise GpuPinUnenforceable("one rendezvous port per GPU group is required")
        if legacy_mask is not None:
            tokens = cuda_visible_device_tokens(legacy_mask) or []
            mask = [self._canonical([token])[0] for token in tokens]
            if not requested or mask != requested:
                raise GpuPinUnenforceable("legacy GPU mask differs from explicit selectors")
        keyed = attempt_id is not None or incarnation is not None
        if keyed and (not isinstance(attempt_id, str) or not attempt_id
                      or type(incarnation) not in (str, int) or incarnation == ""):
            raise GpuPinUnenforceable("keyed GPU lease requires an attempt ID and incarnation")
        directory = self._device_path(self.inventory[0]["uuid"]).parent
        _st, dfd = _ensure_private_devices_dir(directory)
        if dfd is not None:
            os.close(dfd)
        identity = {"attempt_id": attempt_id, "incarnation": incarnation,
                    "request": [requested, wanted, [list(g) for g in groups], list(ports),
                                rendezvous_host]}
        token = hashlib.sha256(repr((attempt_id, incarnation)).encode()).hexdigest() if keyed else (
            uuidlib.uuid4().hex)
        record = directory / f"attempt-{token}.json"
        if keyed:
            try:
                existing = platform_aware_attempt_lease(record, identity, self.inventory)
            except GpuPinUnenforceable:
                self.cancel_pending()
                raise
            if existing is not None:
                self.cancel_pending()
                return existing
        from looplab.engine.gpu_queue import GpuQueueTicket

        if fair and self._ticket is None:
            self._ticket = GpuQueueTicket(self.lease_path)
        ticket = self._ticket if fair else None
        global_handle = None
        handles, acquired = [], []
        committed = False
        try:
            if ticket is not None and ticket.ensure() and not ticket.is_head():
                return None
            global_handle = _try_acquire_gpu_host_lease(self.lease_path, shared=True)
            if global_handle is None:
                return None
            candidates = requested
            if not candidates:
                candidates = []
                for row in self.inventory:
                    probe = self._try_device(row["uuid"])
                    if probe is not None:
                        candidates.append(row["uuid"])
                        _release_gpu_host_lease(probe)
                    if len(candidates) == wanted:
                        break
            if len(candidates) < wanted:
                return None
            for uuid in candidates[:wanted]:
                handle = self._try_device(uuid)
                if handle is None:
                    return None
                handles.append(handle)
                acquired.append(next(row for row in self.inventory if row["uuid"] == uuid))
            paths = [self._device_path(row["uuid"]) for row in acquired]
            if keyed:
                attempt_handle = _try_acquire_gpu_host_lease(record.with_suffix(".lock"))
                if attempt_handle is None:
                    return None
                handles.append(attempt_handle)
                if record.exists():
                    return None
            chosen_ports, port_handles, port_paths = allocate_rendezvous_ports(
                directory, ports, host=rendezvous_host)
            handles.extend(port_handles)
            paths.extend(port_paths)
            lease = PerDeviceGpuLease(acquired, handles, global_handle)
            offset = 0
            for (name, count, ranks), port in zip(groups, chosen_ports):
                prefix = f"LOOPLAB_GROUP_{name}_"
                lease.group_env.update({
                    prefix + "GPU_UUIDS": ",".join(lease.physical_ids[offset:offset + count]),
                    prefix + "MASTER_PORT": str(port),
                    prefix + "RANKS": str(ranks),
                })
                offset += count
            if keyed:
                lease._record_path = record
                lease._resource_paths = paths
                lease._identity = {**identity, "devices": acquired, "group_env": lease.group_env}
                lease._registry = lease_supervisor.register(lease)
            committed = True
        except BaseException:  # noqa: BLE001 — release the FIFO ticket before propagating admission failure
            if ticket is not None:
                self.cancel_pending()
            raise
        finally:
            if not committed:
                for owned in reversed(handles):
                    _release_gpu_host_lease(owned)
                if global_handle is not None:
                    _release_gpu_host_lease(global_handle)
        if ticket is not None:
            ticket.release()
            self._ticket = None
        return lease


def cuda_visible_device_tokens(value: object) -> Optional[list[str]]:
    """Validate a ``CUDA_VISIBLE_DEVICES`` value without guessing device identity.

    ``None`` means the variable is absent and callers may use another inventory probe. An empty,
    disabled, malformed, or duplicate selector list means no schedulable devices. Numeric aliases are
    canonicalized for duplicate detection (``03`` and ``3`` name the same ordinal); UUID/MIG tokens are
    compared case-insensitively. Unknown non-empty token syntax remains CUDA's responsibility.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return []
    raw = value.split(",")
    tokens = [token.strip() for token in raw]
    if not tokens or any(not token for token in tokens):
        return []
    lowered = [token.casefold() for token in tokens]
    if any(token in _CUDA_DISABLED_SELECTORS for token in lowered):
        # A singleton disabled token is a normal CPU fence; mixing one with devices is malformed. Both
        # expose zero schedulable devices and must not be filtered into a positive-capacity list.
        return []
    seen: set[tuple[str, object]] = set()
    for token, folded in zip(tokens, lowered):
        identity: tuple[str, object] = (
            ("ordinal", int(token, 10)) if token.isdecimal() else ("token", folded))
        if identity in seen:
            return []
        seen.add(identity)
    return tokens


def schedulable_cuda_tokens(tokens: Optional[list[str]]) -> Optional[list[str]]:
    """Apply CUDA's OWN left-to-right truncation to an all-ordinal ``CUDA_VISIBLE_DEVICES`` fence.

    ``cuda_visible_device_tokens`` answers "is this selector well-formed"; this answers the different
    question "how many of those devices will the child process actually see".  CUDA parses an ordinal
    device list left to right and STOPS at the first index that does not exist, so on this two-GPU box
    ``CUDA_VISIBLE_DEVICES=0,1,2,3,4,5,6,7`` exposes TWO devices and ``CUDA_VISIBLE_DEVICES=7`` exposes
    NONE (verified against ``torch.cuda.device_count()``: 2 and 0).  Counting the tokens instead makes
    the engine believe in hardware the runtime will never hand it.

    That matters because the count is a WIDTH.  ``eval_parallel``/``llm_parallel`` ship ``0`` = AUTO =
    one experiment per detected GPU, and `run_started` pins the resolved integer permanently — so a
    transient env typo did not merely over-subscribe the box that saw it, it became the durable
    treatment every later resume ADOPTS (invariant #6, `_repin_settled_widths`).  A width of 8 on two
    GPUs also hands six evals a `CUDA_VISIBLE_DEVICES` naming a physical id CUDA drops, i.e. a silent
    CPU fallback rather than an honest refusal.  Agreeing with CUDA at the source fixes both, and it
    is a correction to the PROBE, not a new policy: nothing here decides what a width should be.

    Deliberately narrow, and FAIL-OPEN in every case where the ordinal inventory cannot judge:

    * UUID/MIG tokens are returned untouched — ``nvidia-smi``'s numeric index cannot bound them, and
      a MIG fence legitimately names more instances than there are physical GPUs;
    * so is every token list when the physical probe is unavailable, empty, or not the contiguous
      ``0..n-1`` block CUDA ordinals index into (no nvidia-smi, a driver error, ROCm, a CI box).

    ``nvidia-smi`` reports the PHYSICAL box regardless of ``CUDA_VISIBLE_DEVICES`` (measured: index
    0,1 under every fence above), which is what makes it a trustworthy bound for a fenced view rather
    than a circular one.
    """
    if not tokens or any(not token.isdecimal() for token in tokens):
        return tokens
    try:
        rows = detect_gpus()
    except Exception:  # noqa: BLE001 -- capability detection is best-effort by contract
        return tokens
    indices = {row.get("index") for row in rows if isinstance(row, dict)}
    if not indices or indices != set(range(len(rows))):
        # A partial/duplicated/non-contiguous inventory is not the ordinal space CUDA indexes, so it
        # cannot say which ordinals exist. Keep the operator's fence rather than guess it smaller.
        return tokens
    keep: list[str] = []
    for token in tokens:
        if int(token, 10) not in indices:
            break
        keep.append(token)
    return keep


def detect_gpu_inventory(logical_ids: list[int]) -> tuple[dict[int, str], dict[int, int]]:
    """Return ``(logical -> physical, logical -> free MiB)`` for the visible GPU set.

    ``CUDA_VISIBLE_DEVICES=3,7`` makes the engine see logical devices ``0,1``; subprocess pinning
    must nevertheless write ``3`` or ``7`` back into a fresh child environment.  UUID tokens are
    valid physical selectors too, but the current nvidia-smi inventory is indexed numerically, so
    their memory join intentionally degrades to count-only.
    """
    ids = list(logical_ids or [])
    cvd = os.environ.get("CUDA_VISIBLE_DEVICES")
    if cvd is not None:
        # The SAME two steps `_detect_gpu_ids` takes, in the same order: validate the selector, then
        # truncate it the way CUDA does.  Skipping the truncation here would make every fenced view it
        # shortens look like a probe mismatch and fail the whole inventory closed.
        tokens = schedulable_cuda_tokens(cuda_visible_device_tokens(cvd)) or []
        # _detect_gpu_ids derives the same count.  A mismatch means one of the probes changed or the
        # environment was malformed; an empty mapping makes any independently forged reservation fail
        # closed instead of escaping the operator's visibility fence through logical-id fallback.
        if len(tokens) != len(ids):
            return ({}, {})
        physical = {logical: tokens[pos] for pos, logical in enumerate(ids)}
    else:
        physical = {logical: str(logical) for logical in ids}

    try:
        rows = detect_gpus()
    except Exception:  # noqa: BLE001 -- capability detection is best-effort by contract
        return physical, {}
    by_physical: dict[int, int] = {}
    try:
        for row in rows:
            index = row.get("index")
            free = row.get("mem_free_mib")
            if type(index) is not int or type(free) is not int or free < 0 or index in by_physical:
                return physical, {}
            by_physical[index] = free
        joined: dict[int, int] = {}
        for logical in ids:
            token = physical[logical]
            if not token.isdigit() or int(token) not in by_physical:
                return physical, {}
            joined[logical] = by_physical[int(token)]
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return physical, {}
    # An empty/partial inventory is count-only.  Memory-aware fitting is enabled only when every
    # visible device has a trustworthy row, preventing a missing device from becoming a false 0 MiB.
    return (physical, joined) if len(joined) == len(ids) else (physical, {})


def eval_time_admission_blocked(spent: float, reserved: float, estimate: float,
                                max_es: Optional[float]) -> bool:
    """May ONE MORE evaluation lane enter under the run's remaining eval-second allowance?

    THE DEFECT THIS REPLACES (doc 27 `eval-lanes-admit-without-reserving-time`). Every admission
    gate compared `total_eval_seconds` — time that has already been CHARGED, i.e. time whose
    evaluation has already landed a terminal — against `max_eval_seconds`. Nothing subtracted the
    time the lanes ALREADY RUNNING are going to charge, so with `max_parallel=4` and one second of
    allowance left, four lanes each read "1 s remaining, that is more than 0" and each entered.
    A "hard cumulative" ceiling that N lanes can cross simultaneously is a ceiling times N, and on
    the runs this matters for one lane is hours of GPU.

    THE RULE, in three clauses, each chosen against a way the naive version breaks a live run:

    * `spent >= max_es` — the ceiling is crossed on completed charges alone. Unchanged: this is
      the historical gate, and it stays FIRST so nothing about a reservation can weaken it.
    * `reserved <= 0` — NOTHING is in flight, so this lane is the one the ceiling's bounded
      overshoot has always allowed. It must be able to enter even when its own estimate is larger
      than the whole remaining allowance, or a run whose `max_eval_seconds` is below one eval's
      timeout would admit NOTHING, ever: no eval, no charge, no progress, and a budget that reads
      as a deadlock rather than as a stop. The overshoot is one evaluation, exactly as before.
    * otherwise `spent + reserved + estimate > max_es` — the balance is committed. The SECOND and
      later concurrent lanes are the ones the finding is about, and they are the ones this refuses.

    `estimate` is the worst-case charge of the lane being admitted (`_eval_seconds_estimate`), 0.0
    when the run cannot know it; with an unknown estimate the clause degrades to "stop admitting
    once the in-flight worst case has committed the balance", which is still strictly stricter than
    counting completed time alone. `max_es is None` (no ceiling) never blocks.
    """
    if max_es is None:
        return False
    if spent >= max_es:
        return True
    if reserved <= 0.0:
        return False
    return (spent + reserved + estimate) > max_es


class ResourceSchedulingMixin:
    """Resource-manager methods inherited by :class:`looplab.engine.orchestrator.Engine`."""

    def _ensure_resource_state(self) -> None:
        """Backstop for focused tests that construct an Engine via ``__new__``."""
        if not hasattr(self, "_gpu_ids"):
            self._gpu_ids = []
        if not hasattr(self, "_gpu_physical_ids"):
            self._gpu_physical_ids = {gpu: str(gpu) for gpu in self._gpu_ids}
        if not hasattr(self, "_gpu_mem"):
            self._gpu_mem = {}
        if not hasattr(self, "_free_gpus"):
            self._free_gpus = list(self._gpu_ids)
        if not hasattr(self, "_gpu_host_lease_path"):
            # Focused mixin users stay process-local unless they opt in. Engine always installs the
            # default path when it detects a GPU pool.
            self._gpu_host_lease_path = None
        if not hasattr(self, "_gpu_host_lease_handle"):
            self._gpu_host_lease_handle = None
        if not hasattr(self, "_gpu_queue_ticket"):
            # This process's place in the cross-run FIFO in front of the lease (`gpu_queue.py`),
            # minted on the first contended admission.
            self._gpu_queue_ticket = None
        if not hasattr(self, "_gpu_gate_reader"):
            # The run's own `gpu_gate.json` (hold / start_after), minted on first admission.
            self._gpu_gate_reader = None
        if not hasattr(self, "_gpu_host_lease_wait_since"):
            # Contention-notice bookkeeping (see `_note_gpu_host_lease_contention`). Lives here rather
            # than in Engine.__init__ so the focused mixin users get it too — the silent wait they can
            # reproduce is exactly the one worth narrating.
            self._gpu_host_lease_wait_since = None
        if not hasattr(self, "_gpu_host_lease_notice_at"):
            self._gpu_host_lease_notice_at = None
        if not hasattr(self, "_gpu_lock"):
            self._gpu_lock = threading.Lock()
        if not hasattr(self, "_gpu_condition"):
            self._gpu_condition = threading.Condition(self._gpu_lock)
        if not hasattr(self, "_gpu_epoch"):
            self._gpu_epoch = 0
        if not hasattr(self, "_eval_gpu_reservations"):
            self._eval_gpu_reservations = {}
        if not hasattr(self, "_eval_time_reservations"):
            # The eval-SECOND half of the same lifecycle reservation (see the module docstring).
            self._eval_time_reservations = {}
        if not hasattr(self, "_eval_repair_yielded"):
            self._eval_repair_yielded = set()
        if not hasattr(self, "_eval_unsettled_charges"):
            self._eval_unsettled_charges = {}

    def _memory_envelope(self, gpu_count: int) -> Optional[int]:
        """Largest per-GPU request for which ``gpu_count`` devices can fit."""
        mem = list(getattr(self, "_gpu_mem", {}).values())
        if not mem:
            return None
        n = max(1, min(int(gpu_count or 1), len(mem)))
        return sorted(mem, reverse=True)[n - 1]

    def _clamp_resource_footprint(self, footprint) -> dict | None:
        """Normalize and clamp quantitative footprint fields to the detected pool envelope.

        This is intentionally synchronous and does not reserve anything.  Developer-finalization and
        Card receipts use it to persist the *effective* quantities that admission will consume.
        When memory inventory is unavailable the requested memory is retained and admission degrades
        to count-only; silently fabricating a memory ceiling would be less honest than that fallback.
        """
        clean = normalize_researcher_footprint(footprint)
        if clean is None:
            return None
        total = len(getattr(self, "_gpu_ids", []) or [])
        out = dict(clean)
        if "gpus" in out and (total > 0 or out["gpus"] == 0):
            # Clamp over-declaration to a NON-EMPTY pool, but preserve a positive requirement when
            # discovery found no devices. The request layer below turns that state into an immediate
            # fail-closed reservation, so it neither spins forever nor silently runs as CPU/whole-box work.
            out["gpus"] = min(out["gpus"], total)
        if isinstance(out.get("gpu_mem_mib"), int):
            requested_gpus = out.get("gpus", 1)
            envelope = self._memory_envelope(requested_gpus)
            if envelope is not None:
                out["gpu_mem_mib"] = min(out["gpu_mem_mib"], envelope)
        return out

    @staticmethod
    def _card_for_node(state, node):
        """Resolve a Node's immutable Card spelling to one unambiguous canonical row."""
        card_id = getattr(getattr(node, "idea", None), "card_id", None)
        cards = getattr(state, "cards", None)
        if not isinstance(card_id, str) or not isinstance(cards, Mapping):
            return None
        card = cards.get(card_id)
        if card is None:
            # Replay collapses merged rows to canonical Cards and retains raw work-item ids only in
            # ``Card.aliases``. Resolve that bounded projection without trusting an event-order map;
            # ambiguous/corrupt ownership fails closed rather than borrowing another Card's pin.
            match = None
            for candidate in cards.values():
                aliases = getattr(candidate, "aliases", None)
                if isinstance(aliases, list) and card_id in aliases:
                    if match is not None:
                        return None
                    match = candidate
            card = match
        return card

    @classmethod
    def _card_resource_pin_for_node(cls, state, node):
        """Resolve the independent operator pin through a bounded canonical Card chain."""
        card = cls._card_for_node(state, node)
        return getattr(card, "resource_pin", None) if card is not None else None

    @classmethod
    def _operator_card_dropped_for_node(cls, state, node) -> bool:
        """Whether the explicit operator stop affordance owns this Node's canonical Card."""
        card = cls._card_for_node(state, node)
        return bool(
            card is not None
            and getattr(card, "status", None) == "dropped"
            and getattr(card, "dropped_by", None) == "operator"
        )

    def _task_gpu_capable(self) -> bool:
        """Whether THIS run's task can use a GPU at all — the other input to an UNSPECIFIED footprint.

        Nothing else in the request answers this question.  ``_eval_parallel`` and ``_gpu_ids`` describe
        the BOX, not the work, so with an undeclared footprint the scheduler was deciding "does this
        need a GPU?" from hardware alone: on a two-GPU host a `--kind quadratic` toy run (pure
        arithmetic, no CUDA anywhere in its solution code) reserved a device under AUTO width and the
        WHOLE pool under serial width, and therefore took the pool-wide cross-process host lease — so it
        blocked, invisibly and indefinitely, behind any co-hosted run's training job.

        The optional `gpu_capable()` TaskAdapter hook (registered in `adapters/tasks.py`) is the task's
        own answer.  ABSENT MEANS CAPABLE, deliberately: an adapter that has not thought about it, a
        third-party adapter, and a partially-constructed Engine all keep today's reserve-first behaviour,
        so the fix can never silently un-reserve work that really does touch a device.  Only an adapter
        that positively declares itself CPU-locked opts out.
        """
        if not hasattr(self, "task"):
            return True                              # focused mixin users / __new__ engines: unchanged
        probe = getattr(self.task, "gpu_capable", None)
        if not callable(probe):
            return True
        try:
            return bool(probe())
        except Exception:  # noqa: BLE001 -- a broken adapter hook must not un-reserve a real GPU job
            return True

    def _resource_request_for_node(self, node, *, resource_pin=None) -> dict:
        """Translate a node footprint into the effective admission request.

        UNSPECIFIED preserves the historical split FOR A GPU-CAPABLE TASK: a serial eval remains
        unpinned and can see the whole box; a parallel eval reserves one device.  A task that declares
        itself CPU-locked (`_task_gpu_capable`) instead makes an undeclared footprint a zero-device
        request, so it neither pins nor holds the pool — see `_try_reserve_node_resources`.  Explicit
        ``gpus=0`` is a CPU request and bypasses the GPU queue.  Explicit positive counts are clamped to
        the detected pool (0 on a GPU-less host -> ``required_unavailable``), so admission can fail
        closed without waiting forever for capacity that cannot exist or silently changing an explicit
        positive requirement into CPU work.

        A DECLARED footprint is still authoritative on a CPU-locked task: the researcher/operator
        outranks the adapter's blanket answer, and an over-declaration keeps failing closed exactly as
        before rather than being quietly downgraded.
        """
        raw = effective_card_footprint(
            getattr(getattr(node, "idea", None), "footprint", None),
            resource_pin,
        )
        effective = self._clamp_resource_footprint(raw)
        declared = raw is not None and "gpus" in raw
        cpu_only = bool(declared and raw.get("gpus") == 0)
        pool_size = len(getattr(self, "_gpu_ids", []) or [])
        required_unavailable = bool(declared and raw.get("gpus", 0) > 0 and pool_size == 0)
        parallel = max(1, int(self._eval_parallel or 1))
        task_gpu_capable = self._task_gpu_capable()
        if cpu_only:
            count = 0
        elif required_unavailable:
            count = int(raw["gpus"])
        elif declared:
            count = int((effective or {}).get("gpus", 0))
        elif pool_size and parallel > 1 and task_gpu_capable:
            count = 1
        else:
            count = 0
        memory = (effective or {}).get("gpu_mem_mib")
        return {
            "count": count,
            "gpu_mem_mib": memory if isinstance(memory, int) else None,
            "cpu_only": cpu_only,
            "required_unavailable": required_unavailable,
            "unspecified": not declared,
            # A SOURCE field, not an admission outcome: it is a property of the run's task, identical
            # for every node and every re-fold, so `_node_resource_reservation_is_current` compares it
            # like the rest of the request and can never see it drift.
            "task_gpu_capable": task_gpu_capable,
            "pin": bool(count > 0 and not required_unavailable),
            "footprint": effective,
        }

    def _node_resource_reservation_is_current(self, state, node, reservation) -> bool:
        """Verify that a reservation was formed for the Card pin in a fresh fold.

        A blocking GPU wait creates an operator-control race: the Card may be re-pinned while the
        waiter sleeps.  Callers re-fold after admission and use this comparison before starting the
        subprocess; a mismatch must release and retry instead of running with stale quantities.
        """
        if not isinstance(reservation, dict):
            return False
        expected = self._resource_request_for_node(
            node,
            resource_pin=self._card_resource_pin_for_node(state, node),
        )
        # ``pin`` and ``gpu_ids`` are admission outcomes, not source-request identity.  Exact device
        # assignment may differ after a release/retry even when the Card source footprint is unchanged.
        # ``admission_unpinnable`` is a fail-closed host-lease marker (also an admission outcome, not a
        # source field), so it must not make a still-valid pin look stale and trigger a release/retry loop.
        admitted_source = {
            key: value for key, value in reservation.items()
            if key not in {"gpu_ids", "pin", "whole_pool_unpinned", "admission_unpinnable"}
        }
        expected_source = {key: value for key, value in expected.items() if key != "pin"}
        return admitted_source == expected_source

    def _note_gpu_host_lease_contention(self, lease_path) -> None:
        """Narrate a blocked host-lease wait; called from inside ``_gpu_condition``.

        Without this the wait is TOTALLY silent: the run appends `setup_finished`, creates its nodes,
        and then nothing — `_wait_for_gpu_change` re-polls every 0.5s forever while another process
        holds the pool, which is indistinguishable from a deadlock and has repeatedly been
        misdiagnosed as one.  Deliberately at WARNING so it reaches stderr through logging's
        `lastResort` handler in a CLI run that never configured logging at all; rate-limited to
        `_LEASE_NOTICE_INTERVAL_S` because the poll rate is not a sane log rate.
        """
        now = time.monotonic()
        if self._gpu_host_lease_wait_since is None:
            self._gpu_host_lease_wait_since = now
            self._gpu_host_lease_notice_at = None
        if (self._gpu_host_lease_notice_at is not None
                and now - self._gpu_host_lease_notice_at < _LEASE_NOTICE_INTERVAL_S):
            return
        self._gpu_host_lease_notice_at = now
        _LOG.warning(
            "waiting for physical GPU devices through lease %s (%s) — waited %.0fs so far. A "
            "colliding UUID or an exclusive legacy holder blocks admission; disjoint devices can "
            "still run. If this work needs no GPU, declare footprint {\"gpus\": 0} on the idea/Card, "
            "or fence the run with CUDA_VISIBLE_DEVICES= to leave the pool entirely.",
            lease_path, describe_gpu_host_lease_holder(lease_path),
            now - self._gpu_host_lease_wait_since)

    def _note_gpu_host_lease_acquired(self, lease_path) -> None:
        """Close the loop on a notice we already emitted; called from inside ``_gpu_condition``."""
        waited_since = self._gpu_host_lease_wait_since
        self._gpu_host_lease_wait_since = None
        noticed = self._gpu_host_lease_notice_at is not None
        self._gpu_host_lease_notice_at = None
        if noticed and waited_since is not None:
            # Same level as the warning it answers: an operator who was told to expect a hang has to
            # see the hang end on the same stream, or the last thing in the log stays a scary warning.
            _LOG.warning("acquired the host GPU pool lease %s after %.0fs",
                         lease_path, time.monotonic() - waited_since)

    def _device_allocator(self, lease_path) -> PerDeviceGpuAllocator:
        physical = dict(getattr(self, "_gpu_physical_ids", {}) or {})
        existing = getattr(self, "_device_allocator_instance", None)
        if existing is not None and existing.lease_path == Path(lease_path):
            needed = [str(physical.get(g, g)) for g in self._gpu_ids]
            if all(
                (str(int(tok)) if tok.isdecimal() else tok.lower()) in existing._aliases
                for tok in needed
            ):
                return existing
        actual = physical_gpu_identities()
        if actual:
            aliases = {}
            for row in actual:
                aliases[str(row["index"])] = row["uuid"]
                aliases[row["uuid"].lower()] = row["uuid"]
            missing = [token for token in physical.values()
                       if (str(int(token)) if str(token).isdecimal()
                           else str(token).lower()) not in aliases]
            if missing:
                raise GpuPinUnenforceable(
                    f"physical GPU selectors are absent from the UUID inventory: {missing}")
            inventory = actual
        else:
            # Focused tests and older Engine constructions carry an explicit physical map. It is
            # already their inventory of record; production takes the nvidia-smi branch above.
            inventory = []
            for logical in self._gpu_ids:
                token = str(physical.get(logical, logical))
                index = int(token) if token.isdecimal() else int(logical)
                uuid = token if token.lower().startswith(("gpu-", "mig-")) else f"GPU-{token}"
                inventory.append({"index": index, "uuid": uuid})
        self._device_allocator_instance = PerDeviceGpuAllocator(lease_path, inventory=inventory)
        return self._device_allocator_instance

    def _acquire_gpus(self, n: int, mem: Optional[int] = None) -> Optional[list[int]]:
        """Atomically reserve the first ``n`` fitting logical devices.

        ``None`` means a populated pool is currently too busy and the caller should wait/re-scan;
        ``[]`` is an immediate no-GPU reservation (CPU request or a machine with no detected GPUs).
        Counts and memory are clamped to the pool envelope so an over-declaration cannot deadlock.
        """
        self._ensure_resource_state()
        total = len(self._gpu_ids)
        try:
            count = max(0, int(n))
        except (TypeError, ValueError, OverflowError):
            count = 0
        count = min(count, total)
        if count == 0 or total == 0:
            return []
        try:
            requested_mem = max(0, int(mem)) if mem is not None else None
        except (TypeError, ValueError, OverflowError):
            requested_mem = None
        envelope = self._memory_envelope(count)
        if requested_mem is not None and envelope is not None:
            requested_mem = min(requested_mem, envelope)
        with self._gpu_condition:
            fitting = [gpu for gpu in self._free_gpus
                       if requested_mem is None or not self._gpu_mem
                       or self._gpu_mem.get(gpu, -1) >= requested_mem]
            if len(fitting) < count:
                return None
            # THE GPU GATE (`engine/gpu_queue.py`, audit 2026-10-14 L-02) is asked on EVERY
            # acquisition, not only the one that has to take the host lease: a run that already
            # holds the lease (one evaluation on GPU 0) used to admit new GPU work on GPU 1 after
            # a `hold` or `drain`, so a drain never drained and a successor's `gpu_released`
            # waited on a pool its predecessor kept refilling (review g5 #1). What already runs
            # keeps its devices; only new devices wait — including an inline repair taking back
            # devices it YIELDED (`_reclaim_eval_devices`), exactly as it already waited whenever
            # that yield had released the lease.
            if self._gpu_gate_blocked():
                return None
            chosen = fitting[:count]
            lease_path = self._gpu_host_lease_path
            if lease_path is not None:
                # Cross-process ownership is now the SAME physical set as this process-local choice.
                # Per-device FIFO admission preserves fairness; disjoint holders overlap, while the
                # shared legacy lock still excludes an old whole-pool writer. Unknown aliases and an
                # incomplete inventory fail before any logical device is consumed.
                allocator = self._device_allocator(lease_path)
                requested = [str(self._gpu_physical_ids.get(gpu, gpu)) for gpu in chosen]
                lease = allocator.acquire(devices=requested)
                if lease is None:
                    dead = abandoned_gpu_host_lease_holder(lease_path)
                    aside = (set_aside_abandoned_gpu_host_lease(lease_path, dead)
                             if dead is not None else None)
                    if aside is not None:
                        _LOG.warning("the host GPU pool lease %s was held by pid %d, a ZOMBIE with no "
                                     "GPU context that can never release it; moved it aside to %s "
                                     "and retried", lease_path, dead, aside)
                        lease = allocator.acquire(devices=requested)
                if lease is None:
                    self._note_gpu_host_lease_contention(lease_path)
                    return None
                self._note_gpu_host_lease_acquired(lease_path)
                if self._gpu_host_lease_handle is None:
                    self._gpu_host_lease_handle = lease._global_handle
                if not hasattr(self, "_gpu_device_leases"):
                    self._gpu_device_leases = {}
                for gpu in chosen:
                    self._gpu_device_leases[gpu] = lease
                from looplab.engine.gpu_queue import write_holder
                write_holder(lease_path, run_dir=getattr(self, "run_dir", None))
            chosen_set = set(chosen)
            self._free_gpus[:] = [gpu for gpu in self._free_gpus if gpu not in chosen_set]
            self._gpu_epoch += 1
            return chosen

    def _release_gpus(self, gpu_ids) -> None:
        self._ensure_resource_state()
        released = [gpu for gpu in (gpu_ids or []) if gpu in self._gpu_ids]
        if not released:
            return
        with self._gpu_condition:
            leases = getattr(self, "_gpu_device_leases", None)
            completed = set()
            for gpu in released:
                if leases is not None and gpu in leases:
                    lease = leases.pop(gpu)
                    if lease not in completed and gpu not in leases.values():
                        completed.add(lease)
                if gpu not in self._free_gpus:
                    self._free_gpus.append(gpu)
            for lease in completed:
                lease.release()
            order = {gpu: pos for pos, gpu in enumerate(self._gpu_ids)}
            self._free_gpus.sort(key=lambda gpu: order[gpu])
            if (len(self._free_gpus) == len(self._gpu_ids)
                    and self._gpu_host_lease_handle is not None):
                # PerDeviceGpuLease.release above already closed this shared legacy interlock.
                self._gpu_host_lease_handle = None
                if self._gpu_host_lease_path is not None:
                    from looplab.engine.gpu_queue import clear_holder
                    clear_holder(self._gpu_host_lease_path, run_dir=getattr(self, "run_dir", None))
            self._gpu_epoch += 1
            self._gpu_condition.notify_all()

    def _gpu_gate_blocked(self) -> bool:
        """Is GPU admission held by this run's `gpu_gate.json`? Called under `_gpu_condition`.

        Cheap on the hot path: the reader re-reads the file only when its stat changes and probes
        a predecessor's engine lock at most every two seconds (`gpu_queue.GateReader`)."""
        from looplab.engine.gpu_queue import GateReader

        if self._gpu_gate_reader is None:
            self._gpu_gate_reader = GateReader(getattr(self, "run_dir", None))
        try:
            blockers = self._gpu_gate_reader.blockers()
        except Exception:  # noqa: BLE001 — an unreadable gate HOLDS (fail closed), never starts GPUs
            return True
        return bool(blockers)

    def _gpu_queue_place(self, lease_path):
        """This process's ticket in the host GPU queue, taken on first use; None when the queue is
        unusable here (Windows, an unwritable directory) and the unordered lease applies."""
        from looplab.engine.gpu_queue import GpuQueueTicket

        ticket = self._gpu_queue_ticket
        if ticket is None or Path(ticket.lease_path) != Path(lease_path):
            if ticket is not None:
                ticket.release()
            run_dir = getattr(self, "run_dir", None)
            ticket = GpuQueueTicket(lease_path, run_dir=run_dir)
            self._gpu_queue_ticket = ticket
        if not ticket.ensure():
            return None
        return ticket

    def _gpu_pool_epoch(self) -> int:
        self._ensure_resource_state()
        with self._gpu_condition:
            return self._gpu_epoch

    def _wait_for_gpu_change(self, expected: int) -> None:
        self._ensure_resource_state()
        with self._gpu_condition:
            if self._gpu_epoch == expected:
                # A finite wait lets an abandoned anyio worker exit promptly after cancellation.
                self._gpu_condition.wait(timeout=0.5)

    def _try_reserve_node_resources(self, node, *, resource_pin=None) -> Optional[dict]:
        request = self._resource_request_for_node(node, resource_pin=resource_pin)
        # A known positive requirement on an empty detected pool is admitted only as an immediate
        # fail-closed marker. Evaluate/confirm terminalize it without launching candidate code; returning
        # a marker (rather than None) avoids polling an epoch that can never move.
        if request["required_unavailable"]:
            return {**request, "gpu_ids": []}
        reserve_count = request["count"]
        whole_pool_unpinned = bool(
            request["unspecified"] and request["task_gpu_capable"]
            and reserve_count == 0 and self._gpu_ids)
        if whole_pool_unpinned:
            # Legacy serial execution intentionally leaves CUDA visibility untouched so one candidate
            # may use the whole box. Reserve every logical device internally for the same lifecycle;
            # otherwise an unpinned serial Run could bypass both the local pool and the host lease.
            # Gated on `task_gpu_capable` for the same reason the pinned branch is: this reservation
            # buys the child NOTHING (its env is left untouched either way) — its ONLY job is to stop a
            # co-hosted run from handing out devices this one might grab. A task whose solution code
            # cannot touch CUDA can grab nothing, so claiming the whole box on its behalf is pure
            # cross-process blocking with no counterpart benefit.
            reserve_count = len(self._gpu_ids)
        try:
            gpu_ids = self._acquire_gpus(reserve_count, request["gpu_mem_mib"])
        except GpuPinUnenforceable as exc:
            # The host GPU-pool lease could not be OPENED (EACCES on a squatted/stale lock, ELOOP,
            # read-only fs). This is NOT retryable via the pool epoch, and no admission caller handles
            # the raw exception — it would abort the run mid task-group with no terminal and re-crash on
            # every resume. Fail closed at the admission boundary with a durable marker (reservation, not
            # None, so no forever-wait) that `_resource_eval_env` re-raises at the launch boundary into
            # each caller's existing GpuPinUnenforceable → node-terminal / retry contract. Keep the
            # request's own `required_unavailable` (the pool may hold devices) so
            # `_node_resource_reservation_is_current` still matches the source; the extra marker key is
            # excluded from that comparison.
            return {**request, "gpu_ids": [], "admission_unpinnable": str(exc)[:400]}
        if gpu_ids is None:
            return None
        return {
            **request,
            "gpu_ids": gpu_ids,
            **({"whole_pool_unpinned": True} if whole_pool_unpinned else {}),
        }

    async def _wait_reserve_node_resources(self, node, *, resource_pin=None,
                                           wait_once: bool = False) -> Optional[dict]:
        """Reserve resources, optionally returning after one bounded condition tick.

        ``wait_once`` is used by lifecycle-aware callers.  A Card can be re-pinned from GPU to CPU
        while a GPU is busy without changing the pool epoch; an unbounded wait on the old snapshot
        would therefore sleep forever.  Returning ``None`` after the condition's finite tick lets the
        caller re-fold operator intent and retry against the canonical current pin.
        """
        while True:
            epoch = self._gpu_pool_epoch()
            reservation = self._try_reserve_node_resources(node, resource_pin=resource_pin)
            if reservation is not None:
                return reservation
            await anyio.to_thread.run_sync(self._wait_for_gpu_change, epoch,
                                           abandon_on_cancel=True)
            if wait_once:
                return None

    def _register_eval_resource_reservation(self, node_id: int, generation: int,
                                            reservation: dict) -> None:
        self._ensure_resource_state()
        with self._gpu_condition:
            self._eval_gpu_reservations[(int(node_id), int(generation))] = dict(reservation)

    def _eval_resource_reservation(self, node_id: int, generation: int) -> Optional[dict]:
        self._ensure_resource_state()
        with self._gpu_condition:
            value = self._eval_gpu_reservations.get((int(node_id), int(generation)))
            return dict(value) if value is not None else None

    def _clear_eval_resource_reservation(self, node_id: int, generation: int) -> None:
        self._ensure_resource_state()
        with self._gpu_condition:
            self._eval_gpu_reservations.pop((int(node_id), int(generation)), None)

    def _settle_eval_resource_reservation(self, node_id: int, generation: int,
                                          admitted: Optional[dict]) -> None:
        """A lane's `finally`: drop this lifecycle's reservation and free the devices it HOLDS NOW.

        Not the admission-time dict's devices: an inline repair hands its devices back while an LLM
        works and takes fresh ones for the next attempt (`_yield_eval_devices`), so what the lane
        holds at its end is the registry's entry, which may be different ids or none at all.
        Releasing the admission ids instead would free a sibling's GPU and leak this lane's own.
        `admitted` answers only for a lifecycle that never registered. A process quarantine outlives
        this return; its own monitor performs the deferred registry settlement and device release."""
        self._ensure_resource_state()
        key = (int(node_id), int(generation))
        with self._gpu_condition:
            current = self._eval_gpu_reservations.get(key)
            if current is not None and current.get("quarantined"):
                current["settlement_pending"] = True
                return
            held = self._eval_gpu_reservations.pop(key, None)
        self._release_gpus((held if held is not None else (admitted or {})).get("gpu_ids"))

    def _quarantine_eval_devices(self, node_id: int, generation: int, ownership: dict) -> bool:
        """Keep this lifecycle's devices until every recorded rank is confirmed gone.

        The monitor releases only the reservation token it was started for. If a later attempt
        reclaims the key, the old monitor cannot release its devices. Unsupported legacy records
        return False; an unreadable identity probe stays quarantined by `process_ownership_alive`.
        """
        if not ownership:
            return False
        from looplab.runtime.sandbox import process_ownership_alive

        if not process_ownership_alive(ownership):
            return False
        self._ensure_resource_state()
        key = (int(node_id), int(generation))
        with self._gpu_condition:
            held = self._eval_gpu_reservations.get(key)
            if held is None or not (held.get("gpu_ids") or []):
                return False
            if held.get("quarantined"):
                return True
            token = object()
            self._eval_gpu_reservations[key] = {**held, "quarantined": True,
                                                "quarantine_token": token,
                                                "process_ownership": ownership}
            ids = list(held["gpu_ids"])
        thread = threading.Thread(target=self._release_quarantined_when_exited,
                                  args=(key, token, ownership, ids), daemon=True)
        thread.start()
        return True

    def _release_quarantined_when_exited(self, key, token, ownership, ids) -> None:
        from looplab.runtime.sandbox import process_ownership_alive

        while process_ownership_alive(ownership):
            time.sleep(0.1)
        with self._gpu_condition:
            held = self._eval_gpu_reservations.get(key)
            if held is None or held.get("quarantine_token") is not token:
                return
            if held.get("settlement_pending"):
                self._eval_gpu_reservations.pop(key, None)
            else:
                # A repair may still need the same lifecycle. It reacquires only after this point;
                # the terminal path's already-run settlement instead removes the entry above.
                self._eval_gpu_reservations[key] = {
                    k: v for k, v in held.items()
                    if k not in {"quarantined", "quarantine_token", "process_ownership"}}
                self._eval_gpu_reservations[key].update(
                    {"gpu_ids": [], "yielded_gpus": len(ids)})
        self._release_gpus(ids)

    def _yield_eval_devices(self, node_id: int, generation: int) -> list:
        """Hand a lifecycle's devices back to the pool while it does work that needs none.

        Measured 2026-09-24 on a one-GPU MiniOneRec run: an inline repair -- a triage call, then
        Developer sessions, all LLM -- kept the node's reservation for 1h40m with the GPU at 0%
        while the next node sat built and unevaluated behind it. The reservation still names the
        lifecycle (its request fields, its key), only its devices go; `_reclaim_eval_devices` takes
        the same count back before the next attempt launches. Returns the ids given up ([] when
        there was nothing to give -- a CPU node, a fail-closed marker, an unregistered lifecycle)."""
        self._ensure_resource_state()
        key = (int(node_id), int(generation))
        with self._gpu_condition:
            held = self._eval_gpu_reservations.get(key)
            if held is not None and held.get("quarantined"):
                return []
            ids = list((held or {}).get("gpu_ids") or [])
            if not ids or held.get("admission_unpinnable") or held.get("required_unavailable"):
                return []
            self._eval_gpu_reservations[key] = {**held, "gpu_ids": [], "yielded_gpus": len(ids)}
        self._release_gpus(ids)
        return ids

    async def _reclaim_eval_devices(self, node_id: int, generation: int) -> Optional[dict]:
        """Take back as many devices as `_yield_eval_devices` gave up; the updated reservation, or
        None when nothing was yielded. Waits on the pool like an admission does. The acquire and
        the registry write happen with no await between them, so a cancel during the wait leaves
        the entry deviceless and the lane's `finally` frees nothing it does not hold."""
        self._ensure_resource_state()
        key = (int(node_id), int(generation))
        while True:
            with self._gpu_condition:
                held = self._eval_gpu_reservations.get(key)
            count = int((held or {}).get("yielded_gpus") or 0)
            if not count:
                return None
            epoch = self._gpu_pool_epoch()
            ids = self._acquire_gpus(count, held.get("gpu_mem_mib"))
            if ids:
                back = {k: v for k, v in held.items() if k != "yielded_gpus"}
                back["gpu_ids"] = ids
                with self._gpu_condition:
                    self._eval_gpu_reservations[key] = back
                return dict(back)
            await anyio.to_thread.run_sync(self._wait_for_gpu_change, epoch,
                                           abandon_on_cancel=True)

    def _eval_reservation_under_other_generation(self, node_id: int, generation: int) -> bool:
        """True when this node holds a live eval reservation under a DIFFERENT generation.

        That is the exact signature of a reset that landed between the dispatcher's admission (which
        registered the reservation under the OLD generation) and an eval worker's fresher fold (which
        reads the NEW ``node.attempt``): the current-generation lookup misses, but the dispatcher still
        owns this node's devices under the superseded key. It distinguishes that stale-key miss from a
        never-admitted node (recovery/test seam), which holds no reservation under any generation.
        """
        self._ensure_resource_state()
        with self._gpu_condition:
            return any(
                nid == int(node_id) and gen != int(generation)
                for (nid, gen) in self._eval_gpu_reservations
            )

    def _eval_seconds_estimate(self, node=None) -> float:
        """The worst-case eval seconds ONE admission may charge — the number a lane reserves.

        The per-eval WALL-CLOCK ceiling the run is planned around (`effective_eval_time_budget`,
        i.e. the eval spec's own time budget on a repo/command task and `Settings.timeout`
        otherwise), raised to a governed researcher override when this node carries one — that
        override is a real ceiling for THIS node and clamped by `max_eval_timeout`, so ignoring it
        would under-reserve exactly the nodes that run longest.

        DELIBERATELY NOT STRETCHED, in two directions, and both are choices against over-reserving:
        the sweep multiplier is not applied (`effective_eval_time_budget` documents why it quotes
        the base number), and the reservation covers ONE attempt rather than the whole repair chain
        (`1 + inline_repair_attempts` timeouts). The chain has its own bound one level down —
        `_eval_decide_repair` re-folds `total_eval_seconds` between attempts and stops the chain at
        the ceiling — so reserving for it here would starve lanes to guard something already
        guarded. A lane reserves the charge it is certain it can incur, not the worst tail.

        0.0 means "not knowable" (a partially built Engine, a stub host, a non-finite timeout), and
        the admission rule degrades to the reserved-only clause rather than guessing.
        """
        from looplab.engine.shared import (effective_eval_time_budget,
                                           effective_researcher_eval_timeout)

        candidates = [effective_eval_time_budget(self)]
        if node is not None:
            candidates.append(effective_researcher_eval_timeout(self, getattr(node, "idea", None)))
        seconds = [float(c) for c in candidates if c is not None]
        return max(seconds) if seconds else 0.0

    def _reserve_eval_seconds(self, node_id: int, generation, seconds: float) -> None:
        """Commit this lifecycle's worst-case eval charge against the run's allowance."""
        self._ensure_resource_state()
        with self._gpu_condition:
            # Last write wins per lifecycle, exactly like the device reservation above: a
            # re-admission of the same (node, generation) replaces its own claim rather than
            # double-charging the allowance it is still holding.
            self._eval_time_reservations[(int(node_id), generation)] = max(0.0, float(seconds))

    def _release_eval_seconds(self, node_id: int, generation) -> None:
        """Hand back the unused portion: the evaluation has settled and its REAL cost is now in the
        log, where `total_eval_seconds` charges it. Released beside the devices, in the dispatcher's
        own `finally`, so a raise on any path cannot leak an allowance nobody is spending."""
        self._ensure_resource_state()
        with self._gpu_condition:
            self._eval_time_reservations.pop((int(node_id), generation), None)
            self._eval_unsettled_charges.pop((int(node_id), generation), None)
            self._eval_repair_yielded.discard((int(node_id), generation))
            self._gpu_epoch += 1
            self._gpu_condition.notify_all()

    def _yield_eval_lane(self, node_id: int, generation: int, actual_seconds: float) -> bool:
        """Park physical occupancy and future allowance; retain all real unpublished chain spend."""
        self._ensure_resource_state()
        key = (int(node_id), generation)
        with self._gpu_condition:
            if key not in self._eval_time_reservations and key not in self._eval_repair_yielded:
                return False  # direct phase probes/unadmitted lifecycle own no dispatch slot
            self._eval_time_reservations.pop(key, None)
            self._eval_unsettled_charges[key] = max(0.0, float(actual_seconds))
            self._eval_repair_yielded.add(key)
            self._gpu_epoch += 1
            self._gpu_condition.notify_all()
        from looplab.engine.speculation import notify_producer
        notify_producer(getattr(self, "_eval_notify", None), ("repair_yield", key))
        return True

    def _unsettled_eval_seconds(self) -> float:
        self._ensure_resource_state()
        with self._gpu_condition:
            return float(sum(self._eval_unsettled_charges.values()))

    def _reserved_eval_seconds(self) -> float:
        """Worst-case eval seconds every IN-FLIGHT lane may still charge."""
        self._ensure_resource_state()
        with self._gpu_condition:
            return float(sum(self._eval_time_reservations.values()))

    def _physical_gpu_ids(self, logical_ids) -> list[str]:
        mapping = getattr(self, "_gpu_physical_ids", {})
        logical = list(logical_ids or [])
        try:
            physical = [str(mapping[gpu]).strip() for gpu in logical]
        except (KeyError, TypeError):
            raise GpuPinUnenforceable(
                "reserved GPU has no trustworthy physical selector") from None
        # Defense in depth for manually constructed/resumed engines: a missing, disabled, malformed or
        # duplicate physical map must not make two scheduler leases target one device (or escape a fence).
        if logical and cuda_visible_device_tokens(",".join(physical)) != physical:
            raise GpuPinUnenforceable(
                "reserved GPU physical selectors are malformed or not unique")
        return physical

    def _read_fence_dir(self) -> Optional[str]:
        """Materialize this run's source-tree READ FENCE once and return its PYTHONPATH directory.

        `None` — and therefore no marker in the child env at all — only under `read_fence="off"`
        or on an engine with no run directory (the scheduler-only test doubles). Until 2026-09-06
        a non-repo task got no fence either ("no editable source exists, so there is nothing a
        node could read that it does not own"), which was true of READS and false of WRITES: the
        run RECORD is under every task's reach, and a toy or dataset node's `solution.py` is
        model-written code with the same `open('../../events.jsonl', 'a')` as a repo stage. So
        every run is fenced now; a run with no editable root gets a fence with no source roots
        and the record rule alone.

        Installed lazily rather than at `Engine.__init__` so a run that never launches an eval never
        writes the directory, and memoized on the instance because `_resource_eval_env` is called
        once per eval from concurrent workers (`install` is itself idempotent and atomic, so the
        memo is a cost optimization, not the correctness argument)."""
        cached = getattr(self, "_read_fence_cache", _UNRESOLVED_FENCE)
        if cached is not _UNRESOLVED_FENCE:
            return cached
        policy = str(getattr(self, "_read_fence", "deny") or "deny")
        spec = getattr(self, "_repo_spec", None)
        run_dir = getattr(self, "run_dir", None)
        # The no-fence answer depends on the policy and on there being a run directory to guard,
        # nothing else — an engine with neither (the scheduler-only test doubles) resolves to None.
        if policy == "off" or run_dir is None:
            self._read_fence_cache = None
            return None
        # THE ALLOW ENTRY IS NOT THE HOLE, and that was measured rather than argued (2026-08-25).
        # The item that stood here said this line allow-lists the directory holding the fence's own
        # `sitecustomize.py`, so a node could `open(fence, "w")` and disarm the run — driven end to
        # end, and true. But re-running it with the DEFAULT layout (`--out` outside the repo) shows
        # `fence_inputs` had already dropped this entry: it keeps only strict DESCENDANTS of an
        # editable root, so `allow` was `()` — and the overwrite succeeded anyway. The fence's own
        # source is unprotected because it lives outside every fenced root, which is true of every
        # place it could legally be written; relocating it out of the allow entry's reach would have
        # changed nothing, because "outside the allow list" is not "inside a fenced region" and the
        # only fenced region is the operator's tree, where the engine must not write. So the fix is
        # the other candidate, and it lives where the file is created rather than here:
        # `read_fence.install` -> `_harden` (mode 0444, the kernel rung) plus the template's `_SELF`
        # (which refuses the `os.chmod`/`os.remove`/`os.rename` that would undo it).
        #
        # This entry stays for the reason it was always there: a run may legitimately be `--out`-ed
        # inside the repo it edits, and then its own outputs must stay readable to its own eval.
        roots, allow, dropped, swallowed = read_fence.fence_inputs(
            spec, allow=[str(run_dir)])
        try:
            resolved = read_fence.install(run_dir, roots=roots, allow=allow, policy=policy)
        except OSError as exc:
            # An unwritable run dir must not take down the run: the fence is a safety net over an
            # authoring error, not a correctness precondition of the eval. Loud, once, then unfenced.
            _LOG.warning("read fence could not be installed under %s (%s); evals run UNFENCED",
                         self.run_dir, exc)
            resolved = None
        if resolved:
            # THE KERNEL RUNG'S PRECONDITION, said out loud (`read_fence.harden_guarantee`). The
            # fence's self-protection has two rungs, and the kernel one (mode 0444) is inert
            # wherever the launch holds CAP_DAC_OVERRIDE — only the Docker tier drops capabilities,
            # the subprocess tier inherits this process's. Measured on a root box: the fenced
            # child's `open(<fence>, "w")` goes THROUGH and nothing anywhere said so. One line per
            # run, beside the two warnings below, so a privileged deployment reads as what it is.
            reduced = read_fence.harden_guarantee(Path(resolved) / "sitecustomize.py")
            if reduced:
                # ONE LINE an operator can judge, the full account at DEBUG (doc 75 UX-03): the
                # 388-character sentence was written for the fence's author and was the first thing
                # every run as root or on Windows printed. The short line still names the residual
                # risk; `harden_guarantee`'s own words are untouched — they are the security record.
                for level, message in read_fence_warning_lines(
                        reduced, privileged=_privileged_launch()):
                    _LOG.log(level, "%s", message)
        if dropped:
            # A dropped root is the one case where the operator's fence silently shrinks, so say so.
            _LOG.warning("read fence ignoring editable root(s) %s: fencing a path that broad would "
                         "refuse reads the interpreter itself needs", ", ".join(dropped))
        if swallowed:
            # The other way a fence evaporates: an allow prefix CONTAINING a root (`--out .` beside
            # an editable `./repo` makes the run dir the repo's parent). `fence_inputs` refuses
            # those rather than letting them disable the fence, and this is the diagnostic that
            # keeps the refusal from being as silent as the hole it replaced.
            _LOG.warning("read fence ignoring allow prefix(es) %s: each CONTAINS an editable root, "
                         "so honoring it would disable the fence for the whole source tree",
                         ", ".join(swallowed))
        self._read_fence_cache = resolved
        return resolved

    def _resource_eval_env(self, reservation: Optional[dict], *, base: Optional[dict] = None,
                           inherit_host: bool = False) -> Optional[dict]:
        """Build the child env for a reservation without changing the unpinned legacy branch."""
        if reservation and reservation.get("admission_unpinnable"):
            # The host GPU-pool lease could not be opened at admission (see _try_reserve_node_resources).
            # Re-raise the exact cause HERE, at the launch boundary and BEFORE the unpinned-fallback
            # branch below, so a fail-closed host-lease marker (which keeps required_unavailable=False on
            # a populated pool) can never leak an unpinned full-host launch. Each caller's existing
            # GpuPinUnenforceable handler converts it into a durable node terminal / retry.
            raise GpuPinUnenforceable(reservation["admission_unpinnable"])
        if reservation and reservation.get("required_unavailable"):
            # discovery failure must not turn an explicit positive declaration into an
            # unpinned full-host launch. Evaluate/confirm convert this defensive refusal into their
            # durable terminal/retry contracts before any candidate process is started.
            raise GpuPinUnenforceable(
                "explicit GPU requirement cannot be satisfied: no GPUs were detected")
        if (not reservation or reservation.get("whole_pool_unpinned")
                or (not reservation.get("cpu_only") and not reservation.get("gpu_ids"))):
            return self._fenced_env(dict(base) if base is not None else None)
        # SECURITY (source-side strip): `inherit_host` shovels the host environment into the eval env so
        # a pinned/CPU reservation can override CUDA_VISIBLE_DEVICES. But the host env holds LLM_API_KEY /
        # cloud creds, and `run_argv` (subprocess tier) overlays this dict on top of its own
        # secret-filtered base — re-adding the secrets it just stripped — so we MUST filter here or the
        # subprocess tier leaks. Filter the inherited host env by `is_secret_env`, the same guard `run_argv`
        # applies to os.environ. The untrusted Docker tier ALSO strips secrets independently at its `-e`
        # choke point (`docker_gpu_env`), so this is defense-in-depth for that tier, not its sole guard.
        # `base` (LOOPLAB_EVAL_SEED, etc.) is the engine's own explicit env, kept as-is;
        # CUDA_VISIBLE_DEVICES is set below regardless.
        host = ({k: v for k, v in os.environ.items() if not is_secret_env(k, v)}
                if inherit_host else {})
        env = {**host, **(base or {})}
        env["CUDA_VISIBLE_DEVICES"] = (
            "" if reservation.get("cpu_only")
            else ",".join(self._physical_gpu_ids(reservation.get("gpu_ids"))))
        return self._fenced_env(env)

    def _fenced_env(self, env: Optional[dict]) -> Optional[dict]:
        """Stamp the READ FENCE marker onto a child env, or hand it back untouched.

        The unfenced case returns the SAME object it was given — including `None`, which several
        callers and `tests/test_gpu_resources.py` read as "unpinned, whole box, legacy behavior".
        Turning that `None` into `{}` would be safe for the Docker tiers (both `docker_gpu_argv` and
        `docker_gpu_env` branch on `CUDA_VISIBLE_DEVICES` being ABSENT, which a marker-only dict
        still satisfies) but it would rewrite a sentinel three other modules read, for nothing on a
        run that has no fence. So the dict is materialized only when there is a fence to carry."""
        fence = self._read_fence_dir()
        allow = self._landlock_allow()
        # The SYSCALL policy (`runtime/seccomp.py`, doc 52 row 28), a name rather than a derived
        # list: `off` — the default — stamps nothing, so an unfenced launch's env stays byte-identical.
        policy = str(getattr(self, "_syscall_fence", "off") or "off")
        syscall = policy if policy in seccomp.POLICIES and policy != "off" else None
        if not fence and not allow and not syscall:
            return env
        out = dict(env or {})
        if fence:
            out[read_fence.FENCE_DIR_ENV] = fence
        if allow:
            out[landlock.LANDLOCK_ENV] = allow
        if syscall:
            out[seccomp.SECCOMP_ENV] = syscall
        return out

    def _landlock_allow(self) -> Optional[str]:
        """This run's KERNEL read allow-list as the `landlock.LANDLOCK_ENV` wire string, or None.

        None whenever the rung is `off` — which is the DEFAULT, so on every run today this method
        returns None and `_fenced_env` is byte-identical to what it was. See `Settings.landlock` for
        why off is the default and for the exact evidence that would move it: the enforcement and the
        +2.1 %/open cost are verified on this box, and nobody has run an allow-list through a real
        GPU eval, which is the single largest unretired unknown in this design.

        DERIVED, never hand-written (`runtime/read_allowlist.py`): the operator's declared `data:` /
        `references:` mounts are part of the answer, because a legitimate outside read is exactly
        what a mount IS — measured, 1/116 corpus nodes distils from a teacher checkpoint that lives
        inside the editable root, and an allow-list that forgets the mounts kills that node.

        The node WORKDIR is deliberately absent from this run-level list and is added per launch by
        `runtime/sandbox.py::run_argv`, which is the only place that knows which workdir a given
        launch has (a node's, the repo root for `setup`, a stage's cwd).

        Memoized like `_read_fence_dir` and for the same reason: `_resource_eval_env` is called once
        per eval from concurrent workers, and the derivation walks the repo spec and `realpath`s
        every entry.
        """
        cached = getattr(self, "_landlock_cache", _UNRESOLVED_FENCE)
        if cached is not _UNRESOLVED_FENCE:
            return cached
        resolved = None
        if str(getattr(self, "_landlock", "off") or "off") == "enforce":
            allow = read_allowlist.derive(workdir=None, run_dir=str(self.run_dir),
                                          repo_spec=getattr(self, "_repo_spec", None))
            resolved = landlock.format_env(allow) or None
        self._landlock_cache = resolved
        return resolved
