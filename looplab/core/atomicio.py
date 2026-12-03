"""Atomic write helper (I1, ADR-17): unique temp file -> best-effort fsync -> os.replace.

Used for derived/snapshot files (config snapshot, HTML, projects/ui_settings; SQLite is its own
thing). The event log itself uses append+fsync (see eventstore) — torn final lines are tolerated on
read, which is the durability contract we actually test.

FUSE/S3-aware (JupyterHub geesefs/s3fs/goofys home mounts): fsync may raise/throttle and a fixed
`<name>.tmp` lets two concurrent writers (the engine subprocess + the UI server on the same run dir)
truncate each other — so we fsync best-effort and give every write its OWN temp via mkstemp.
"""
from __future__ import annotations

import errno
import math
import os
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

from looplab.core.pathsafe import is_reparse


def file_size_mtime(info: os.stat_result) -> tuple[int, int]:
    """Return size and nanosecond mtime for composition with an entry and mutation check."""
    return int(info.st_size), int(info.st_mtime_ns)


def file_identity(info: os.stat_result) -> tuple[int, ...]:
    """The canonical portable stat identity tuple for a `stat`/`lstat`/`fstat`.

    On POSIX this is the project's ordinary "same file, unchanged?" fence. On Windows, Python exposes
    creation time as ``st_ctime_ns``; callers that must detect same-file content mutation after mtime
    restoration need descriptor-bound ``FILE_BASIC_INFO.ChangeTime`` (as SpanIndex does), a content
    digest, or a fail-closed fallback. Only the digest survives a rewrite inside ONE tick of the clock
    that stamps file times: two ``fstat``s of one descriptor -- which carry ChangeTime on CPython
    3.12+ -- compared equal across such a rewrite on the Windows CI leg (review 2026-09-22 wave 5,
    WIN-3), so `serve/launch.py::read_confined_task_file` reads its bytes back. Each portable stat
    field still earns its place:

      * ``st_dev``/``st_ino`` — a REPLACEMENT: `os.replace` gives the name a different inode, so a
        same-size same-mtime swap is invisible without these.
      * ``st_size`` — the cheapest real change.
      * ``st_mtime_ns`` — nanoseconds, not seconds: a same-size rewrite inside one second is
        invisible to `st_mtime`, and on a fast local disk that is the COMMON case, not a corner.
      * ``st_ctime_ns`` — on POSIX, catches a same-size rewrite that preserved mtime (a restore, a
        `touch -r`, or an A/B/A edit); on Windows it is creation time and is not mutation proof.
      * ``st_file_attributes`` — Windows only (``getattr`` default 0 elsewhere): a file that gained
        a reparse point is no longer the file that was validated.

    Ten-plus sites used to re-derive this insight inline with their own copy of the reasoning, and
    the field sets had already drifted apart (doc 25 XP-02). A site that deliberately needs FEWER
    fields — a cache key that must not churn on ctime, an identity shared by `lstat` and `fstat`
    where Windows' ctime diverges — should say so against this definition rather than quietly
    omitting one.
    """
    return (
        *same_file_entry(info), *file_size_mtime(info),
        int(info.st_ctime_ns), int(getattr(info, "st_file_attributes", 0) or 0),
    )


def same_file_entry(info: os.stat_result) -> tuple[int, int]:
    """The WEAKEST useful tier: "does this name still point at the same file?" (doc 25 SC-11).

    `(st_dev, st_ino)` answers replacement only — an `os.replace` swap, an archive-and-recreate — and
    deliberately says nothing about the CONTENT. That is the right question for a reader holding an
    open cursor into an append-only log: growth is the normal path and must not invalidate the
    cursor, while a new inode under the same name must.

    Use `file_identity` when the question is "same file AND unchanged". Sites that need something in
    between (timestamps only, or an identity shared by `lstat`/`fstat` where Windows' ctime diverges)
    say so against these two definitions rather than spelling a third tuple with no stated reason —
    which is how six independent signatures drifted apart, some silently omitting `st_dev` or the
    Windows reparse field.
    """
    return int(info.st_dev), int(info.st_ino)


def same_file_kind(info: os.stat_result) -> tuple[int, ...]:
    """The MIDDLE tier: "the same directory entry, and still the same KIND of entry?" (doc 25 SC-11).

    `(st_dev, st_ino, st_mode, st_file_attributes)` — `same_file_entry` plus the two fields that say
    what the entry IS. It is the question every TOCTOU re-validation in the tree asks: a probe that
    lstat'd a directory (or a regular lock file), did something slow, and must now prove the name it
    is about to act on is still the same entry AND still a directory (a regular file) rather than a
    symlink, a FIFO or a reparse point swapped in underneath it. Content is deliberately outside it:
    a run directory gains children and a lock file gains bytes on the normal path, so `file_identity`
    would fail every one of these fences on ordinary activity.

    `st_mode` is compared WHOLE, permission bits included: these are ownership/authority fences, and a
    `chmod` under a probe is a change it should notice rather than one it should reason about.

    Four sites spelled this by hand and two of them omitted `st_file_attributes`, so on Windows an
    entry that gained a reparse point compared EQUAL to the entry that was validated — the same
    omission `file_identity` was written to stop. Adding it here is fail-closed: a mutated attribute
    now reads as "not the entry I checked", which is what each of those callers does with a mismatch.
    """
    return (int(info.st_dev), int(info.st_ino), int(info.st_mode),
            int(getattr(info, "st_file_attributes", 0) or 0))


