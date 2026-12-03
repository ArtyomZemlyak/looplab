"""Linux subreaper for local GPU leases, independent of the launching CLI."""

from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path


_PR_SET_CHILD_SUBREAPER = 36
_local = threading.local()


def register(lease):
    leases = getattr(_local, "leases", None)
    if leases is None:
        leases = _local.leases = {}
    leases[lease.cuda_visible_devices] = lease
    return leases


def current_lease(mask):
    return getattr(_local, "leases", {}).get(mask)


def write_record(path, row):
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(row, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def process_identity(pid):
    fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
    return int(fields[19]), fields[0]


def read_record(path):
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        status = row["status"]
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "unknown", "reason": "lease_record_unreadable"}
    if status == "exited":
        return row
    if status == "running" and sys.platform == "linux":
        try:
            start, state = process_identity(row["pid"])
            if start == row["starttime"] and state not in (b"Z", b"X"):
                return row
        except (OSError, ValueError, IndexError, KeyError, TypeError):
            return {**row, "status": "unknown", "reason": "process_identity_unavailable"}
        return {**row, "status": "unknown", "reason": "supervisor_identity_mismatch"}
    return {**row, "status": "unknown", "reason": "spawn_unconfirmed"}


def quarantined(path):
    marker = path.with_suffix(".supervisor")
    try:
        name = marker.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError):
        return True
    if not name.startswith("attempt-") or Path(name).name != name:
        return True
    return read_record(marker.parent / name)["status"] != "exited"


def launch_local(lease, argv, kwargs, env, popen):
    """Fence replay while the native subprocess backend owns the process tree."""
    from looplab.core.atomicio import atomic_write_text

    with lease._spawn_lock:
        if (lease.adopted or not lease._handles or lease._started
                or lease._record_path.exists()):
            raise ValueError("GPU lease has no spawn authority or already started a command")
        # A local claim proves only that launch was attempted. It carries no Linux PID evidence
        # and cannot authorize a replay, even after the host releases the lock handles.
        atomic_write_text(lease._record_path, json.dumps({"status": "starting", **lease._identity}),
                          mode=0o600)
        return popen(argv, **kwargs, env=env)


def launch(lease, argv, kwargs, env, popen):
    """Publish UNKNOWN before spawn. Only the subreaper may certify tree exit."""
    with lease._spawn_lock:
        if (lease.adopted or not lease._handles or lease._started
                or lease._record_path.exists()):
            raise ValueError("GPU lease has no spawn authority or already started a command")
        paths = lease._resource_paths
        record = lease._record_path
        fds = tuple(h.fileno() for h in [lease._global_handle, *lease._handles])
        write_record(record, {"status": "starting", **lease._identity})
        for path in paths:
            marker = path.with_suffix(".supervisor")
            with marker.open("w", encoding="utf-8") as handle:
                handle.write(record.name)
                handle.flush()
                os.fsync(handle.fileno())
        # Flush marker directory entries before any process can execute the workload.
        fd = os.open(record.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        sigmask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
        try:
            proc = popen(
                [sys.executable, "-I", "-S", str(Path(__file__).resolve()), str(record), *argv],
                **kwargs, pass_fds=fds, env=env,
            )
        except (OSError, ValueError, IndexError):
            write_record(record, {"status": "exited", **lease._identity})
            raise
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, sigmask)
        lease._started = True
        proc._looplab_lease_supervisor = True
        return proc


def _supervise(record, argv):
    # A subreaper receives even a setsid grandchild when its immediate parent exits.
    if ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER")
    cancelled = False

    def cancel(*_):
        nonlocal cancelled
        cancelled = True

    signal.signal(signal.SIGUSR1, cancel)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGUSR1})
    row = json.loads(record.read_text(encoding="utf-8"))
    row.update(status="running", pid=os.getpid(), starttime=process_identity(os.getpid())[0])
    write_record(record, row)
    # close_fds (the default) keeps lease descriptors out of the workload.
    try:
        child = subprocess.Popen(argv)
    except OSError as exc:
        write_record(record, {**row, "status": "exited"})
        print(f"failed to launch: {exc}", file=sys.stderr)
        return 127
    row.update(root_pid=child.pid, root_starttime=process_identity(child.pid)[0])
    write_record(record, row)
    rc = 1
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        if pid == child.pid:
            rc = child.returncode = os.waitstatus_to_exitcode(status)
        if pid == 0:
            if cancelled:
                # The single-threaded supervisor has not reaped between enumerating and
                # signalling these direct children, so none of these PIDs can be reused.
                children = Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()
                for pid_text in children:
                    try:
                        os.kill(int(pid_text), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            time.sleep(0.05)
    write_record(record, {**row, "status": "exited"})
    return 125 if cancelled else rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    sys.exit(_supervise(Path(sys.argv[1]), sys.argv[2:]))
