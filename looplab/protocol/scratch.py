"""Scratch directory resolution keeping large temporary snapshots/archives off root /tmp (/kube)."""

from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import shutil
import tempfile
from tempfile import TemporaryDirectory

_DEFAULT_MIN_SHM_FREE_BYTES = 64 * 1024 * 1024


def _closest_existing(path: Path) -> Path:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return probe


def is_tmpfs_path(path: str | Path) -> bool:
    """Return True when path (or its nearest existing parent) lives on a tmpfs mount (e.g. /dev/shm)."""
    probe = _closest_existing(Path(path).resolve())
    try:
        target_dev = os.stat(probe).st_dev
    except OSError:
        return False
    shm = Path("/dev/shm")
    if shm.is_dir():
        with suppress(OSError):
            if os.stat(shm).st_dev == target_dev:
                return True
    mounts = Path("/proc/self/mounts")
    if mounts.is_file():
        with suppress(OSError):
            for line in mounts.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) < 3 or parts[2] != "tmpfs":
                    continue
                mount_point = parts[1].replace("\\040", " ")
                with suppress(OSError):
                    if os.stat(mount_point).st_dev == target_dev:
                        return True
    return False


def _prepare_owner_dir(path: Path) -> bool:
    """Create path with 0o700 and verify it is a real directory owned by the current user."""
    try:
        if path.is_symlink():
            return False
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(path)
        if not os.path.isdir(path) or path.is_symlink():
            return False
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return False
        return os.access(path, os.W_OK | os.X_OK)
    except OSError:
        return False


def resolve_scratch_dir(
    *,
    scratch_dir: str | Path | None = None,
    state_dir: str | Path | None = None,
    min_shm_free_bytes: int = _DEFAULT_MIN_SHM_FREE_BYTES,
) -> Path:
    """Resolve the temporary scratch directory for snapshots, archives, and staging.

    Priority:
      1. Explicit `scratch_dir` argument (--scratch-dir).
      2. `LOOPLAB_SCRATCH_DIR` environment variable.
      3. `<state_dir>/.scratch` when `state_dir` already lives on tmpfs (e.g. /dev/shm).
      4. `/dev/shm/looplab-scratch-<uid>` when /dev/shm exists, is writable, and has sufficient free space.
      5. Fallback to `<state_dir>/.scratch` (if provided) or system `tempfile.gettempdir()`.
    """
    if scratch_dir is not None and str(scratch_dir).strip():
        chosen = Path(scratch_dir).resolve()
        chosen.mkdir(parents=True, exist_ok=True)
        return chosen

    env_val = os.getenv("LOOPLAB_SCRATCH_DIR", "").strip()
    if env_val:
        chosen = Path(env_val).resolve()
        chosen.mkdir(parents=True, exist_ok=True)
        return chosen

    if state_dir is not None and str(state_dir).strip():
        resolved_state = Path(state_dir).resolve()
        if is_tmpfs_path(resolved_state):
            chosen = resolved_state / ".scratch"
            if _prepare_owner_dir(chosen):
                return chosen

    shm = Path("/dev/shm")
    if shm.is_dir() and not shm.is_symlink() and os.access(shm, os.W_OK | os.X_OK):
        has_room = False
        with suppress(OSError):
            has_room = shutil.disk_usage(shm).free >= int(min_shm_free_bytes)
        if has_room:
            uid = os.getuid() if hasattr(os, "getuid") else 0
            candidate = shm / f"looplab-scratch-{uid}"
            if _prepare_owner_dir(candidate):
                return candidate
            pid_candidate = shm / f"looplab-scratch-{uid}-{os.getpid()}"
            if _prepare_owner_dir(pid_candidate):
                return pid_candidate

    if state_dir is not None and str(state_dir).strip():
        fallback = Path(state_dir).resolve() / ".scratch"
        if _prepare_owner_dir(fallback):
            return fallback

    return Path(tempfile.gettempdir()).resolve()


def scratch_tempdir(
    prefix: str = "looplab-",
    *,
    scratch_dir: str | Path | None = None,
    state_dir: str | Path | None = None,
    min_shm_free_bytes: int = _DEFAULT_MIN_SHM_FREE_BYTES,
) -> TemporaryDirectory[str]:
    """Create a TemporaryDirectory inside the resolved scratch directory (avoiding /tmp on /kube)."""
    base = resolve_scratch_dir(
        scratch_dir=scratch_dir,
        state_dir=state_dir,
        min_shm_free_bytes=min_shm_free_bytes,
    )
    return TemporaryDirectory(prefix=prefix, dir=str(base))


__all__ = [
    "is_tmpfs_path",
    "resolve_scratch_dir",
    "scratch_tempdir",
]