# fsync timeout (seconds) before we give up on it for the rest of the process. Env-overridable.
# Parsed defensively: this module is imported transitively everywhere, so a garbage override
# (LOOPLAB_FSYNC_TIMEOUT=abc) must degrade to the default, not crash `import looplab` at load.
def _fsync_timeout() -> float:
    try:
        value = float(os.environ.get("LOOPLAB_FSYNC_TIMEOUT", "5") or 5)
    except (TypeError, ValueError):
        return 5.0
    return value if math.isfinite(value) and value > 0 else 5.0


_FSYNC_TIMEOUT = _fsync_timeout()
_FSYNC_DISABLED = False   # flips permanently once fsync is seen to BLOCK — a stalled FUSE mount

# Strict syncs are process-wide single-flight. If the kernel blocks one fsync past
# the deadline, retries fail closed without allocating another thread or duplicated descriptor.
# The worker clears these tokens only after the original syscall really returns.
_STRICT_FSYNC_CONDITION = threading.Condition()
_STRICT_FSYNC_ACTIVE_TOKEN: object | None = None
_STRICT_FSYNC_STALLED_TOKEN: object | None = None


def strict_fsync(fileno: int) -> None:
    """Confirm a sync or fail within the configured deadline.

    Paid-work claims cannot use the normal best-effort durability contract: starting a provider
    call after an unconfirmed claim could make a retry bill twice. Duplicate the descriptor so a
    timed-out sync thread can finish safely after the caller closes its own file handle.
    """
    global _STRICT_FSYNC_ACTIVE_TOKEN, _STRICT_FSYNC_STALLED_TOKEN

    deadline = time.monotonic() + max(0.0, _FSYNC_TIMEOUT)
    token = object()
    with _STRICT_FSYNC_CONDITION:
        while _STRICT_FSYNC_ACTIVE_TOKEN is not None:
            if _STRICT_FSYNC_STALLED_TOKEN is _STRICT_FSYNC_ACTIVE_TOKEN:
                raise TimeoutError("a previous durable fsync is still in progress")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("durable fsync wait timed out")
            _STRICT_FSYNC_CONDITION.wait(remaining)
        _STRICT_FSYNC_ACTIVE_TOKEN = token

    duplicate: int | None = None
    preserve_active = False
    try:
        duplicate = os.dup(fileno)
        worker_descriptor = duplicate
        done = threading.Event()
        failure: list[BaseException] = []

        def _sync(descriptor: int = worker_descriptor) -> None:
            global _STRICT_FSYNC_ACTIVE_TOKEN, _STRICT_FSYNC_STALLED_TOKEN
            try:
                os.fsync(descriptor)
            except BaseException as exc:  # noqa: BLE001 - propagate exact durability failure
                failure.append(exc)
            finally:
                try:
                    os.close(descriptor)
                except BaseException as exc:  # noqa: BLE001 - close failure is not a receipt
                    failure.append(exc)
                finally:
                    done.set()
                    with _STRICT_FSYNC_CONDITION:
                        if _STRICT_FSYNC_ACTIVE_TOKEN is token:
                            _STRICT_FSYNC_ACTIVE_TOKEN = None
                        if _STRICT_FSYNC_STALLED_TOKEN is token:
                            _STRICT_FSYNC_STALLED_TOKEN = None
                        _STRICT_FSYNC_CONDITION.notify_all()

        worker = threading.Thread(target=_sync, daemon=True)
        try:
            worker.start()
        except RuntimeError:
            owned_descriptor = duplicate
            duplicate = None
            os.close(owned_descriptor)
            raise
        except BaseException:
            # Thread.start() can be interrupted after the native worker has begun. Transfer the
            # descriptor irrevocably to that worker and quarantine strict syncs until it exits.
            duplicate = None
            preserve_active = True
            with _STRICT_FSYNC_CONDITION:
                if _STRICT_FSYNC_ACTIVE_TOKEN is token:
                    _STRICT_FSYNC_STALLED_TOKEN = token
                    _STRICT_FSYNC_CONDITION.notify_all()
            raise
    except BaseException:
        if duplicate is not None:
            try:
                os.close(duplicate)
            except OSError:
                pass
        if not preserve_active:
            with _STRICT_FSYNC_CONDITION:
                if _STRICT_FSYNC_ACTIVE_TOKEN is token:
                    _STRICT_FSYNC_ACTIVE_TOKEN = None
                if _STRICT_FSYNC_STALLED_TOKEN is token:
                    _STRICT_FSYNC_STALLED_TOKEN = None
                _STRICT_FSYNC_CONDITION.notify_all()
        raise

    try:
        completed = done.wait(max(0.0, deadline - time.monotonic()))
    except BaseException:
        with _STRICT_FSYNC_CONDITION:
            if _STRICT_FSYNC_ACTIVE_TOKEN is token:
                _STRICT_FSYNC_STALLED_TOKEN = token
                _STRICT_FSYNC_CONDITION.notify_all()
        raise
    if not completed:
        with _STRICT_FSYNC_CONDITION:
            if _STRICT_FSYNC_ACTIVE_TOKEN is token:
                _STRICT_FSYNC_STALLED_TOKEN = token
                _STRICT_FSYNC_CONDITION.notify_all()
                raise TimeoutError("durable fsync timed out")
        # The worker completed exactly at the deadline and cleared the active token.
        completed = done.is_set()
    if not completed:
        raise TimeoutError("durable fsync timed out")
    if failure:
        raise OSError("durable fsync failed") from failure[0]


