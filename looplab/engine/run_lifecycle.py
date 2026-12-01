"""The run directory's LIFECYCLE FENCES: is an engine process holding this run, and is a launch in
flight — plus the config-write transaction every whole-run writer takes.

Moved DOWN out of `serve/` on 2026-09-08 (doc 25 XP-03, the
`run-lifecycle-primitives-cannot-move-down` item). These five primitives are what a run-MUTATING
agent tool needs — `tools/run_control_tools.py::RunLifecycleFns` names them one by one — and while
they lived in `serve/engine_proc.py` + `serve/run_files.py` the only way for `tools/` to reach its
own defaults was a function-local import UPWARD into `serve/`: a package cycle held open by nothing
but import timing. The injection seam (`RunLifecycleFns`) made the dependency explicit but did not
remove it, because the DEFAULT still reached up whenever nothing injected.

Historical incident details omitted.

The leading underscores came off in the move, and that is the point rather than tidiness: doc 25
XP-01's recommendation for exactly this shape is "promote the functions … into a public read-model
API (drop the underscore) so the boundary is explicit", and `tests/test_cross_package_private_seams
.py` counts a private name imported across a package boundary as debt. `serve/engine_proc.py`
re-exports each one under its historical `_`-prefixed spelling (`engine_alive as _engine_alive`, …),
so no caller and no monkeypatch site had to move; only the DECLARED boundary is public.
"""
from __future__ import annotations

import errno
import hashlib
import os
import stat
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator, Optional

from looplab.core.atomicio import same_file_entry, same_file_kind
from looplab.core.pathsafe import is_reparse
from looplab.core.run_deletion import assert_run_deletion_write_allowed
from looplab.core.run_relocation import assert_run_relocation_write_allowed
from looplab.core.run_reset import assert_run_reset_write_allowed
from looplab.events.eventstore import (EventStoreLockError, InterprocessLockContended,
                                       interprocess_lock)


# --------------------------------------------------------------------------- engine.lock liveness
def engine_liveness(rd: Path) -> Optional[bool]:
    """True when held, False when definitively free/absent, None when the probe is inconclusive."""
    lock = rd / "engine.lock"
    try:
        run_entry = rd.lstat()
    except FileNotFoundError:
        return False  # required for a not-yet-materialized, validated new-start path
    except OSError:
        return None
    if is_reparse(run_entry) or not stat.S_ISDIR(run_entry.st_mode):
        return None
    try:
        canonical_run = rd.resolve(strict=True)
    except (FileNotFoundError, OSError):
        return None

    def _run_dir_unchanged() -> bool:
        try:
            current = rd.lstat()
            return bool(
                stat.S_ISDIR(current.st_mode)
                and not is_reparse(current)
                and same_file_kind(current) == same_file_kind(run_entry)
                and rd.resolve(strict=True) == canonical_run
            )
        except (FileNotFoundError, OSError):
            return False

    try:
        # ``Path.exists`` follows links, so checking it first misclassified a dangling
        # ``engine.lock`` symlink as authoritative absence.  Inspect the directory entry itself:
        # any link/reparse/special inode is untrusted ownership evidence, never permission to
        # mutate the run or launch another writer.
        entry = lock.lstat()
    except FileNotFoundError:
        # Revalidate the directory identity before authorizing a no-lock verdict; it may have been
        # swapped to a symlink/reparse point between the directory and lock metadata probes.
        return False if _run_dir_unchanged() else None
    except OSError:
        return None
    try:
        if is_reparse(entry) or not stat.S_ISREG(entry.st_mode):
            return None
        if lock.resolve(strict=True).parent != canonical_run:
            return None
    except FileNotFoundError:
        # The lock entry changed or became dangling after lstat. It was observed, so this is not
        # proof of absence.
        return None
    except OSError:
        return None
    fd = None
    try:
        # Open an existing inode only and refuse a link swap on platforms with O_NOFOLLOW.  The
        # fstat identity check closes the regular-file replacement race on the remaining platforms.
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock, flags)
        opened = os.fstat(fd)
        if (same_file_entry(entry) != same_file_entry(opened)
                or not stat.S_ISREG(opened.st_mode)):
            os.close(fd)
            fd = None
            return None
        f = os.fdopen(fd, "r+b", buffering=0)
        fd = None
    except FileNotFoundError:
        # Unlike a clean initial lstat miss, disappearance after an observed entry is a race.
        return None
    except OSError:
        if fd is not None:
            os.close(fd)
        return None

    def _lock_entry_unchanged() -> bool:
        try:
            current = lock.lstat()
            return bool(
                stat.S_ISREG(current.st_mode)
                and not is_reparse(current)
                and same_file_kind(current) == same_file_kind(entry) == same_file_kind(opened)
                and lock.resolve(strict=True).parent == canonical_run
            )
        except (FileNotFoundError, OSError):
            return False

    def _ownership_paths_unchanged() -> bool:
        return _run_dir_unchanged() and _lock_entry_unchanged()

    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    return True if _ownership_paths_unchanged() else None
                return None
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            return False if _ownership_paths_unchanged() else None
        import fcntl
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True if _ownership_paths_unchanged() else None
        except OSError:
            return None
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return False if _ownership_paths_unchanged() else None
    except OSError:
        return None
    finally:
        f.close()