def strict_fsync_parent(path: str | os.PathLike) -> None:
    """Confirm publication of a file or directory entry by flushing its parent.

    Flushing file contents does not confirm the name that makes those contents discoverable.
    Windows needs a Win32 directory handle, since the CRT's normal open rejects directories.
    """
    parent_str = os.path.dirname(os.path.abspath(os.fspath(path))) or "."
    if sys.platform == "win32":
        descriptor = _open_windows_directory_for_flush(Path(parent_str))
    else:
        descriptor = os.open(parent_str, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        strict_fsync(descriptor)
    finally:
        os.close(descriptor)


def _open_windows_directory_for_flush(parent: Path) -> int:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_directory = kernel.CreateFileW
    open_directory.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_directory.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    # GENERIC_WRITE for FlushFileBuffers, share read/write/delete, OPEN_EXISTING,
    # FILE_FLAG_BACKUP_SEMANTICS for directories. The CRT's _commit calls FlushFileBuffers.
    handle = open_directory(str(parent.absolute()), 0x40000000, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError(0, "cannot open directory for durable Windows flush", str(parent),
                      ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_NOINHERIT)
    except BaseException:  # noqa: BLE001 - handle ownership only transfers on success
        close_handle(handle)
        raise


def _windows_move_write_through(
        source: str | os.PathLike, destination: str | os.PathLike, *, replace: bool) -> None:
    """Move one Windows path atomically and wait for the rename metadata to reach storage.

    ``os.replace`` is atomic on Windows but exposes no write-through flag. Paid-work claims need the
    stronger Win32 ``MOVEFILE_WRITE_THROUGH`` contract: returning before the destination name is
    durable can lose an acknowledged claim after power failure and authorize a duplicate paid call.
    """
    import ctypes

    move_file_ex = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    move_file_ex.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong]
    move_file_ex.restype = ctypes.c_int
    flags = 0x00000008  # MOVEFILE_WRITE_THROUGH
    if replace:
        flags |= 0x00000001  # MOVEFILE_REPLACE_EXISTING
    src = os.path.abspath(os.fspath(source))
    dst = os.path.abspath(os.fspath(destination))
    if not move_file_ex(src, dst, flags):
        code = ctypes.get_last_error()
        raise OSError(0, "durable Windows rename failed", dst, code)


# The errnos that mean "this filesystem/kernel does not implement RENAME_NOREPLACE", as opposed to
# "this rename failed". EINVAL is Linux's answer to an unrecognised flag and is what `fuse.geesefs`
# returns here (measured 2026-08-13); ENOSYS/EOPNOTSUPP are what a filesystem returns when it does
# not implement `renameat2` at all. Deliberately NOT EPERM — that is a real permission answer and
# treating it as "unsupported" would silently downgrade a rename the kernel meant to refuse.
_RENAME_FLAG_UNSUPPORTED = frozenset({errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP})


def durable_no_replace_rename(source, destination, *, label: str,
                              unique_destination: bool = False,
                              cross_directory: bool = False) -> None:
    """Rename one SIBLING path to a name that must not already exist, durably (doc 25 SC-05).

    Both callers — the reset route archiving a replaced event log, and the deletion service moving a
    run into quarantine — need the same three properties, and each had written the same ~45 lines of
    ctypes to get them:

    * **No replace.** A plain ``os.rename`` silently REPLACES a raced destination. For an archive name
      or a quarantine directory that means destroying whatever a concurrent operation just put there,
      which is the one outcome neither caller can recover from. `lexists` is a courtesy check that
      gives a clean error; the kernel flag is the actual guarantee, because between the check and the
      rename another worker can win.
    * **Durability before the receipt advances.** `strict_fsync_parent` makes both the new name and
      the source-name removal survive a crash, so a receipt that says "moved" is never ahead of the
      filesystem.
    * **Loud refusal where the primitive is missing.** An old kernel without ``renameat2``, or a
      platform that is neither Linux, macOS nor Windows, raises `ENOTSUP` rather than falling back to
      a replacing rename — silently downgrading the guarantee is worse than failing the operation.

    `label` names the operation in the error ("replay archive", "deletion quarantine"): the two
    callers' messages were the ONLY thing that differed between the copies.

    `unique_destination` — WHERE THE FILESYSTEM CANNOT PROVIDE THE FLAG AT ALL, and why this is a
    per-caller answer rather than a global fallback.

    MEASURED 2026-08-13 on this box: every LoopLab run lives under a `fuse.geesefs` mount, and there
    `renameat2(..., RENAME_NOREPLACE)` returns EINVAL while the SAME rename with `flags=0` succeeds.
    FUSE does not implement the flag; the kernel refuses the call, not the operation. Failing closed
    then does not protect anything — it makes the operation IMPOSSIBLE. Run deletion had therefore
    never once worked on this deployment: every attempt stalled at `phase: quarantining` with
    `[Errno 22]`, the operator saw "the deletion did not complete", and 9.6 GB of runs they had asked
    to remove were still on disk.

    The fallback is legitimate ONLY when the destination name cannot be produced by anyone else, and
    the two callers genuinely differ:

    * The deletion quarantine is `.looplab-delete-quarantine-<64-hex run key>.<operation UUIDv4>`.
      No other operation can construct that name; the only writer that can is another attempt at the
      SAME operation id, for which arriving at the same destination is the idempotent outcome the
      receipt machinery already expects. -> `unique_destination=True`.
    * The replay archive is `<name>.reset-<millisecond stamp>`, chosen by a probe-then-use loop over
      `lexists`. That is EXACTLY the TOCTOU the kernel flag closes, and two resets inside one
      millisecond (or a clock that steps back) really can collide. -> keeps failing closed.

    So the degradation is narrow, stated, and only reached after the kernel says the primitive is
    unavailable — never as a first choice, and never on a `destination already exists` answer, which
    remains a hard refusal. This is the same inversion `exchange_paths_if_supported` documents in the
    other direction: what a missing primitive costs depends on what the caller needed it FOR.

    `cross_directory` — an OPT-IN, because the sibling rule is not a tidiness convention. Two things
    hang off it: the destination's parent must already exist (a sibling's always does), and ONE
    `strict_fsync_parent` publishes both the new name and the old name's removal, which is the whole
    durability claim above. A cross-directory move needs the caller to have created the destination
    parent and needs BOTH parents fsynced, so it is a different contract and says so at the call site
    rather than being inferred from the paths. Its one caller is
    `deletion_service._absorb_quarantine_residue`, which finishes an interrupted directory move by
    carrying a file the rename left behind into the SAME operation's quarantine — the source's parent
    is the fenced run, the destination's is inside the quarantine, and they are never siblings.
    Neither of the original two callers may pass it: their invariants ARE the sibling rule (a replay
    archive stays in the run directory; the quarantine stays beside the run), and both keep their own
    check in their own wrapper so the message an operator reads names their domain.
    """
    source = Path(source)
    destination = Path(destination)
    if source.parent != destination.parent and not cross_directory:
        raise ValueError(f"{label} must be a sibling of its source")
    if os.path.lexists(destination):
        raise FileExistsError(errno.EEXIST, f"{label} destination already exists", str(destination))
    if os.name == "nt":
        _windows_move_write_through(source, destination, replace=False)
        return

    import ctypes
    import sys

    old_name = os.fsencode(os.path.abspath(source))
    new_name = os.fsencode(os.path.abspath(destination))
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux"):
        rename_exclusive = getattr(libc, "renameat2", None)
        if rename_exclusive is None:
            raise OSError(
                errno.ENOTSUP, "atomic no-replace rename is unavailable", str(destination))
        rename_exclusive.argtypes = [
            ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename_exclusive.restype = ctypes.c_int
        result = rename_exclusive(-100, old_name, -100, new_name, 1)  # AT_FDCWD, RENAME_NOREPLACE
    elif sys.platform == "darwin":
        rename_exclusive = getattr(libc, "renamex_np", None)
        if rename_exclusive is None:
            raise OSError(
                errno.ENOTSUP, "atomic no-replace rename is unavailable", str(destination))
        rename_exclusive.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename_exclusive.restype = ctypes.c_int
        result = rename_exclusive(old_name, new_name, 0x00000004)  # RENAME_EXCL
    else:
        raise OSError(
            errno.ENOTSUP, "atomic no-replace rename is unavailable", str(destination))
    if result != 0:
        code = ctypes.get_errno() or errno.EIO
        # "The kernel refused the FLAG" and "the kernel refused the RENAME" are different answers and
        # only the first is eligible for the fallback: EINVAL is what Linux returns for an
        # unrecognised flag, ENOSYS/EOPNOTSUPP what a filesystem returns when it does not implement
        # `renameat2`. Everything else (EXDEV, ENOTEMPTY, EACCES, EBUSY…) is a real failure of THIS
        # rename and must keep raising.
        if not (unique_destination and code in _RENAME_FLAG_UNSUPPORTED):
            raise OSError(code, f"durable no-replace {label} rename failed", str(destination))
        # Re-check immediately before, so a destination that appeared while we were asking the kernel
        # about flags is still refused rather than replaced.
        if os.path.lexists(destination):
            raise FileExistsError(errno.EEXIST, f"{label} destination already exists",
                                  str(destination))
        os.rename(source, destination)
    strict_fsync_parent(destination)
    if cross_directory and source.parent != destination.parent:
        # The sibling contract's single fsync publishes the new name AND the removal of the old one,
        # because they are entries in the SAME directory. Across two directories that is one half of
        # the durability claim: a crash here could leave the entry visible under both names.
        strict_fsync_parent(source)


def exchange_paths_if_supported(first: str | os.PathLike, second: str | os.PathLike) -> bool:
    """ATOMICALLY swap two names on one filesystem, or report that this one cannot (doc 25 SC-05).

    The third rename shape this module owns, beside `durable_no_replace_rename` (never replace) and
    `_strict_replace` (always replace). Swapping is what a caller needs when BOTH names must stay
    occupied throughout — publishing a rebuilt directory over the one currently being served, where
    the obvious alternative (remove the old, then move the new in) has an instant in which the only
    copy of a working artifact has already been destroyed. Directories are the point: `os.replace`
    swaps files but refuses a non-empty directory with ENOTEMPTY.

    **This one DEGRADES where its neighbours fail closed, and the inversion is deliberate.** For a
    quarantine move or a paid-work claim, an unavailable primitive means the GUARANTEE is gone, so
    the operation must stop — silently downgrading to a replacing rename is worse than failing.
    Here the missing primitive costs only ATOMICITY, never the guarantee: a caller that reads False
    falls back to an ordered retire -> publish -> delete sequence that is recoverable at every point,
    just not instantaneous. Raising would deny a caller a publish it can still perform correctly. So
    the answer is a bool the caller MUST read, not an exception it must catch, and `_if_supported`
    is in the name so no call site can be unsure which of the two contracts it is on. Do not "make
    this consistent" with `durable_no_replace_rename`: they answer different questions.

    Every unavailable-primitive reason is False, and they are not exotic. Linux `renameat2` flags are
    rejected with EINVAL by any filesystem that does not implement `rename2` — a JupyterHub geesefs/S3
    home is one, measured, which is precisely where an ordered fallback earns its keep — old kernels
    lack the syscall, Windows has no equivalent, and a name that does not exist yet is a create, not
    a swap. `renamex_np(RENAME_SWAP)` is the Darwin spelling.

    Durability is the CALLER's here, unlike `durable_no_replace_rename`'s bundled
    `strict_fsync_parent`, because the two contracts attract callers with opposite sync policies —
    see `best_effort_fsync_parent` for the tier a derived artifact wants.
    """
    if os.name == "nt":
        return False

    import ctypes
    import sys

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        old_name = os.fsencode(os.path.abspath(first))
        new_name = os.fsencode(os.path.abspath(second))
        if sys.platform.startswith("linux"):
            rename_exchange = getattr(libc, "renameat2", None)
            if rename_exchange is None:
                return False
            rename_exchange.argtypes = [
                ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            rename_exchange.restype = ctypes.c_int
            result = rename_exchange(-100, old_name, -100, new_name, 2)  # AT_FDCWD, RENAME_EXCHANGE
        elif sys.platform == "darwin":
            rename_exchange = getattr(libc, "renamex_np", None)
            if rename_exchange is None:
                return False
            rename_exchange.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            rename_exchange.restype = ctypes.c_int
            result = rename_exchange(old_name, new_name, 0x00000002)  # RENAME_SWAP
        else:
            return False
    except (OSError, AttributeError, ValueError):
        return False
    return result == 0


def strict_replace(source: str | os.PathLike, destination: str | os.PathLike) -> None:
    """Atomically replace ``destination`` using the platform's strict publication primitive.

    This is the public package boundary for callers that already staged and synced their payload.
    It deliberately does not fsync either file or parent directory; higher-level transaction code
    owns that ordering.  Windows still requests write-through publication, matching the atomic
    writers in this module.
    """
    if os.name == "nt":
        _windows_move_write_through(source, destination, replace=True)
    else:
        os.replace(source, destination)


# Backward-compatible private seam for existing in-module monkeypatches/tests. New cross-package
# callers use ``strict_replace`` so atomicio can expose the operation without exporting an
# underscore-private implementation detail.
_strict_replace = strict_replace


_WINDOWS_STAGING_DIR_ABANDONED_S = 3600


def _sweep_abandoned_staging_dirs(directory: Path) -> None:
    """Reclaim empty staging directories left by an interrupted Windows publisher."""
    prefix = f".{directory.name}.".casefold()
    cutoff = time.time() - _WINDOWS_STAGING_DIR_ABANDONED_S
    try:
        with os.scandir(directory.parent) as siblings:
            for entry in siblings:
                name = entry.name.casefold()
                if not name.startswith(prefix) or not name.endswith(".tmp"):
                    continue
                suffix = name[len(prefix):-4]
                # tempfile.mkdtemp chooses eight lowercase letters, digits or underscores.
                if len(suffix) != 8 or not all(c in "abcdefghijklmnopqrstuvwxyz0123456789_"
                                              for c in suffix):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if (stat.S_ISDIR(info.st_mode)
                            and not (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
                            and info.st_mtime < cutoff):
                        os.rmdir(entry.path)  # kernel refuses a nonempty directory
                except OSError:
                    continue
    except OSError:
        pass  # cleanup is opportunistic, including when directory listing is denied


def _strict_publish_directory(directory: Path) -> None:
    """Create one missing directory with a durably published name."""
    if os.name != "nt":
        directory.mkdir(exist_ok=True)
        strict_fsync_parent(directory)
        return

    # Move our own staged name write-through. If another creator wins, flush the shared parent
    # before accepting its directory. A permission or flush error leaves publication unconfirmed.
    _sweep_abandoned_staging_dirs(directory)
    temporary = Path(tempfile.mkdtemp(
        dir=str(directory.parent), prefix=f".{directory.name}.", suffix=".tmp"))
    moved = False
    try:
        _windows_move_write_through(temporary, directory, replace=False)
        moved = True
    except FileExistsError:
        if not directory.is_dir():
            raise
        strict_fsync_parent(directory)
    finally:
        if not moved:
            try:
                os.rmdir(temporary)
            except OSError:
                pass


def best_effort_fsync(fileno: int) -> None:
    """fsync that DEGRADES where it isn't supported OR where it BLOCKS. On an object-store FUSE mount
    (geesefs/s3fs/goofys — common on JupyterHub data volumes) fsync can raise OSError (EINVAL/ENOTSUP/
    EIO), OR — the trap — BLOCK indefinitely on a stalled S3 round-trip. A blocking fsync is
    uninterruptible in the kernel, so catching OSError can't save us: it would wedge the whole engine
    mid-append (observed: `events.jsonl` on a geesefs run dir hanging the append, and the test suite
    hanging in exactly this call). So we run fsync on a daemon thread and abandon it after
    `_FSYNC_TIMEOUT`; the bytes already reached the OS buffer via flush() and durability degrades
    gracefully on read (`iter_jsonl` tolerates a torn final line), so a stuck sync must never block the
    writer. The FIRST timeout latches fsync OFF process-wide — a stalled mount won't recover mid-run,
    and this stops us leaking one blocked thread per subsequent append."""
    global _FSYNC_DISABLED
    if _FSYNC_DISABLED:
        return
    done = threading.Event()

    def _sync() -> None:
        try:
            os.fsync(fileno)
        except OSError:
            pass   # unsupported/failed on this FS — bytes still reached the OS buffer
        finally:
            done.set()

    threading.Thread(target=_sync, daemon=True).start()
    if not done.wait(_FSYNC_TIMEOUT):
        _FSYNC_DISABLED = True   # fsync is BLOCKING (stalled FUSE/S3) — stop trying for this process


def best_effort_fsync_parent(path: str | os.PathLike) -> None:
    """Publish a change to *path*'s NAME, degrading where the sync cannot be confirmed.

    The best-effort tier of `strict_fsync_parent`, and the same convention: pass the path whose
    directory ENTRY changed (a rename's destination, a fresh directory), and the directory containing
    that name is what gets synced.

    Which tier a caller belongs to is decided by what an unconfirmed sync could cost. Strict is
    fail-closed because a paid-work claim that is not durably visible can authorize a duplicate paid
    call — an irreversible external side effect. A DERIVED artifact (a rebuilt UI bundle, a snapshot)
    has no such consequence, and `best_effort_fsync` records why the sync must be allowed to fail or
    block at all: on an object-store FUSE mount it can raise, or hang uninterruptibly in the kernel.
    Refusing to publish a good artifact because geesefs would not confirm a directory sync fails the
    operation for a durability level it never needed — which for `serve/uibuild.py` would recreate
    the "no servable UI" outcome its staged publish exists to remove.

    Windows exposes no portable directory-handle fsync; there, `_windows_move_write_through` is what
    orders a rename, so this is a no-op rather than a silent partial guarantee.
    """
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        descriptor = os.open(Path(path).parent, flags)
    except OSError:
        return   # an unopenable parent is the caller's problem to notice, not a durability failure
    try:
        best_effort_fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_bytes(path: str | os.PathLike, data: bytes, *, mode: int | None = None) -> None:
    """Write `data` to `path` through a temp file and a rename — which REPLACES whatever entry
    `path` names (a symlink, a hard link to another file) instead of writing through it. That is also
    why every engine write into a directory a candidate can write goes through here (critic
    2026-09-26, driven: a report written with `write_text` through a planted
    `mlebench_report.json -> ../../events.jsonl` truncated the run's event log).

    `mode` sets the published file's permission bits; `None` keeps mkstemp's `0o600`, right for the
    engine's own state and wrong for a file a sandboxed child (another uid, on the Docker tier) must
    read."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # UNIQUE temp name (not a fixed `<name>.tmp`): the engine subprocess and the UI server both write
    # into the same run dir, so a shared temp path lets one writer truncate another's in-flight temp —
    # a window that's tiny on local disk but wide on a slow-rename S3/FUSE mount. mkstemp in the
    # destination dir gives each writer its own temp (and 0600) and keeps the rename on one filesystem.
    fd, tmpname = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    raw_fd: int | None = fd
    identity = None
    try:
        stream = os.fdopen(fd, "wb")
        raw_fd = None
        with stream as f:
            identity = same_file_entry(os.fstat(f.fileno()))
            if mode is not None:
                if hasattr(os, "fchmod"):
                    os.fchmod(f.fileno(), mode)
                else:
                    os.chmod(tmpname, mode)
            f.write(data)
            payload_size = f.tell()
            f.flush()
            best_effort_fsync(f.fileno())
        staged = os.lstat(tmpname)
        if (not stat.S_ISREG(staged.st_mode) or is_reparse(staged)
                or same_file_entry(staged) != identity or staged.st_size != payload_size):
            raise OSError(errno.EIO, "atomic write staging file was replaced or truncated", tmpname)
        os.replace(tmpname, p)  # atomic on Win + POSIX local FS; best-effort on FUSE
        # PUBLISH THE NAME, not only the bytes. The `fsync` above puts the temp file's CONTENT on
        # stable storage; the rename that gives it the destination's name lives in the parent
        # DIRECTORY, and until that directory is synced a crash can leave the name pointing at the
        # old inode — or at nothing — with the good bytes on disk under a temp name nobody will ever
        # look for. That is the whole failure `atomic_write_bytes` exists to prevent, and this tier
        # did the expensive half and skipped the cheap one.
        #
        # BEST-EFFORT, deliberately: this tier's callers write DERIVED artifacts (snapshots, rebuilt
        # bundles, caches) where an unconfirmed sync must not fail the operation — the reasoning is
        # in `best_effort_fsync_parent`, and `best_effort_fsync`'s own watchdog already gives up
        # process-wide once a directory sync BLOCKS, which is the geesefs/S3 case. A caller that
        # cannot tolerate an unconfirmed publish belongs in `strict_atomic_write_bytes`.
        best_effort_fsync_parent(p)
    except BaseException:
        try:
            if raw_fd is not None:
                os.close(raw_fd)
        except OSError:
            pass
        try:
            if os.name == "nt" and mode is not None:
                staged = os.lstat(tmpname)
                if (raw_fd is None and stat.S_ISREG(staged.st_mode)
                        and not is_reparse(staged) and same_file_entry(staged) == identity
                        and staged.st_nlink == 1):
                    os.chmod(tmpname, stat.S_IWRITE)
            os.unlink(tmpname)
        except OSError:
            pass
        raise


def atomic_write_text(path: str | os.PathLike, text: str, *, mode: int | None = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def _ensure_strict_parent(parent: Path) -> None:
    """Create and durably publish every missing directory in *parent*'s path."""
    missing: list[Path] = []
    cursor = parent
    while not cursor.exists():
        missing.append(cursor)
        ancestor = cursor.parent
        if ancestor == cursor:
            break
        cursor = ancestor

    if os.name == "nt" and cursor.name:
        # A retry may find the winner's directory already present, before the abandoned sibling
        # ages out. Check again on subsequent writes even when there is no directory left to create.
        _sweep_abandoned_staging_dirs(cursor)
    # Publish top-down, confirming each new directory before creating entries in it.
    for directory in reversed(missing):
        _strict_publish_directory(directory)


def strict_atomic_write_bytes(path: str | os.PathLike, data: bytes) -> None:
    """Atomically replace *path* only after confirming durable publication.

    Unlike :func:`atomic_write_bytes`, this helper is deliberately fail-closed.  It is intended for
    paid-work claims and other records whose visibility must survive a crash before an external side
    effect starts.  Both the temporary file contents and, after ``os.replace``, the destination's
    parent directory entry must receive a successful strict sync receipt.  Any newly-created parent
    directories are also durably published before the temporary file is opened.

    **An exception means INDETERMINATE, not "not written."**  A failure before the replace leaves the
    old destination intact, but a `strict_fsync_parent` failure AFTER it raises while the destination
    already holds the NEW bytes — so a caller cannot tell "not published" from "published but
    unconfirmed".  A writer that aborts on exception and believes nothing was recorded can therefore
    leave a visible record it will never reconcile.  Callers that own a paid-work claim need a
    recovery probe (re-read the destination) rather than a bare rollback.
    """
    # REVIEW(2026-07-16, revised 2026-08-03 for doc 25 CO-12): the indeterminate-postcondition gap
    # this comment opened with is now stated in the docstring above, where a caller will actually
    # read it. Its second point claimed this helper had no production callers, and that has not been
    # true for some time: `strict_atomic_write_text`/`_bytes` are on the reset, deletion, report,
    # trace-clear, assistant and control write paths (ten modules across `core/`, `search/` and
    # `serve/`). A durability helper describing itself as unused misleads exactly the reviewer the
    # note was written for, so that point is dropped rather than corrected in place.
    p = Path(path)
    _ensure_strict_parent(p.parent)
    fd, tmpname = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    raw_fd: int | None = fd
    try:
        stream = os.fdopen(fd, "wb")
        raw_fd = None  # stream owns the descriptor now; never close a possibly-reused fd number.
        with stream as f:
            identity = same_file_entry(os.fstat(f.fileno()))
            f.write(data)
            payload_size = f.tell()
            f.flush()
            strict_fsync(f.fileno())
        staged = os.lstat(tmpname)
        if (not stat.S_ISREG(staged.st_mode) or is_reparse(staged)
                or same_file_entry(staged) != identity or staged.st_size != payload_size):
            raise OSError(errno.EIO, "atomic write staging file was replaced or truncated", tmpname)
        _strict_replace(tmpname, p)
        strict_fsync_parent(p)
    except BaseException:
        # Once fdopen succeeds it owns the descriptor.  Only close the raw descriptor when fdopen
        # itself failed; closing the old integer later could race with another thread reusing it.
        if raw_fd is not None:
            try:
                os.close(raw_fd)
            except OSError:
                pass
        try:
            os.unlink(tmpname)
        except OSError:
            pass
        raise


def strict_atomic_write_text(path: str | os.PathLike, text: str) -> None:
    """UTF-8 text variant of :func:`strict_atomic_write_bytes`."""
    strict_atomic_write_bytes(path, text.encode("utf-8"))


def append_jsonl_bytes_locked(path: str | os.PathLike, payload: bytes) -> None:
    """Durably append one or more already-encoded JSONL records.

    The caller must hold the file's interprocess lock for the complete operation.  Keeping
    locking outside this helper lets a read/modify/rewrite transaction (for example lesson-store
    hygiene) share the same critical section.  If a previous process left a torn final record, a
    separator is inserted before the new payload so the new records remain independently readable;
    lenient readers can then ignore only the torn record instead of losing every later append.
    """
    if not payload:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    normalized = payload.rstrip(b"\r\n") + b"\n"
    with open(p, "a+b") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        needs_separator = False
        if size:
            f.seek(-1, os.SEEK_END)
            needs_separator = f.read(1) not in {b"\n", b"\r"}
        f.seek(0, os.SEEK_END)
        if needs_separator:
            f.write(b"\n")
        f.write(normalized)
        f.flush()
        best_effort_fsync(f.fileno())


def rmtree_readonly_aware(path: str | os.PathLike) -> None:
    """`shutil.rmtree`, except that a READ-ONLY entry does not stop it on Windows.

    Windows refuses to unlink a file carrying FILE_ATTRIBUTE_READONLY (`[WinError 5] Access is
    denied`), where POSIX consults only the parent directory's permissions — and the trees this
    removes carry such files BY CONSTRUCTION: the read fence hardens its own `sitecustomize.py` to
    0444 (`runtime/read_fence.py::_harden`, i.e. the read-only attribute there), and every git clone
    a repo workspace is seeded from writes its pack files read-only. Measured on the Windows CI leg
    (GitHub Actions run 35785582444, review 2026-09-22, WIN-RMTREE): every run deletion stopped at
    `purging` with a 202 that no retry could move, because `deletion_service._purge_quarantine`
    could not remove the fence file the engine itself had hardened.

    The retry is NARROW on purpose: only on Windows, only for a `PermissionError`, and only when
    the refused entry is a plain (non-link, non-reparse) entry that lacks the write bit — i.e. the
    one refusal the attribute causes. The attribute is cleared on that entry alone and the same
    operation is retried once; anything else is re-raised exactly as `shutil.rmtree` raised it, so a
    file held open by another process (the other Windows refusal) is still a failure the caller
    sees. POSIX behaviour is `shutil.rmtree` unchanged.
    """
    import shutil
    import stat as _stat
    import sys

    from looplab.core.pathsafe import is_reparse

    def _clear_readonly_and_retry(func, name, error):
        exc = error[1] if isinstance(error, tuple) else error
        # Only the two REMOVALS are retried: re-calling a failed `os.scandir`/`os.open` here would
        # hand back an iterator or a descriptor nobody closes, and neither is refused by the
        # attribute anyway.
        if (os.name != "nt" or not isinstance(exc, PermissionError)
                or func not in (os.unlink, os.remove, os.rmdir)):
            raise exc
        try:
            info = os.lstat(name)
        except OSError:
            raise exc from None
        if is_reparse(info) or info.st_mode & _stat.S_IWRITE:
            raise exc
        os.chmod(name, _stat.S_IWRITE | _stat.S_IREAD)
        func(name)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly_and_retry)
    else:
        shutil.rmtree(path, onerror=_clear_readonly_and_retry)