@contextmanager
def offline_run(run_dir: Path, *, hold: bool) -> Iterator[Optional[str]]:
    """Fence one run for a backfill pass: yield None to proceed, or the reason to skip it.

    With ``hold`` (an ``--apply`` pass) the run's `engine.lock` is HELD while the block runs, so no
    engine can start until the last append is on disk — an engine starts by taking that lock without
    waiting (`cli/__init__.py::_engine_singleton`), and `repair-log` holds it the same way for its
    rewrite. A dry run writes nothing, so it only asks.

    THE VERDICT IS THE ENGINE'S OWN RULE, `engine/run_lifecycle.py::engine_liveness`, not a copy
    (review 2026-09-22, EVT-14). This module used to carry one, `_lock_is_live`, and it had drifted:
    it asked `Path.exists`, which follows links, so a dangling `engine.lock` symlink read as "no
    engine here" and the pass wrote. The shared rule answers a link or special inode as
    INCONCLUSIVE, and an append-only writer refuses on inconclusive: the cost of a false "live" is
    that the operator runs the command again, the cost of a false "idle" is a second writer of
    FOLDED events into a log the engine owns (invariant #1). The copy's one hard-won lesson is kept
    because the shared rule already embodies it: `engine.lock` is an EMPTY file holding an flock,
    not a pid file, so only contending for the lock answers the question — a first version parsed
    it for a pid, failed on every zero-byte file and, failing closed, reported all eight runs as
    live. And the shared rule contends with the ENGINE's primitive on each platform — `msvcrt` on
    Windows, where the copy's `import fcntl` had refused every run (WIN-BACKFILL, the Windows CI leg).

    AND THE VERDICT IS HELD, NOT JUST TAKEN. The copy contended for the lock and released it at
    once — right for a probe, which "must never itself become the thing that blocks an engine from
    starting", and wrong for a WRITER: the pass then planned and appended with nothing held, so an
    engine that started in that window (a `resume`, the UI's auto-reopen of a finished run) shared
    the log with it. The lock is now taken non-blocking right after the verdict — a contended take
    is an engine that started in between — and released only when the block exits.
    """
    liveness = engine_liveness(run_dir)
    if liveness is True:
        yield "a live engine holds this run"
        return
    if liveness is None:
        yield ("its engine.lock could not be verified (a link, a special file, or a probe that "
               "failed), which is treated as a live engine")
        return
    if not hold:
        yield None
        return
    with ExitStack() as fence:
        # Only the TAKE is guarded here. The block's own exceptions must propagate through the
        # `yield` untouched — catching them would make this generator yield twice.
        try:
            fence.enter_context(
                interprocess_lock(run_dir / "engine.lock", required=True, blocking=False))
        except InterprocessLockContended:
            refusal: Optional[str] = "a live engine holds this run (it started after the check)"
        except EventStoreLockError as exc:
            refusal = (f"engine.lock cannot be held here ({exc}), so an engine starting mid-pass "
                       "could not be fenced")
        else:
            refusal = None
        yield refusal

def engine_alive(rd: Path) -> bool:
    """Conservative boolean compatibility API: only a proven-free lock is treated as stopped."""
    return engine_liveness(rd) is not False


# ------------------------------------------------------------- the per-run lifecycle transaction
# Resume, reset, and delete are one lifecycle transaction per run.  engine.lock fences a RUNNING
# engine, but it does not cover the claim -> Popen -> child-lock startup gap.  Pair a process-local
# RLock with a sibling interprocess lock whose inode survives deletion of the run directory; this
# prevents another server worker from archiving/removing a run after a durable launch claim but
# before its child owns engine.lock.
_run_lifecycle_locks_guard = threading.Lock()
_run_lifecycle_locks: dict[str, threading.RLock] = {}


def run_lifecycle_key(rd: Path) -> str:
    return os.path.normcase(str(rd.resolve()))


def run_lifecycle_lock_path(rd: Path) -> Path:
    digest = hashlib.sha256(run_lifecycle_key(rd).encode("utf-8")).hexdigest()[:24]
    return rd.resolve().parent / f".looplab-lifecycle-{digest}.lock"


@contextmanager
def run_lifecycle_lock(rd: Path):
    """Cross-thread/process fence for resume-claim, reset, and delete of one run."""
    # DELIBERATELY function-local, even though this module imports the same name at module scope for
    # `run_config_write_lock` below: the lock backend is a monkeypatch SEAM
    # (`tests/test_review_fixes.py::test_lifecycle_lock_is_required_and_reports_503` replaces
    # `eventstore.interprocess_lock` to prove an unavailable backend becomes a 503), and a
    # module-level binding here would freeze the original at import time and make that patch inert.
    from looplab.events.eventstore import interprocess_lock

    key = run_lifecycle_key(rd)
    with _run_lifecycle_locks_guard:
        local = _run_lifecycle_locks.setdefault(key, threading.RLock())
    # REQUIRED, not best-effort. Without it, `interprocess_lock` swallows an unsupported lock backend
    # and this degrades to the in-process RLock alone — so two server processes (or two startup
    # reconcilers) could claim and spawn the SAME resume, and race event appends before engine.lock
    # exists to catch them. reset/delete are pure check-then-act around `fresh_resume_launch_pending`,
    # so they have no CAS to fall back on. Callers map the resulting EventStoreLockError to a 503; the
    # same fail-closed contract `_put_run_config_locked` already uses for run config.
    with local, interprocess_lock(run_lifecycle_lock_path(rd), required=True):
        yield


def sweep_stale_lifecycle_locks(root: Path, *, max_age_s: float = 3600.0) -> int:
    """Best-effort startup GC of orphaned per-run lifecycle lock files (F22). These live in the runs
    root and are deliberately never deleted inline (their inode is the fence during a run's own delete),
    so a long-lived server slowly accumulates one `.looplab-lifecycle-*.lock` dot-file per run ever
    resumed/reset/deleted. Remove one ONLY when it is (a) OLD — untouched for `max_age_s`, while a real
    lifecycle op touches its lock within seconds.

    POSIX is a deliberate NO-OP (see the loop): there is no way to remove a `flock` pathname without
    risking two lock domains over one run, and the accumulation it would clean is bounded by run count.
    Windows can unlink safely because the OS refuses to remove a file that is open/locked, which is
    exactly the check this GC needs. Skips silently on any error. Returns the count removed."""
    import time
    try:
        candidates = list(root.glob(".looplab-lifecycle-*.lock"))
    except OSError:
        return 0
    now = time.time()
    removed = 0
    for lp in candidates:
        try:
            if now - lp.stat().st_mtime < max_age_s:
                continue                       # recently touched → an op may be using it; leave it
        except OSError:
            continue
        if os.name == "nt":
            try:                               # Windows refuses to unlink an open/locked file → skip
                lp.unlink()
                removed += 1
            except OSError:
                pass
            continue
        # POSIX: DO NOT UNLINK. `flock` is per-INODE, and holding the lock while unlinking is not
        # enough — a lifecycle op already blocked in `flock(LOCK_EX)` on this inode can still be
        # waiting (`flock` gives no FIFO fairness, so the sweeper's LOCK_NB can win the race the
        # instant a holder releases). It then acquires the now-unlinked inode, while the very next
        # `run_lifecycle_lock` caller's `open(lp, "a+")` creates a FRESH inode and locks that: two
        # live lock domains over one run, i.e. reset/delete/resume-claim running concurrently with the
        # single fence they rely on. The `max_age_s` filter does not help — it excludes recently
        # TOUCHED files, not waiters. The leak this was cleaning is one empty dot-file per run ever
        # resumed/reset/deleted (bounded by run count); the split-brain is unbounded corruption.
        continue
    return removed


# ------------------------------------------------------------------- launch-pending predicates
# P1-1 recoverable-intent reconciler grace: wait this long after a durable resume_requested before
# re-spawning it, so the ORIGINAL detached spawn has time to acquire the lock + append resume_served.
# Only a resume that stays unserved past this window is treated as a died-on-startup zombie.
RESUME_RECONCILE_GRACE_S = 30.0


def within_resume_grace(ts: float, now: float) -> bool:
    """A wall-clock lease is fresh only when its age is non-negative and below the grace."""
    elapsed = now - float(ts or 0.0)
    return 0.0 <= elapsed < RESUME_RECONCILE_GRACE_S


def launch_claim_is_fresh(state, now: float) -> bool:
    """Whether a detached CLI launch is already in flight for this unserved intent."""
    return (state.last_resume_launch_seq > state.last_resume_served_seq
            and within_resume_grace(state.last_resume_launch_ts, now))


def fresh_resume_launch_pending(rd: Path, *, now: Optional[float] = None) -> bool:
    """Whether reset/delete must fence a newly accepted resume before child engine.lock ownership.

    Callers hold ``run_lifecycle_lock`` around this check and their mutation. The request grace
    covers append -> claim; the claim grace covers claim -> Popen -> child lock. An abandoned old
    request eventually expires, so a zombie run remains operator-deletable.
    """
    from looplab.events.eventstore import EventStore
    from looplab.engine.shared import engine_fold as fold  # the engine's seam

    now = time.time() if now is None else now
    try:
        store = EventStore(rd / "events.jsonl")
        if store.divergence is not None:
            return False
        state = fold(store.read_all())
    except Exception:  # noqa: BLE001 - corrupt/legacy zombies remain operator-deletable
        return False
    return bool(state.resume_pending()
                and (launch_claim_is_fresh(state, now)
                     or within_resume_grace(state.last_resume_request_ts, now)))


# THE FRESH-RUN LAUNCH MARKER IS RETIRED (review 2026-09-22, SRV1-09). `.looplab-launching` bridged
# a reset/Replay's Popen -> engine.lock gap (F9) until 208fb4bd (2026-08-01) moved Replay to the
# command service's spawn PRECLAIM (`serve/run_commands.py::RunCommandService.begin_external_spawn`,
# read back by `_recent_spawn_claim`) beside the durable reset marker. The writer went with that
# move; its four READERS did not — reset's two quiescence checks, whole-run deletion and the
# assistant's node delete each consulted a file nothing had written for seven weeks, so every one of
# them read "not launching" whatever was happening. Nothing lost the fence: all three paths also
# pass the reset marker and `durable_op.refuse_unless_quiescent` (whose `_recent_spawn_claim` rung IS
# the preclaim), and what remains is the one question "is a launch in flight?" answered from the two
# ledgers that are written — the resume claim in the log (`fresh_resume_launch_pending`) and the
# spawn preclaim.
#
# THE LAUNCH-IN-FLIGHT HANDSHAKE (review 2026-09-22, SRV1-09 remainder). Two FAMILIES of spawner
# start an engine into an existing run, and each family used to read only its own ledger:
#   * LOG-LEDGER spawners — the startup and run-list reconcilers, their after-exit waiters, the
#     command service's restart hand-off (and, until its retirement on 2026-09-23, the legacy
#     resume route) — append a
#     `resume_requested(launch_claim=True)` under `run_lifecycle_lock` and then Popen;
#   * PRECLAIM spawners — a command worker driving its intent, Replay, a fresh start — write the
#     command service's spawn lease under the run's sequencer and then Popen.
# Neither lock is held by the other family, so a command worker that found no lease and a dead
# lock would Popen while a reconciler's child was still importing, and a reconciler that found no
# fresh claim would Popen while a command worker's child was. The second `looplab resume` is not
# harmless: on a halted run it WAITS for the singleton (`cli/run_cmds.py`, up to 600 s) for as long
# as the run stays halted, so when the winner is FINALIZING the loser outlives it and then LIFTS the
# finished run back into the search — the shape that note measured (a finalize holding the lock,
# a `resume` arriving a second later, four fallback nodes run on the remaining budget). The cure
# is Dekker's, because it needs no lock the two families share: each spawner PUBLISHES its own
# flag and only then READS the other's, and backs off when it is up —
#   * a command worker writes its lease, then reads the claim off its incremental observation
#     (`serve/command_observation.py::CommandObservation.launch_claim_fresh`, asked by
#     `serve/run_commands.py::RunCommandService._spawn_under_claim`);
#   * a log-ledger spawner appends its claim, then reads the lease through its REQUIRED
#     `spawn_inflight` keyword (`serve/engine_proc.py::_claim_and_spawn_resume`).
# In every interleaving at least one of two racing spawners sees the other's flag, so at most one
# Popens; when both back off, the claim and the lease each expire on their own clocks and the
# command monitor and the reconciler retry. The destructive paths (reset, deletion, node delete,
# trace clear) read BOTH ledgers already — the lease through `refuse_unless_quiescent`, the claim
# through `fresh_resume_launch_pending` under the lifecycle lock that serializes the claimants.


# ------------------------------------------------------- the per-run config write transaction
# Moved verbatim from `serve/run_files.py` ("Shared serialization for mutable per-run snapshot
# files"), which now re-exports both names: it is the fifth `RunLifecycleFns` primitive, so leaving
# it behind in `serve/` would have kept the cycle open for the sake of one file.
_RUN_CONFIG_LOCK_STRIPES = tuple(threading.Lock() for _ in range(64))


def run_config_thread_lock(snapshot_path: Path) -> threading.Lock:
    """Bound same-process serialization without retaining a lock for every historical run."""
    identity = os.path.normcase(os.path.abspath(snapshot_path)).encode(
        "utf-8", errors="surrogatepass")
    stripe = int.from_bytes(hashlib.sha256(identity).digest()[:2], "big")
    return _RUN_CONFIG_LOCK_STRIPES[stripe % len(_RUN_CONFIG_LOCK_STRIPES)]


@contextmanager
def run_config_write_lock(
        snapshot_path: Path, *, operation_id: Optional[str] = None,
        deletion_operation_id: Optional[str] = None) -> Iterator[None]:
    """Own the config transaction and enforce every whole-run writer fence."""
    # A moved address must not even recreate its old directory to place a lock.
    assert_run_relocation_write_allowed(snapshot_path.parent)
    with (run_config_thread_lock(snapshot_path),
          interprocess_lock(Path(str(snapshot_path) + ".lock"), required=True)):
        assert_run_reset_write_allowed(snapshot_path.parent, operation_id)
        assert_run_deletion_write_allowed(snapshot_path.parent, deletion_operation_id)
        assert_run_relocation_write_allowed(snapshot_path.parent)
        yield
