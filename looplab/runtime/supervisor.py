"""Consume committed authority work outside the kernel and agent transports."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Coroutine, Iterator, Mapping
from concurrent.futures import Future
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import fcntl
import json
import logging
from math import ceil, isfinite
import os
from pathlib import Path
import sqlite3
import time

from threading import Lock, Thread, current_thread, local as ThreadLocal
from typing import TYPE_CHECKING, Protocol, TypedDict, TypeVar, Unpack

from looplab.adapters.sqlite import connect as connect_journal
from looplab.adapters.compute.local_process import LocalProcessBackend
from looplab.adapters.delivery.outbox_publisher import (
    FencedPublisher, PublicationDraft, PublicationOutbox, PublicationPhase, PublicationPreview, PublicationStatus,
)
from looplab.adapters.isolation.profiles import ProfileIsolationProvider
from looplab.blades.dispatcher import BladeDelivery, BladeDispatcher, DispatchReport
from looplab.core import leases
from looplab.core.ports import AuthorityStore, ComputeBackend, IsolationProvider, ResourceAllocator
from looplab.core.state_machine import TERMINAL_ATTEMPTS, TERMINAL_STAGES
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.managed_stage import prune_completed_stage_work

if TYPE_CHECKING:
    from looplab.bootstrap import LocalRuntime
    from looplab.core.service import KernelService
    from looplab.runtime.managed_stage import ManagedStageFiles

_LOG = logging.getLogger(__name__)
_STAGE_EFFECTS = (
    "release_stage", "cancel_stage", "update_stage_timeout", "place_stage", "launch_stage", "collect_outputs",
)
_TIMER_STATES = {d.StudyState.OPEN, d.StudyState.PAUSED, d.StudyState.DRAINING}
_LOCAL_POOL = d.PoolRef("local")
_ACTIVE_SUPERVISOR: ContextVar[RuntimeSupervisor | None] = ContextVar("active_supervisor", default=None)
_T = TypeVar("_T")


class _RuntimeOptions(TypedDict, total=False):
    state_path: str | Path
    dispatcher: BladeDispatcher | None
    publications: PublicationOutbox | None
    page_size: int
    poll_interval_s: float
    max_idle_interval_s: float | None
    pool: d.PoolRef
    utcnow: Callable[[], datetime]
    stage_evidence: Callable[[d.ExecutionObservation], d.StageEvidence] | None
    stage_files: ManagedStageFiles | None


class _OutboxAuthority(AuthorityStore, Protocol):
    """The durable consumer operations exposed by the SQL authorities."""

    def pending_outbox(
        self, access: d.AccessContext, *, expected_incarnation: str, limit: int,
    ) -> tuple[d.OutboxItem, ...]: ...

    def acknowledge_outbox(
        self, access: d.AccessContext, key: d.ActionKey, *, expected_incarnation: str,
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class SupervisorTickReport:
    """One bounded event pass. A queued sink delivery may still await remote delivery."""

    watermark: d.ProjectionWatermark
    projected_events: int = 0
    sink_events_queued: int = 0
    blade_events_queued: int = 0
    timer_dispatches: int = 0
    outbox_acknowledged: int = 0
    outbox_deferred: int = 0
    stage_observations: int = 0
    errors: tuple[str, ...] = ()


class _Journal:
    """Consumer state on the same local durable storage as the adapters."""

    def __init__(self, path: str | Path, namespace: str) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.namespace = namespace
        self._cache_lock = Lock()
        self._cache: dict[tuple[str, str], str | None] = {}
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS consumer_state (
                    namespace TEXT NOT NULL, kind TEXT NOT NULL, identity TEXT NOT NULL,
                    value TEXT NOT NULL, PRIMARY KEY (namespace, kind, identity)
                )
            """)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        # WAL + NORMAL is crash-safe for local operational consumer state and avoids per-tick fsync storms.
        with closing(connect_journal(self.path, synchronous="NORMAL")) as db, db:
            yield db

    def get(self, kind: str, identity: str = "") -> str | None:
        key = (kind, identity)
        with self._cache_lock:
            if key in self._cache:
                return self._cache[key]
        with self.connect() as db:
            row = db.execute(
                "SELECT value FROM consumer_state WHERE namespace=? AND kind=? AND identity=?",
                (self.namespace, kind, identity),
            ).fetchone()
        value = row[0] if row else None
        with self._cache_lock:
            self._cache[key] = value
        return value

    def remember(self, kind: str, identity: str, value: str) -> bool:
        key = (kind, identity)
        with self._cache_lock:
            cached = self._cache.get(key)
            if cached is not None:
                return False
        with self.connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO consumer_state VALUES (?, ?, ?, ?)",
                (self.namespace, kind, identity, value),
            ).rowcount == 1
            if inserted:
                final_val: str | None = value
            else:
                row = db.execute(
                    "SELECT value FROM consumer_state WHERE namespace=? AND kind=? AND identity=?",
                    (self.namespace, kind, identity),
                ).fetchone()
                final_val = row[0] if row else value
        with self._cache_lock:
            self._cache[key] = final_val
        return inserted

    def commit_spawn_intent(self, invocation: str) -> None:
        with self.connect() as db:
            if not db.execute(
                "UPDATE consumer_state SET value='SPAWN_INTENT' WHERE namespace=? AND kind='launch' "
                "AND identity=? AND value='PREPARING'", (self.namespace, invocation),
            ).rowcount:
                with self._cache_lock:
                    self._cache.pop(("launch", invocation), None)
                raise _unknown("Preparation no longer owns launch")
        with self._cache_lock:
            self._cache[("launch", invocation)] = "SPAWN_INTENT"

    def forget(self, kind: str, identity: str, value: str) -> None:
        with self.connect() as db:
            deleted = db.execute(
                "DELETE FROM consumer_state WHERE namespace=? AND kind=? AND identity=? AND value=?",
                (self.namespace, kind, identity, value),
            ).rowcount
        if deleted:
            with self._cache_lock:
                self._cache.pop((kind, identity), None)

    def advance(self, consumer: str, seq: int) -> None:
        key = ("cursor", consumer)
        with self._cache_lock:
            prev = self._cache.get(key)
            if prev is not None and int(prev) >= seq:
                return
        with self.connect() as db:
            db.execute("""
                INSERT INTO consumer_state VALUES (?, 'cursor', ?, ?)
                ON CONFLICT(namespace, kind, identity) DO UPDATE SET value=excluded.value
                WHERE CAST(value AS INTEGER) < CAST(excluded.value AS INTEGER)
            """, (self.namespace, consumer, str(seq)))
        with self._cache_lock:
            prev = self._cache.get(key)
            if prev is None or int(prev) < seq:
                self._cache[key] = str(seq)

    def migrate_feed_cursor(self, translate: Callable[[int], int]) -> None:
        with self.connect() as db:
            inserted = db.execute("INSERT OR IGNORE INTO consumer_state VALUES (?, 'feed', 'version', '3')",
                                  (self.namespace,))
            if inserted.rowcount:
                db.create_function("feed_position", 1, translate)
                db.execute("UPDATE consumer_state SET value = feed_position(CAST(value AS INTEGER)) "
                           "WHERE namespace = ? AND kind = 'cursor'", (self.namespace,))
        with self._cache_lock:
            self._cache.clear()


def _unknown(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.EXECUTION_UNKNOWN, message, retryable=True)


def _require_receipt(receipt: d.CommandReceipt) -> None:
    if error := receipt.error:
        raise ProtocolError(error.code, error.message, retryable=error.retryable)
    if not 200 <= receipt.http_status < 300:
        raise _unknown("Authority did not confirm the command")


class RuntimeSupervisor:
    """Run one consumer per namespace and share its journal across restarts.

    The caller supplies a trusted runtime principal. Physical actions use
    committed grants and backend custody. Interrupting the supervisor leaves
    active stages available for reconciliation by the next supervisor.
    """

    def __init__(
        self, service: KernelService, access: d.AccessContext, *, state_path: str | Path,
        dispatcher: BladeDispatcher | None = None, publications: PublicationOutbox | None = None,
        page_size: int = 100, poll_interval_s: float = 0.25,
        max_idle_interval_s: float | None = None, pool: d.PoolRef = _LOCAL_POOL,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        stage_evidence: Callable[[d.ExecutionObservation], d.StageEvidence] | None = None,
        stage_files: ManagedStageFiles | None = None,
    ) -> None:
        if type(page_size) is not int or page_size < 1:
            raise ValueError("Supervisor page size must be a positive integer")
        if not isfinite(poll_interval_s) or poll_interval_s <= 0:
            raise ValueError("Supervisor poll interval must be finite and positive")
        if max_idle_interval_s is None:
            resolved_max_idle = min(2.0, max(poll_interval_s, poll_interval_s * 8.0))
        else:
            if not isfinite(max_idle_interval_s) or max_idle_interval_s < poll_interval_s:
                raise ValueError("Supervisor max idle interval must be finite and >= poll_interval_s")
            resolved_max_idle = max_idle_interval_s
        self.service = service
        self.access = access
        self.authority: _OutboxAuthority = service.authority
        self.dispatcher = dispatcher
        self.publications = publications
        self.pool = pool
        self._journal = _Journal(state_path, access.namespace_id)
        self._page_size = page_size
        self._outbox_limit = page_size
        self._interval = poll_interval_s
        self._max_idle_interval = resolved_max_idle
        self._utcnow = utcnow
        self._evidence = stage_evidence
        self._stage_files = stage_files
        self._lifecycle = Lock()
        self._thread: Thread | None = None
        self._closing = False
        self._manual_ticks: set[Future] = set()
        self._loop: asyncio.AbstractEventLoop
        self._tick_lock: asyncio.Lock
        self._wake: asyncio.Event
        self._nudge: asyncio.Event
        self._daemon: asyncio.Task[None] | None = None
        self._blades: asyncio.Task[None] | None = None
        self._publishing: asyncio.Task[tuple[str, ...]] | None = None
        self._last_progress: dict[str, str] = {}
        self._last_progress_at: dict[str, float] = {}
        self._progress_interval_s: float = 5.0
        self._last_wal_checkpoint_at: float = time.monotonic()
        self._wal_checkpoint_interval_s: float = 600.0
        self._held_launch_shards = ThreadLocal()
        self._known_incarnation: str | None = None
        self._idle_token: object | None = None
        self._idle_verified_at: float = 0.0
        self._idle_snapshot: d.AuthoritySnapshot | None = None
        self._idle_watermark: d.ProjectionWatermark = d.ProjectionWatermark(access.namespace_id)
        self._idle_incarnation: str | None = None
        self._pub_idle_sig: tuple[tuple[int, int, int] | None, tuple[int, int, int] | None] | None = None
        self._pub_dirty: bool = True
        self._pending_stage_prune: bool = False
        self._last_prune_at: float = 0.0
        self._last_stale_report_check_at: float = 0.0
        self._stale_report_interval_s: float = 30.0
        add_listener = getattr(self.authority, "add_write_listener", None)
        if callable(add_listener):
            add_listener(self.wake)
        add_exit_listener = getattr(self.service.compute, "add_exit_listener", None)
        if callable(add_exit_listener):
            add_exit_listener(self.wake)

    @classmethod
    def from_runtime(
        cls, runtime: LocalRuntime, access: d.AccessContext, **options: Unpack[_RuntimeOptions],
    ) -> RuntimeSupervisor:
        """Attach to the existing local composition root and its adapter instances."""
        if access.namespace_id != runtime.namespace_id:
            raise ValueError("Supervisor access must bind the local runtime namespace")
        options.setdefault("state_path", runtime.state_dir / "supervisor.sqlite")
        options.setdefault("dispatcher", runtime.dispatcher)
        options.setdefault("publications", runtime.publications)
        options.setdefault("stage_files", runtime.supervisor._stage_files)
        return cls(runtime.service, access, **options)

    def _ensure_loop(self) -> None:
        """Start the supervisor loop with the lifecycle lock held."""
        if self._thread is not None and self._thread.is_alive():
            if self._closing:
                raise RuntimeError("The supervisor is stopping")
            return
        self._closing = False
        self._loop = asyncio.new_event_loop()
        self._tick_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._nudge = asyncio.Event()
        self._daemon = self._blades = self._publishing = None
        self._thread = Thread(target=self._serve, args=(self._loop,), name="looplab-supervisor", daemon=True)
        try:
            self._thread.start()
        except RuntimeError:
            self._loop.close()
            self._thread = None
            raise

    @staticmethod
    def _serve(loop: asyncio.AbstractEventLoop) -> None:
        """Own the loop and close its asynchronous resources before the thread exits."""
        try:
            loop.run_forever()
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            loop.close()

    def tick(self) -> SupervisorTickReport:
        """Run one pass and return before background blades finish."""
        return self._run_on_loop(self._tick).result()

    def _run_on_loop(self, operation: Callable[[], Coroutine[object, object, _T]]) -> Future[_T]:
        with self._lifecycle:
            if current_thread() is self._thread or _ACTIVE_SUPERVISOR.get() is self:
                raise RuntimeError("A supervisor callback cannot synchronously wait on its loop")
            self._ensure_loop()
            result = asyncio.run_coroutine_threadsafe(operation(), self._loop)
            self._manual_ticks.add(result)
        # A completed Future calls this synchronously, so register outside the lock.
        result.add_done_callback(self._forget_tick)
        return result

    def run_blade(
        self, access: d.AccessContext, study_id: str, blade_id: str, action_id: str, inputs: d.JSONMap,
    ) -> tuple[BladeDelivery, ...]:
        if access.role != "owner" or access.namespace_id != self.access.namespace_id or not access.session_id:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Manual blade execution requires the local owner")
        if self.dispatcher is None or not action_id.strip() or len(action_id) > 256:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Manual blade execution requires an action ID")
        snapshot = self._snapshot(study_id)
        if not snapshot.studies or snapshot.reconciliation_required:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "The selected study is unavailable")
        study = snapshot.studies[0]
        revision = next(row for row in snapshot.revisions if row.protocol_rev == study.protocol_rev)
        manifest = next((row for row in self.dispatcher.registry.active(access.namespace_id, d.PolicySnapshot(revision))
                         if row.blade_id == blade_id and row.manifest["on"]["manual"]), None)
        if manifest is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "The blade has no active manual trigger")
        identity = d.content_digest((study_id, blade_id, action_id))
        digest = d.content_digest((study.protocol_rev, manifest.manifest_digest, inputs))
        if not self._journal.remember("manual_blade", identity, digest) and (
            self._journal.get("manual_blade", identity) != digest
        ):
            raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Manual action already binds different inputs")

        async def run() -> tuple[BladeDelivery, ...]:
            report = await self.dispatcher.manual(
                d.BladeSelection(blade_id, manifest.version), d.PolicySnapshot(revision),
                namespace_id=access.namespace_id, action_id=action_id,
                context={**self._blade_context(study), "inputs": inputs},
            )
            return (*report.blocking, *await asyncio.gather(*(asyncio.shield(task) for task in report.background)))

        return self._run_on_loop(run).result()

    def _forget_tick(self, result: Future) -> None:
        """Remove a settled manual tick from the shutdown barrier."""
        with self._lifecycle:
            self._manual_ticks.discard(result)

    def start(self) -> None:
        """Begin periodic ticks. Calling start again keeps the existing daemon."""
        with self._lifecycle:
            self._ensure_loop()
            self._loop.call_soon_threadsafe(self._start_daemon)

    def wake(self) -> None:
        """Wake a sleeping daemon loop immediately when new authority work arrives."""
        self._idle_token = None
        with self._lifecycle:
            if self._thread is None or not self._thread.is_alive() or self._closing:
                return
            loop = self._loop
            nudge = self._nudge
        try:
            loop.call_soon_threadsafe(nudge.set)
        except RuntimeError:
            pass

    def _start_daemon(self) -> None:
        if self._daemon is None:
            self._daemon = asyncio.create_task(self._run_daemon())

    async def _run_daemon(self) -> None:
        idle_interval = self._interval
        while not self._wake.is_set():
            self._nudge.clear()
            made_progress = False
            had_deferred = False
            had_errors = False
            try:
                report = await self._tick()
                made_progress = bool(
                    report.outbox_acknowledged
                    or report.stage_observations
                    or report.projected_events
                    or report.sink_events_queued
                    or report.blade_events_queued
                ) and not report.errors
                had_deferred = bool(report.outbox_deferred)
                had_errors = bool(report.errors)
                for error in report.errors:
                    _LOG.warning("%s", error)
            except Exception:  # noqa: BLE001 — an adapter outage must leave the daemon available for retry
                had_errors = True
                _LOG.exception("Supervisor tick failed")
            if made_progress or self._nudge.is_set():
                idle_interval = self._interval
                await asyncio.sleep(0)
                continue
            if self._pending_stage_prune:
                await asyncio.to_thread(self._run_deferred_prune)
            if had_deferred or had_errors:
                sleep_s = self._interval
                idle_interval = self._interval
            else:
                sleep_s = idle_interval
                idle_interval = min(self._max_idle_interval, idle_interval * 1.5)
            stop_wait = asyncio.create_task(self._wake.wait())
            nudge_wait = asyncio.create_task(self._nudge.wait())
            try:
                done, pending = await asyncio.wait(
                    (stop_wait, nudge_wait), timeout=sleep_s, return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if nudge_wait in done and not self._wake.is_set():
                    idle_interval = self._interval
            except Exception:  # noqa: BLE001
                for task in (stop_wait, nudge_wait):
                    if not task.done():
                        task.cancel()

    def stop(self, timeout_s: float | None = None) -> bool:
        """Drain in-flight work. Return false if shutdown is still running at the deadline."""
        if timeout_s is not None and (not isfinite(timeout_s) or timeout_s < 0):
            raise ValueError("Supervisor stop timeout must be finite and nonnegative")
        with self._lifecycle:
            thread = self._thread
            if thread is None or not thread.is_alive():
                return True
            if thread is current_thread() or _ACTIVE_SUPERVISOR.get() is self:
                raise RuntimeError("A supervisor callback cannot synchronously stop its loop")
            if not self._closing:
                self._closing = True
                self._loop.call_soon_threadsafe(self._begin_shutdown, tuple(self._manual_ticks))
        thread.join(timeout_s)
        return not thread.is_alive()

    def _begin_shutdown(self, ticks: tuple[Future, ...]) -> None:
        """Drain every tick admitted before stop closed admission."""
        task = asyncio.create_task(self._shutdown(ticks))
        task.add_done_callback(self._finish_shutdown)

    @staticmethod
    def _finish_shutdown(task: asyncio.Task[None]) -> None:
        """Report shutdown failures and stop the loop that owns the drain."""
        try:
            task.result()
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — log any failure before closing the loop
            _LOG.exception("Supervisor shutdown failed")
        finally:
            task.get_loop().stop()

    async def _shutdown(self, ticks: tuple[Future, ...]) -> None:
        """Finish admitted ticks and independently settle the background consumers."""
        self._wake.set()
        # Manual tick callers receive their own errors through their Futures.
        await asyncio.gather(*(asyncio.wrap_future(tick) for tick in ticks), return_exceptions=True)
        try:
            try:
                if self._daemon is not None:
                    await self._daemon
                if self._blades is not None:
                    await self._blades
            finally:
                if self.dispatcher is not None:
                    await self.dispatcher.drain()
        finally:
            if self._publishing is not None:
                for error in await self._publishing:
                    _LOG.warning("%s", error)

    def _snapshot(self, study_id: str | None = None) -> d.AuthoritySnapshot:
        return self.authority.snapshot(d.AuthorityQuery(self.access.namespace_id, study_id), self.access)

    def _events(self, after: int) -> tuple[d.AuthorityEvent, ...]:
        items = self.authority.events(d.Cursor(after), self._page_size, self.access).items
        for event in items:
            if (
                event.namespace_id != self.access.namespace_id
                or event.seq <= after
                or event.visibility_class != "normal"
            ):
                raise _unknown("Authority supplied an invalid event page")
            after = event.seq
        return items

    def migrate_feed_cursor(self, translate: Callable[[int], int]) -> None:
        """Translate local pre-upgrade consumer checkpoints before starting the supervisor."""
        self._journal.migrate_feed_cursor(translate)

    def _project(self, expected: d.ProjectionWatermark) -> d.ProjectionReceipt:
        events = self._events(expected.last_authority_seq)
        if not events:
            return d.ProjectionReceipt(expected)
        target = d.ProjectionWatermark(expected.namespace_id, events[-1].seq)
        receipt = self.service.knowledge.apply(d.ProjectionBatch(expected.namespace_id, events, target), expected)
        if receipt.watermark != target:
            raise _unknown("Knowledge projection did not acknowledge the event watermark")
        return receipt

    def _sink(self, incarnation: str) -> int:
        after = int(self._journal.get("cursor", "sink") or 0)
        events = self._events(after)
        if not events:
            return 0
        for event in events:
            key = d.ActionKey(d.content_digest(("event-sink-v3", self.access.namespace_id, event.event_id)))
            cursor = d.Cursor(event.seq)
            receipt = self.service.event_sink.deliver(d.DeliveryBatch((event,), cursor), key)
            if not (receipt.cursor == cursor and receipt.delivered == 1 or
                    receipt.durably_queued and receipt.cursor == d.Cursor() and receipt.delivered == 0):
                raise _unknown("Event sink did not acknowledge the submitted event")
            self._journal.advance("sink", event.seq)
        return len(events)

    async def _tick(self) -> SupervisorTickReport:
        """Serialize passes and mark callbacks that cannot wait on this loop."""
        async with self._tick_lock:
            token = _ACTIVE_SUPERVISOR.set(self)
            try:
                return await self._tick_once()
            finally:
                _ACTIVE_SUPERVISOR.reset(token)

    @staticmethod
    def _pub_file_sig(publications: PublicationOutbox | None) -> tuple[tuple[int, int, int] | None, tuple[int, int, int] | None] | None:
        pub_path = getattr(publications, "path", None)
        if pub_path is None:
            return None
        p = Path(pub_path)
        def _stat(target: Path) -> tuple[int, int, int] | None:
            try:
                st = os.stat(target)
            except OSError:
                return None
            return (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
        return (_stat(p), _stat(Path(f"{p}-wal")))

    def _should_drain_publications(self) -> bool:
        if self.publications is None or self.service.publisher is None:
            return False
        if self._pub_dirty:
            return True
        sig = self._pub_file_sig(self.publications)
        if sig is None:
            return True
        return sig != self._pub_idle_sig

    async def _tick_once(self) -> SupervisorTickReport:
        """Consume authority work, then offer publications and blade deliveries."""
        report, snapshot, blade_events = await asyncio.to_thread(self._step)
        if snapshot is None:
            return report
        if self._publishing is not None and self._publishing.done():
            report = replace(report, errors=(*report.errors, *self._publishing.result()))
            self._publishing = None
        if self._publishing is None and self._should_drain_publications():
            self._pub_dirty = False
            self._publishing = asyncio.create_task(asyncio.to_thread(self._drain_publications))
        if self.dispatcher is None:
            return report
        offered = 0
        if blade_events and (self._blades is None or self._blades.done()):
            self._blades = asyncio.create_task(self._dispatch_events(blade_events, snapshot))
            offered = len(blade_events)
        try:
            timers = await self._run_timers(snapshot)
        except Exception as error:  # noqa: BLE001 — timer failure cannot undo the committed pass
            return replace(report, blade_events_queued=offered, errors=(*report.errors, f"Blade timers: {error}"))
        return replace(report, blade_events_queued=offered, timer_dispatches=timers)

    def _authority_change_token(self) -> object | None:
        fn = getattr(self.authority, "change_token", None)
        return fn() if callable(fn) else None

    def _passive_wal_checkpoint(self, now_mono: float) -> None:
        if (now_mono - self._last_wal_checkpoint_at) < self._wal_checkpoint_interval_s:
            return
        self._last_wal_checkpoint_at = now_mono
        wal_fn = getattr(self.authority, "wal_checkpoint", None)
        if callable(wal_fn):
            with suppress(Exception):
                wal_fn("PASSIVE")
        with suppress(Exception):
            with self._journal.connect() as db:
                db.execute("PRAGMA wal_checkpoint(PASSIVE)")
        for comp in (self.service.knowledge, self.service.allocator, self.publications):
            if comp is None:
                continue
            comp_wal = getattr(comp, "wal_checkpoint", None)
            if callable(comp_wal):
                with suppress(Exception):
                    comp_wal("PASSIVE")

    def _check_stale_reports(self, snapshot: d.AuthoritySnapshot, now_mono: float, *, force: bool = False) -> bool:
        """Open/update report_publication obligations when active/indebted studies exceed max_silence_hours."""
        if not force and (now_mono - self._last_stale_report_check_at) < self._stale_report_interval_s:
            return False
        has_running = any(
            att.state in {d.AttemptState.RUNNING, d.AttemptState.STARTING} for att in snapshot.attempts
        ) or any(
            st.state in {d.StageState.RUNNING, d.StageState.STARTING} and not st.termination_confirmed
            for st in snapshot.stages
        )
        terminal_obs = {
            d.ObligationState.SATISFIED,
            d.ObligationState.FAILED,
            d.ObligationState.SUPERSEDED,
            d.ObligationState.CANCELLED,
        }
        has_open_rep = any(
            ob.kind == "report_publication" and ob.state not in terminal_obs
            for ob in snapshot.obligations
        )
        if not has_running and not has_open_rep:
            return False
        self._last_stale_report_check_at = now_mono
        ensure_fn = getattr(self.service, "ensure_stale_report_obligations", None)
        if not callable(ensure_fn):
            return False
        with suppress(Exception):
            updated = ensure_fn(self.access)
            return bool(updated)
        return False

    def _step(self) -> tuple[SupervisorTickReport, d.AuthoritySnapshot | None, tuple[d.AuthorityEvent, ...]]:
        ns = self.access.namespace_id
        knowledge = self.service.knowledge
        watermark = d.ProjectionWatermark(ns)
        errors: list[str] = []

        token = self._authority_change_token()
        now_mono = time.monotonic()
        if (
            token is not None
            and self._idle_token == token
            and self._idle_snapshot is not None
            and self._idle_incarnation is not None
        ):
            still_idle = (now_mono - self._idle_verified_at) < 30.0
            if not still_idle:
                qw_fn = getattr(self.authority, "quick_watermark", None)
                if callable(qw_fn):
                    with suppress(Exception):
                        qw = qw_fn(ns)
                        if (
                            isinstance(qw, dict)
                            and bool(qw.get("healthy"))
                            and not bool(qw.get("reconciliation_required"))
                            and qw.get("store_incarnation_id") == self._idle_incarnation
                            and not bool(qw.get("has_pending_outbox"))
                            and int(qw.get("max_public_seq", -1)) == self._idle_snapshot.cursor.seq
                        ):
                            self._idle_verified_at = now_mono
                            still_idle = True
            if still_idle:
                self._passive_wal_checkpoint(now_mono)
                observations = self._observe_active(self._idle_incarnation, errors, snapshot=self._idle_snapshot)
                stale_updated = self._check_stale_reports(self._idle_snapshot, now_mono)
                if observations or stale_updated or errors:
                    self._idle_token = None
                report = SupervisorTickReport(
                    self._idle_watermark, 0, 0,
                    outbox_acknowledged=0, outbox_deferred=0, stage_observations=observations, errors=tuple(errors),
                )
                return report, self._idle_snapshot, ()

        health = self.authority.health()
        incarnation = health.store_incarnation_id
        if not health.healthy or health.reconciliation_required or not incarnation:
            self._idle_token = None
            report = SupervisorTickReport(watermark, errors=("Authority reconciliation or recovery is required",))
            return report, None, ()
        if incarnation != self._known_incarnation:
            self._journal.remember("authority", "", incarnation)
            if self._journal.get("authority") != incarnation:
                # Incarnation denotes a committed restore fence. Keep old consumer receipts for audit.
                self._journal = _Journal(self._journal.path, d.content_digest((ns, incarnation)))
                self._journal.remember("authority", "", incarnation)
            self._known_incarnation = incarnation
            self._idle_token = None

        projected = queued = 0
        if knowledge is not None:
            try:
                watermark = knowledge.watermark(ns)
                projection = self._project(watermark)
                watermark, projected = projection.watermark, projection.applied
            except Exception as error:  # noqa: BLE001 — isolate projection failure from physical work
                errors.append(f"Knowledge projection: {error}")
        if self.service.event_sink is not None:
            try:
                queued = self._sink(incarnation)
            except Exception as error:  # noqa: BLE001 — retry the same unadvanced sink cursor
                errors.append(f"Event sink: {error}")

        snapshot = self._snapshot()
        acknowledged, deferred, observations = self._drain(incarnation, snapshot, watermark, errors)
        stale_updated = self._check_stale_reports(snapshot, now_mono)
        blade_events = self._blade_events(errors) if self.dispatcher is not None else ()
        if (
            token is not None
            and not errors
            and not stale_updated
            and projected == 0
            and queued == 0
            and acknowledged == 0
            and deferred == 0
            and observations == 0
            and not blade_events
            and self._authority_change_token() == token
        ):
            self._idle_token = token
            self._idle_verified_at = now_mono
            self._idle_snapshot = snapshot
            self._idle_watermark = watermark
            self._idle_incarnation = incarnation
        else:
            self._idle_token = None
        report = SupervisorTickReport(
            watermark, projected, queued, outbox_acknowledged=acknowledged,
            outbox_deferred=deferred, stage_observations=observations, errors=tuple(errors),
        )
        return report, snapshot, blade_events

    def _blade_events(self, errors: list[str]) -> tuple[d.AuthorityEvent, ...]:
        """Read the next blade page and remember study cadence boundaries."""
        try:
            events = self._events(int(self._journal.get("cursor", "blades") or 0))
            clocks = {"study.started": "study_start", "run_finished": "study_end"}
            for event in events:
                clock = clocks.get(event.event_type)
                if clock and event.study_id and event.created_at_utc:
                    self._journal.remember(clock, event.study_id, event.created_at_utc.isoformat())
        except Exception as error:  # noqa: BLE001 — retry intake before advancing the blade cursor
            errors.append(f"Blade event intake: {error}")
            return ()
        return events

    @staticmethod
    def _log_blades(reports: tuple[DispatchReport, ...]) -> None:
        for report in reports:
            for task in report.background:
                task.add_done_callback(RuntimeSupervisor._log_blade_result)

    @staticmethod
    def _log_blade_result(task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOG.warning("Blade execution failed: %s", error)

    async def _dispatch_events(
        self, events: tuple[d.AuthorityEvent, ...], snapshot: d.AuthoritySnapshot,
    ) -> None:
        if self.dispatcher is None:
            return
        studies = {study.study_id: study for study in snapshot.studies}
        revisions = {(row.study_id, row.protocol_rev): row for row in snapshot.revisions}
        try:
            for event in events:
                if event.study_id is not None:
                    current_rev = studies[event.study_id].protocol_rev if event.study_id in studies else 0
                    rev_key = (event.study_id, event.protocol_rev or current_rev)
                    if event.study_id not in studies or rev_key not in revisions:
                        snapshot = await asyncio.to_thread(self._snapshot)
                        studies = {row.study_id: row for row in snapshot.studies}
                        revisions = {(row.study_id, row.protocol_rev): row for row in snapshot.revisions}
                    study = studies.get(event.study_id)
                    revision = (
                        revisions.get((study.study_id, event.protocol_rev or study.protocol_rev))
                        if study is not None else None
                    )
                    if study is not None and revision is not None:
                        attempt = event.payload.get("attempt")
                        context = self._blade_context(study)
                        if isinstance(attempt, d.Attempt):
                            context["subject_id"] = attempt.attempt_id
                        report = await self.dispatcher.dispatch(event, d.PolicySnapshot(revision), context=context)
                        if report.background:
                            deliveries = await asyncio.gather(*(asyncio.shield(task) for task in report.background))
                            if any(row.state == d.ObligationState.RETRY_WAIT for row in deliveries):
                                return
                            for row in deliveries:
                                if row.state == d.ObligationState.NEEDS_BACKFILL:
                                    identity = d.content_digest((event.event_id, row.selection))
                                    await asyncio.to_thread(self._journal.remember, "blade_backfill", identity,
                                                            d.canonical_json(row.receipt).decode())
                await asyncio.to_thread(self._journal.advance, "blades", event.seq)
        except Exception:  # noqa: BLE001 — keep the cursor at the last settled event for retry
            _LOG.exception("Authority event blade dispatch failed")

    @staticmethod
    def _blade_context(study: d.Study) -> dict[str, object]:
        return {"domain": study.domain_id, "preset": study.preset_id}

    async def _run_timers(self, snapshot: d.AuthoritySnapshot) -> int:
        if self.dispatcher is None:
            return 0
        counts = Counter(row.study_id for row in snapshot.attempts if row.state in TERMINAL_ATTEMPTS)
        active = {(row.study_id, row.protocol_rev): row for row in snapshot.revisions}
        total = 0
        now = self._utcnow()
        for study in snapshot.studies:
            due_at = now
            if study.state not in _TIMER_STATES:
                ended = await asyncio.to_thread(self._journal.get, "study_end", study.study_id)
                if ended is None:
                    continue
                # Offer any last cadence window once, then freeze the timer.
                due_at = min(now, datetime.fromisoformat(ended))
            started = await asyncio.to_thread(self._journal.get, "study_start", study.study_id)
            revision = active.get((study.study_id, study.protocol_rev))
            if started is None or revision is None:
                continue
            reports = await self.dispatcher.tick(
                d.PolicySnapshot(revision), namespace_id=study.namespace_id, now=due_at,
                study_started_at=datetime.fromisoformat(started), settled_nodes=counts[study.study_id],
                context=self._blade_context(study),
            )
            self._log_blades(reports)
            total += len(reports)
        return total

    def _drain(
        self, incarnation: str, snapshot: d.AuthoritySnapshot, watermark: d.ProjectionWatermark, errors: list[str],
    ) -> tuple[int, int, int]:
        items = self.authority.pending_outbox(self.access, expected_incarnation=incarnation, limit=self._outbox_limit)
        priority = {kind: i for i, kind in enumerate((*_STAGE_EFFECTS, "publish", "deliver_publication"))}
        acknowledged = 0
        planned = {row.attempt_id: row.plan.get("priority", 0) for row in snapshot.attempts if row.plan}
        stages = {row.invocation_key: row for row in snapshot.stages}

        def ordering(item: d.OutboxItem) -> tuple[int, int]:
            rank = priority.get(item.kind, len(priority))
            stage = stages.get(item.subject_id)
            if item.kind != "place_stage" or not stage:
                return rank, 0
            if stage.state in TERMINAL_STAGES or stage.placement_rev != item.payload.get("placement_rev", 0):
                return rank, -20001  # Withdraw obsolete allocator entries before competing for devices.
            boost = stage.spec.priority_boost if stage.spec is not None else 0
            return rank, -(planned.get(stage.attempt_id, 0) + boost)

        for item in sorted(items, key=ordering):
            try:
                if not self._consume(item, incarnation, snapshot, watermark):
                    continue
                if not self.authority.acknowledge_outbox(self.access, item.key, expected_incarnation=incarnation):
                    raise _unknown("Authority did not acknowledge the outbox action")
                acknowledged += 1
            except Exception as error:  # noqa: BLE001 — leave unconfirmed effects pending for recovery
                errors.append(f"{item.kind} {item.key.action_id}: {error}")

        if len(items) == self._outbox_limit and acknowledged < len(items):
            # The authority interface has no pagination cursor. Widen the next
            # read so waiting or broken actions cannot hide later cancellations.
            self._outbox_limit += self._page_size
        elif len(items) < self._outbox_limit:
            self._outbox_limit = max(self._page_size, len(items) + self._page_size)

        observations = self._observe_active(
            incarnation, errors, snapshot=snapshot if acknowledged == 0 else None,
        )
        if self._pending_stage_prune and (self._daemon is None or current_thread() is not self._thread):
            self._run_deferred_prune()
        return acknowledged, max(0, len(items) - acknowledged), observations

    def _consume(
        self, item: d.OutboxItem, incarnation: str, snapshot: d.AuthoritySnapshot, watermark: d.ProjectionWatermark,
    ) -> bool:
        if item.namespace_id != self.access.namespace_id:
            raise _unknown("Outbox action is beyond the consumer namespace")
        if item.kind == "project_knowledge":
            return self.service.knowledge is not None and watermark.last_authority_seq >= snapshot.cursor.seq
        if item.kind == "obligation_available":
            obligation = next((row for row in snapshot.obligations if row.obligation_id == item.subject_id), None)
            if obligation is None:
                current = self._snapshot(item.study_id)
                obligation = next((row for row in current.obligations if row.obligation_id == item.subject_id), None)
                if obligation is None or current.store_incarnation_id != incarnation:
                    return False
            if obligation.kind == "paired_comparison":
                return self._compare(obligation)
            return True
        if item.kind in {"publish", "deliver_publication"}:
            return self._publish(item, snapshot)
        if item.kind not in _STAGE_EFFECTS:
            raise ValueError(f"Unsupported outbox action {item.kind!r}")
        if item.study_id is None:
            raise _unknown("Stage action has no study scope")
        scoped = self._snapshot(item.study_id)
        if scoped.store_incarnation_id != incarnation or scoped.reconciliation_required:
            raise _unknown("The execution action belongs to a prior or held authority incarnation")
        stage = next((row for row in scoped.stages if row.invocation_key == item.subject_id), None)
        if stage is None:
            raise _unknown("Stage action has no matching invocation")
        if item.kind == "place_stage":
            return self._place(item, scoped, stage, incarnation)
        if stage.execution_fence is None or stage.execution_fence.store_incarnation_id != incarnation:
            raise _unknown("Stage has no current execution fence")
        if item.kind == "launch_stage":
            return self._launch(item, scoped, stage)
        if item.kind == "cancel_stage":
            return self._cancel(stage)
        if item.kind == "update_stage_timeout":
            return self._update_timeout(item, scoped, stage)
        if item.kind == "collect_outputs":
            if stage.state in TERMINAL_STAGES:
                return True
            if stage.state != d.StageState.EXITED or not stage.termination_confirmed:
                return False
            result = c.decode_value(d.ExecutionObservation, item.payload["exit"])
            return self._observe(stage, result).state in TERMINAL_STAGES
        return self._release(item, scoped, stage)

    def _compare(self, obligation: d.Obligation) -> bool:
        if obligation.state in {d.ObligationState.SATISFIED, d.ObligationState.FAILED,
                                d.ObligationState.SUPERSEDED, d.ObligationState.CANCELLED,
                                d.ObligationState.NEEDS_BACKFILL}:
            return True
        if d.AcceptanceMode.KERNEL_RECOMPUTE not in self.service._accept:
            return False
        token = obligation.claim
        if (obligation.state == d.ObligationState.RETRY_WAIT or token is None
                or token.expires_at_utc <= self._utcnow()):
            receipt = self.service.next(c.NextCommand(
                study_id=obligation.study_id, kinds=(obligation.kind,), claim=True,
                target_obligation_id=obligation.obligation_id,
                idempotency_key=f"supervisor:claim:{obligation.obligation_id}:{obligation.claim_rev}",
            ), self.access)
            if not isinstance(receipt, d.CommandReceipt):
                return False
            _require_receipt(receipt)
            claimed = receipt.response["obligation"]
            return claimed.obligation_id == obligation.obligation_id and self._compare(claimed)
        if (token.holder_principal, token.holder_session_id) != (self.access.principal_id, self.access.session_id):
            return False
        receipt = self.service.ack(c.AckCommand(
            obligation.obligation_id, token.claim_rev, "ok", obligation.envelope,
            idempotency_key=f"supervisor:compare:{obligation.obligation_id}:{token.claim_rev}",
        ), self.access)
        _require_receipt(receipt)
        return receipt.response["obligation"].state in {
            d.ObligationState.SATISFIED, d.ObligationState.FAILED, d.ObligationState.NEEDS_BACKFILL,
        }

    @staticmethod
    def _boundary_plan(snapshot: d.AuthoritySnapshot, stage: d.StageRun, fence: d.ExecutionFence) -> d.BoundaryPlan:
        """Bind the stage's frozen resources and protocol revision to its execution fence."""
        attempt = next((row for row in snapshot.attempts if row.attempt_id == stage.attempt_id), None)
        if attempt is None or stage.spec is None:
            raise _unknown("Isolation planning requires a committed attempt and frozen stage")
        revision = next((
            row for row in snapshot.revisions
            if (row.study_id, row.protocol_rev) == (attempt.study_id, attempt.protocol_rev)
        ), None)
        if revision is None:
            raise _unknown("Isolation planning requires the attempt's protocol revision")
        request = d.IsolationRequest(revision.isolation_minimum, revision.required_capabilities, stage.spec.resources)
        return d.BoundaryPlan(request, stage.invocation_key, fence)

    def _boundary_key(self, plan: d.BoundaryPlan) -> d.ActionKey:
        return d.ActionKey(d.content_digest(("boundary", self.access.namespace_id, plan.invocation_key, plan.fence)))

    def _compute_for(self, snapshot: d.AuthoritySnapshot, plan: d.BoundaryPlan) -> ComputeBackend:
        compute = self.service.compute
        if compute is None:
            raise _unknown("Stage launch requires a compute backend")
        # Preparing a boundary alone does not put a process inside it. A
        # backend advertising isolated_launch must bind the grant's boundary
        # into its physical execution path.
        isolated = (any(study.mode == "isolated" for study in snapshot.studies)
                    or plan.request.contour != d.IsolationContour.L0 or plan.request.required_capabilities)
        if isolated and "isolated_launch" not in compute.capabilities().features:
            raise ProtocolError(
                ErrorCode.ISOLATION_UNENFORCEABLE, "Compute backend cannot launch in the prepared boundary",
            )
        return compute

    def _resolve_required_host_id(
        self, snapshot: d.AuthoritySnapshot, stage: d.StageRun,
    ) -> str | None:
        if stage.spec is None:
            return None
        res = stage.spec.resources
        if res.host_id:
            return res.host_id
        affinity = res.host_affinity
        if not affinity or affinity == "any":
            return None
        target_stage_ids: list[str] = []
        if affinity.startswith("stage:"):
            sid = affinity.removeprefix("stage:").strip()
            if sid:
                target_stage_ids.append(sid)
        elif affinity == "same_host":
            target_stage_ids.extend(reversed(stage.spec.needs))
            for binding in stage.spec.inputs.values():
                if isinstance(binding, str) and binding.startswith("stage:"):
                    dep_sid = binding.removeprefix("stage:").partition("/")[0].strip()
                    if dep_sid and dep_sid not in target_stage_ids:
                        target_stage_ids.append(dep_sid)
        if not target_stage_ids:
            return None
        from looplab.adapters.compute.allocator import GangResourceAllocator

        compute = self.service.compute
        route_fn = getattr(compute, "route_for", None)
        own_stages = [s for s in snapshot.stages if s.attempt_id == stage.attempt_id]
        for dep_id in target_stage_ids:
            cands = [s for s in own_stages if s.stage_id == dep_id]
            if not cands:
                continue
            parent_stg = max(cands, key=lambda r: r.run_no)
            for rid in parent_stg.reserved_resource_ids:
                extracted = GangResourceAllocator._extract_host_from_resource_id(rid)
                if extracted:
                    return extracted
            if callable(route_fn):
                routed = route_fn(parent_stg.invocation_key)
                if isinstance(routed, str) and routed:
                    return routed
        return None

    def _compute_running_eta_s(self, snapshot: d.AuthoritySnapshot) -> dict[d.ReservationRef, float]:
        now_dt = self._utcnow()
        attempts_by_id = {a.attempt_id: a for a in snapshot.attempts}
        etas: dict[d.ReservationRef, float] = {}
        for st in snapshot.stages:
            if st.reservation_ref is None or st.termination_confirmed:
                continue
            if st.state not in {d.StageState.GRANTED, d.StageState.STARTING, d.StageState.RUNNING}:
                continue
            att = attempts_by_id.get(st.attempt_id)
            if (
                att is not None
                and isinstance(att.progress, Mapping)
                and att.progress.get("stage_id") in {None, st.stage_id}
            ):
                raw_eta = att.progress.get("eta_s")
                if type(raw_eta) in (int, float) and isfinite(float(raw_eta)) and float(raw_eta) >= 0.0:
                    etas[st.reservation_ref] = float(raw_eta)
                    continue
            if st.spec is not None and st.spec.timeout_s is not None:
                elapsed = 0.0
                if st.started_at_utc is not None:
                    elapsed = max(0.0, (now_dt - st.started_at_utc).total_seconds())
                etas[st.reservation_ref] = max(0.0, float(st.spec.timeout_s) - elapsed)
        return etas

    def _place(self, item: d.OutboxItem, snapshot: d.AuthoritySnapshot, stage: d.StageRun, incarnation: str) -> bool:
        """Recover an interrupted placement or commit a new execution grant."""
        generation = item.payload.get("placement_rev", 0)
        obsolete = generation != stage.placement_rev
        if stage.execution_fence is not None and not obsolete:
            return True  # A previous pass committed the grant before acknowledging placement.
        study = next((row for row in snapshot.studies if row.study_id == item.study_id), None)
        if study is None:
            raise _unknown("Placement requires a committed study")
        attempt_for_gate = next((row for row in snapshot.attempts if row.attempt_id == stage.attempt_id), None)
        allow_completed = (
            study.state == d.StudyState.COMPLETED
            and attempt_for_gate is not None
            and bool(attempt_for_gate.plan.get("allow_completed_study"))
        )
        key = item.key.action_id
        saved = self._journal.get("placement", key)
        terminal = obsolete or stage.state in TERMINAL_STAGES
        if terminal and saved is None:
            withdraw = getattr(self.service.allocator, "withdraw", None)
            if callable(withdraw):
                withdraw(item.key)
            return True
        if not terminal and (
            stage.state != d.StageState.READY
            or (study.state not in {d.StudyState.OPEN, d.StudyState.DRAINING} and not allow_completed)
        ):
            return False
        allocator = self.service.allocator
        isolation = self.service.isolation
        if allocator is None or isolation is None or stage.spec is None:
            raise _unknown("Placement requires an allocator, isolation provider, and frozen stage")
        previous = d.ExecutionFence(incarnation, generation) if generation else None
        fence = leases.issue_execution_fence(d.StoreHealth(incarnation), previous)
        boundary_plan = self._boundary_plan(snapshot, stage, fence)
        if not terminal:
            self._compute_for(snapshot, boundary_plan)
            if saved is None and isinstance(isolation, ProfileIsolationProvider):
                isolation.require_launch(boundary_plan.request)
        attempt = attempt_for_gate or next(row for row in snapshot.attempts if row.attempt_id == stage.attempt_id)
        raw_priority = int(attempt.plan.get("priority", 0)) + int(stage.spec.priority_boost)
        effective_priority = max(-10000, min(10000, raw_priority))
        req_host = self._resolve_required_host_id(snapshot, stage)
        eta_map = self._compute_running_eta_s(snapshot)
        req_dur = float(stage.spec.timeout_s) if stage.spec.timeout_s is not None else None
        reservation = self._reserve_placement(
            allocator, stage.spec.resources, item.key, saved, priority=effective_priority,
            required_host_id=req_host, running_eta_s=eta_map, request_duration_s=req_dur,
        )
        if reservation is None:
            if terminal and callable(withdraw := getattr(allocator, "withdraw", None)):
                withdraw(item.key)
            return terminal

        known_boundary = self._journal.get("placement_boundary", key)
        if terminal:
            # A revoked reservation never owned the invocation. Keep that identity
            # available for a fresh placement after resume, even after a crash.
            unstarted = replace(stage, invocation_key="placement:" + key) if obsolete else stage
            proof = self._no_spawn_proof(unstarted, fence, "placement_cancelled")
            boundary_ref = (
                d.BoundaryRef(known_boundary) if known_boundary is not None
                else self._prepare_placement_boundary(isolation, boundary_plan, key, known_boundary).ref
            )
            return self._teardown(boundary_plan, boundary_ref) and self._free(reservation.ref, proof, bind=True)
        boundary = self._prepare_placement_boundary(isolation, boundary_plan, key, known_boundary)
        attestation = isolation.attest(boundary.ref, boundary.nonce)
        command_key = "supervisor:grant:" + d.content_digest((item.key, reservation, boundary, attestation))
        receipt = self.service.grant_stage(d.StagePlacement(
            stage.invocation_key, reservation, boundary, attestation, incarnation, command_key, generation,
        ), self.access)
        if receipt.error:
            # The owner may have changed the plan between reservation and grant.
            current = self._snapshot(item.study_id)
            fresh = next((row for row in current.stages if row.invocation_key == stage.invocation_key), None)
            if (fresh and current.store_incarnation_id == incarnation and not current.reconciliation_required
                    and (fresh.placement_rev != generation or fresh.state == d.StageState.SUPERSEDED)):
                return self._place(item, current, fresh, incarnation)
        _require_receipt(receipt)
        return True

    def _reserve_placement(
        self, allocator: ResourceAllocator, resources: d.ResourceSpec, action: d.ActionKey, saved: str | None,
        *, priority: int = 0,
        required_host_id: str | None = None,
        running_eta_s: dict[d.ReservationRef, float] | None = None,
        request_duration_s: float | None = None,
    ) -> d.ReservationReceipt | None:
        """Persist the allocation plan before asking the allocator for custody."""
        from looplab.adapters.compute.allocator import GangResourceAllocator

        key = action.action_id
        supports_prio = bool(getattr(allocator, "supports_priority", False))
        is_gang_alloc = isinstance(allocator, GangResourceAllocator)
        if saved is None:
            enqueue = getattr(allocator, "enqueue", None)
            if callable(enqueue):
                enq_kwargs: dict[str, object] = {}
                if supports_prio and priority != 0:
                    enq_kwargs["priority"] = priority
                if is_gang_alloc and required_host_id is not None:
                    enq_kwargs["required_host_id"] = required_host_id
                enqueue(resources, self.pool, action, **enq_kwargs)
            compute = getattr(self.service, "compute", None)
            distinct_hosts = bool(
                compute is not None and "distinct_host_groups" in compute.capabilities().features
            )
            plan_for = getattr(allocator, "plan_for", None)
            if callable(plan_for):
                pf_kwargs: dict[str, object] = {}
                if distinct_hosts and hasattr(allocator, "allow_same_node_groups"):
                    pf_kwargs["allow_same_node_groups"] = False
                if supports_prio and priority != 0:
                    pf_kwargs["priority"] = priority
                if is_gang_alloc:
                    if required_host_id is not None:
                        pf_kwargs["required_host_id"] = required_host_id
                    if running_eta_s:
                        pf_kwargs["running_eta_s"] = running_eta_s
                    if request_duration_s is not None:
                        pf_kwargs["request_duration_s"] = request_duration_s
                plan = plan_for(resources, self.pool, action, **pf_kwargs)
            else:
                inv = allocator.inventory(self.pool)
                if distinct_hosts and hasattr(allocator, "allow_same_node_groups"):
                    plan = allocator.plan(resources, inv, allow_same_node_groups=False)
                else:
                    plan = allocator.plan(resources, inv)
            if isinstance(plan, d.NoPlacement):
                if not plan.retryable:
                    raise ValueError(plan.reason)
                return None
            self._journal.remember("placement", key, d.canonical_json(plan).decode())
            saved = self._journal.get("placement", key)
        if saved is None:
            raise _unknown("Placement plan was not durably recorded")
        try:
            raw = json.loads(saved)
            plan = d.AllocationPlan(
                d.PoolRef(**raw["pool"]), raw["inventory_rev"], tuple(raw["resource_ids"]),
                d.ResourceSpec(**raw["request"]),
            )
        except (KeyError, TypeError, ValueError, RecursionError) as error:
            raise _unknown("Placement journal contains an invalid allocation plan") from error
        try:
            res_kwargs: dict[str, object] = {}
            if supports_prio and priority != 0:
                res_kwargs["priority"] = priority
            if is_gang_alloc:
                if required_host_id is not None:
                    res_kwargs["required_host_id"] = required_host_id
                if running_eta_s:
                    res_kwargs["running_eta_s"] = running_eta_s
                if request_duration_s is not None:
                    res_kwargs["request_duration_s"] = request_duration_s
            return allocator.reserve(plan, action, **res_kwargs)
        except ProtocolError as error:
            if error.code != ErrorCode.RESOURCE_BUSY:
                raise
            self._journal.forget("placement", key, saved)
            return None

    def _prepare_placement_boundary(
        self, isolation: IsolationProvider, plan: d.BoundaryPlan, key: str, known_boundary: str | None,
    ) -> d.BoundaryReceipt:
        """Prepare the boundary and verify its identity against any previous attempt."""
        boundary = isolation.prepare(plan, self._boundary_key(plan))
        if known_boundary is not None and known_boundary != boundary.ref.boundary_id:
            raise _unknown("Placement recovered a different isolation boundary")
        self._journal.remember("placement_boundary", key, boundary.ref.boundary_id)
        return boundary

    @staticmethod
    def _lookup(stage: d.StageRun) -> d.ExecutionLookup:
        ref = d.ExecutionRef(**stage.native_handle) if stage.native_handle else None
        return d.ExecutionLookup(stage.invocation_key, stage.execution_fence, ref)

    def _launch_state(self, stage: d.StageRun, mode: str) -> bool:
        return self._journal.remember("launch", stage.invocation_key, mode)

    def _launch(self, item: d.OutboxItem, snapshot: d.AuthoritySnapshot, stage: d.StageRun) -> bool:
        with self._launch_lock(stage):
            return self._launch_locked(item, snapshot, stage)

    @contextmanager
    def _launch_lock(self, stage: d.StageRun) -> Iterator[None]:
        shard = int(d.content_digest(stage.invocation_key)[:2], 16) % 16
        held: set[int] | None = getattr(self._held_launch_shards, "shards", None)
        if held is None:
            held = set()
            self._held_launch_shards.shards = held
        if shard in held:
            yield
            return
        locks_dir = self._journal.path.parent / "locks"
        locks_dir.mkdir(parents=True, exist_ok=True)
        path = locks_dir / f"launch-shard-{shard:02x}.lock"
        with path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.add(shard)
            try:
                yield
            finally:
                held.discard(shard)
                with suppress(OSError):
                    fcntl.flock(lock, fcntl.LOCK_UN)

    def _prepared_exit(self, stage: d.StageRun) -> tuple[d.StageRun, int]:
        proof = self._no_spawn_proof(stage, stage.execution_fence, "interrupted_preparation")
        return self._accept_observation(stage, d.ExecutionObservation(
            stage.invocation_key, stage.execution_fence, d.StageState.CRASHED, release_proof=proof,
        ))

    def _process_log_path(self, stage: d.StageRun) -> Path:
        compute = self.service.compute
        custody = getattr(compute, "_custody", None)
        proc_dir = (
            custody.path if custody is not None and getattr(custody, "path", None) is not None
            else self._journal.path.parent / "processes"
        )
        return proc_dir / (d.content_digest(stage.invocation_key) + ".log")

    def _expected_score_endpoint(self, stage: d.StageRun) -> str | None:
        if stage.role != "score" or stage.spec is None:
            return None
        try:
            snapshot = self._snapshot()
        except (OSError, ProtocolError):
            return None
        attempt = next((row for row in snapshot.attempts if row.attempt_id == stage.attempt_id), None)
        if attempt is None:
            return None
        experiment = next((row for row in snapshot.experiments if row.experiment_id == attempt.experiment_id), None)
        revision = next(
            (row for row in snapshot.revisions if (row.study_id, row.protocol_rev) == (attempt.study_id, attempt.protocol_rev)),
            None,
        )
        ref = stage.spec.evaluator_ref or ""
        if revision is not None:
            for contract in revision.eval_contracts:
                if f"contract:{contract.eval_contract_id}" == ref:
                    return contract.endpoint
        if experiment is not None and f"contract:{experiment.eval_contract.eval_contract_id}" == ref:
            return experiment.eval_contract.endpoint
        return None

    def _launch_locked(self, item: d.OutboxItem, snapshot: d.AuthoritySnapshot, stage: d.StageRun) -> bool:
        grant = item.payload.get("grant")
        if isinstance(grant, d.ExecutionGrant) and stage.spec is not None and grant.stage != stage.spec:
            # Allow an in-flight monotonic timeout_s extension applied while the stage was in GRANTED.
            if (
                grant.request_digest == d.content_digest(grant.stage)
                and stage.spec.timeout_s is not None
                and (grant.stage.timeout_s is None or stage.spec.timeout_s >= grant.stage.timeout_s)
                and replace(grant.stage, timeout_s=stage.spec.timeout_s) == stage.spec
            ):
                grant = replace(grant, stage=stage.spec, request_digest=d.content_digest(stage.spec))
        if not isinstance(grant, d.ExecutionGrant) or (
            grant.invocation_key, grant.fence, grant.reservation, grant.boundary, grant.stage, grant.request_digest
        ) != (stage.invocation_key, stage.execution_fence, stage.reservation_ref, stage.boundary, stage.spec,
              d.content_digest(stage.spec)):
            raise _unknown("Launch action differs from the committed execution grant")
        if stage.state in TERMINAL_STAGES:
            return True
        if stage.cancel_requested:
            return False  # The cancel outbox action owns cancellation and suppression.
        compute = self._compute_for(snapshot, self._boundary_plan(snapshot, stage, grant.fence))
        if stage.state == d.StageState.GRANTED and self._launch_state(stage, "PREPARING"):
            prepared = None
            if self._stage_files is not None:
                try:
                    prepared = self._stage_files.prepare(snapshot, stage, self.access)
                except (OSError, ValueError, ProtocolError) as exc:
                    err_text = f"{type(exc).__name__}: {exc}"
                    _LOG.warning(
                        "Stage %s (%s) preparation failed: %s",
                        stage.stage_id, stage.invocation_key, err_text,
                    )
                    self._stage_files._append_stage_log(
                        self._process_log_path(stage),
                        f"stage={stage.stage_id} invocation={stage.invocation_key} preparation_error: {err_text}",
                    )
                    failed = d.ExecutionObservation(
                        stage.invocation_key, grant.fence, d.StageState.FAILED,
                        release_proof=self._no_spawn_proof(stage, grant.fence, "stage-preparation"),
                    )
                    self._accept_observation(
                        stage, failed,
                        evidence=d.StageEvidence(external_checkpoint={"preparation_error": err_text}),
                    )
                    return True
            self._journal.commit_spawn_intent(stage.invocation_key)
            try:
                evaluator = (
                    self._stage_files.evaluator_argv_for(stage)
                    if self._stage_files is not None and grant.stage.role == "score" else None
                )
                launch_prepared = getattr(compute, "launch_prepared", None)
                launch = (launch_prepared(grant, *prepared, evaluator=evaluator)
                          if prepared is not None and callable(launch_prepared)
                          else compute.launch(grant))
                if (launch.fence != grant.fence or launch.ref.invocation_key != grant.invocation_key
                        or launch.state not in {d.StageState.STARTING, d.StageState.RUNNING}
                        or not launch.ref.native_id or not launch.ref.boot_id):
                    raise _unknown("Compute launch receipt does not bind the grant")
            except Exception as launch_err:  # noqa: BLE001 — unconfirmed launch unless never_spawned
                if getattr(launch_err, "never_spawned", False) is True:
                    retryable = isinstance(launch_err, ProtocolError) and launch_err.detail.retryable
                    if retryable:
                        self._journal.forget("launch", stage.invocation_key, "SPAWN_INTENT")
                        self._journal.forget("launch", stage.invocation_key, "PREPARING")
                        return False
                    err_text = f"{type(launch_err).__name__}: {launch_err}"
                    if self._stage_files is not None:
                        self._stage_files._append_stage_log(
                            self._process_log_path(stage),
                            f"stage={stage.stage_id} invocation={stage.invocation_key} prelaunch_error: {err_text}",
                        )
                    failed_obs = d.ExecutionObservation(
                        grant.invocation_key, grant.fence, d.StageState.FAILED,
                        release_proof=self._no_spawn_proof(stage, grant.fence, "prelaunch-rejected"),
                    )
                    self._accept_observation(
                        stage, failed_obs,
                        evidence=d.StageEvidence(external_checkpoint={"preparation_error": err_text}),
                    )
                    return True
                self._observe(stage, d.ExecutionObservation(grant.invocation_key, grant.fence, d.StageState.UNKNOWN))
                raise
            self._observe(
                stage, d.ExecutionObservation(grant.invocation_key, grant.fence, d.StageState.STARTING, launch.ref),
            )
            return True
        if self._journal.get("launch", stage.invocation_key) == "PREPARING":
            self._prepared_exit(stage)
            return True
        if stage.native_handle:
            return True  # The launch receipt was committed in an earlier pass.
        current, _ = self._reconcile(stage)
        return current.state in TERMINAL_STAGES or bool(current.native_handle)

    @staticmethod
    def _no_spawn_proof(stage: d.StageRun, fence: d.ExecutionFence, reason: str) -> d.ReleaseProof:
        evidence = "supervisor:" + d.content_digest((reason, stage.invocation_key, fence, stage.state))
        return d.ReleaseProof(stage.invocation_key, fence, evidence, never_spawned=True)

    def _cancel(self, stage: d.StageRun) -> bool:
        if stage.state in TERMINAL_STAGES:
            return True
        if not stage.cancel_requested:
            raise _unknown("Cancellation has no matching authority request")
        if stage.state == d.StageState.EXITED and stage.termination_confirmed:
            if self.service.compute is None:
                raise _unknown("Cancellation requires a compute backend")
            reconciled = self.service.compute.reconcile(self._lookup(stage))
            if reconciled.release_proof is None:
                return False
            current, _ = self._accept_observation(stage, replace(reconciled, state=d.StageState.CANCELLED))
            return current.state in TERMINAL_STAGES
        if stage.state == d.StageState.GRANTED:
            self._launch_state(stage, "suppressed")
        if self._journal.get("launch", stage.invocation_key) == "suppressed":
            proof = self._no_spawn_proof(stage, stage.execution_fence, "launch_suppressed")
            self._accept_observation(stage, d.ExecutionObservation(
                stage.invocation_key, stage.execution_fence, d.StageState.CANCELLED, release_proof=proof,
            ))
            return True
        current, _ = self._reconcile(stage)
        if current.state in TERMINAL_STAGES:
            return True
        lookup = self._lookup(current)
        if lookup.native_ref is None:
            stop_fn = (
                getattr(self.service.compute, "stop_by_invocation", None)
                or getattr(self.service.compute, "_stop_by_invocation", None)
            )
            if callable(stop_fn):
                stopped_obs = stop_fn(lookup)
                if stopped_obs.release_proof is not None:
                    current, _ = self._accept_observation(
                        current, replace(stopped_obs, state=d.StageState.CANCELLED),
                    )
                    return current.state in TERMINAL_STAGES
            return False
        cancel = self.service.compute.cancel(lookup.native_ref, lookup.fence)
        if cancel.requested and cancel.delivered:
            _require_receipt(self.service.record_stage_custody(d.StageCustodyUpdate(
                current.invocation_key, lookup.fence, "supervisor:cancel:" + current.invocation_key,
                cancellation=replace(cancel, termination_confirmed=False),
            ), self.access))
        current, _ = self._reconcile(current)
        return current.state in TERMINAL_STAGES or bool(cancel.termination_confirmed)

    def _update_timeout(self, item: d.OutboxItem, snapshot: d.AuthoritySnapshot, stage: d.StageRun) -> bool:
        if stage.state in TERMINAL_STAGES or stage.termination_confirmed:
            return True
        raw_t = item.payload.get("timeout_s")
        if type(raw_t) not in (int, float) or not isfinite(raw_t) or float(raw_t) <= 0:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Outbox update_stage_timeout requires finite timeout_s > 0")
        compute = self.service.compute
        update_fn = getattr(compute, "update_deadline", None)
        if not callable(update_fn):
            raise ProtocolError(
                ErrorCode.ISOLATION_UNENFORCEABLE,
                "Configured compute backend does not support in-flight timeout extension",
            )
        update_fn(stage.invocation_key, stage.execution_fence, float(raw_t))
        return True

    def _run_deferred_prune(self) -> None:
        if not self._pending_stage_prune or self._stage_files is None:
            return
        self._pending_stage_prune = False
        self._last_prune_at = time.monotonic()
        with suppress(Exception):
            full_snap = self._snapshot()
            attempts_by_id = {
                a.attempt_id: {
                    "attempt_id": a.attempt_id,
                    "study_id": a.study_id,
                    "state": a.state.value,
                }
                for a in full_snap.attempts
            }
            stage_rows = [
                {
                    "invocation_key": s.invocation_key,
                    "state": s.state.value,
                    "termination_confirmed": s.termination_confirmed,
                    "release_pending": s.release_pending,
                    "attempt_id": s.attempt_id,
                }
                for s in full_snap.stages
            ]
            locks_dir = self._journal.path.parent / "locks"
            prune_completed_stage_work(
                self._stage_files.root,
                stage_rows,
                attempts_by_id=attempts_by_id,
                locks_dir=locks_dir,
                keep_last=4,
                keep_failed=True,
            )
            prune_remote = getattr(self.service.compute, "prune_workers", None)
            if callable(prune_remote):
                active_attempts = {
                    a.attempt_id for a in full_snap.attempts
                    if a.state not in {
                        d.AttemptState.SUCCEEDED, d.AttemptState.REUSED, d.AttemptState.FAILED,
                        d.AttemptState.CRASHED, d.AttemptState.CANCELLED, d.AttemptState.SUPERSEDED,
                    }
                }
                protected_invocations = sorted({
                    s.invocation_key for s in full_snap.stages
                    if s.attempt_id in active_attempts
                    or s.state not in TERMINAL_STAGES
                    or not s.termination_confirmed
                    or s.release_pending
                })
                prune_remote(keep_last=4, keep_failed=True, protected_invocations=protected_invocations)

    def _release(self, item: d.OutboxItem, snapshot: d.AuthoritySnapshot, stage: d.StageRun) -> bool:
        proof = item.payload.get("proof")
        if not isinstance(proof, d.ReleaseProof) or item.payload.get("reservation") != stage.reservation_ref:
            raise _unknown("Release action lacks the committed reservation and proof")
        if not stage.termination_confirmed or stage.reservation_ref is None or stage.boundary is None:
            raise _unknown("Release requires confirmed stage termination and custody")
        leases.require_release_proof(stage, proof, snapshot.store_incarnation_id)
        plan = self._boundary_plan(snapshot, stage, proof.fence)
        if not (self._teardown(plan, stage.boundary) and self._free(
            stage.reservation_ref, proof, bind=proof.never_spawned,
        )):
            return False
        inv_cache = getattr(self.service.compute, "invalidate_host_cache", None)
        route_fn = getattr(self.service.compute, "route_for", None)
        if callable(inv_cache):
            routed_host = route_fn(stage.invocation_key) if callable(route_fn) else None
            if routed_host and routed_host != "local":
                inv_cache(routed_host)
        if stage.release_pending:
            _require_receipt(self.service.record_stage_custody(d.StageCustodyUpdate(
                stage.invocation_key, proof.fence, "supervisor:release:" + item.key.action_id, release=proof,
            ), self.access))
        self._last_progress.pop(stage.invocation_key, None)
        self._last_progress_at.pop(stage.invocation_key, None)
        if self._stage_files is not None and stage.state in {d.StageState.SUCCEEDED, d.StageState.REUSED}:
            self._pending_stage_prune = True
        # Keep the 16 fixed launch shard lock files in place to avoid POSIX unlink/recreate inode races.
        return True

    def _teardown(self, plan: d.BoundaryPlan, boundary: d.BoundaryRef) -> bool:
        isolation = self.service.isolation
        if isolation is None:
            raise _unknown("Release requires an isolation provider")
        try:
            teardown = isolation.destroy(boundary, plan.fence)
        except ProtocolError as error:
            if (error.code != ErrorCode.EXECUTION_UNKNOWN or type(isolation) is not ProfileIsolationProvider
                    or plan.request != d.IsolationRequest(resources=plan.request.resources)):
                raise
            # L0 has no physical boundary. Restore its local handle on reopen.
            recovered = isolation.prepare(plan, self._boundary_key(plan))
            if recovered.ref != boundary:
                raise _unknown("Recovered L0 boundary does not match the grant") from error
            teardown = isolation.destroy(boundary, plan.fence)
        return teardown.ref == boundary and teardown.destroyed

    def _free(self, reservation: d.ReservationRef, proof: d.ReleaseProof, *, bind: bool) -> bool:
        allocator = self.service.allocator
        if allocator is None:
            raise _unknown("Release requires a resource allocator")
        # The local allocator ordinarily binds through launch. An invocation
        # prevented from spawning still needs a reservation binding for release.
        bind_execution = getattr(allocator, "bind_execution", None)
        if bind and bind_execution is not None and allocator.reconcile(reservation).state != "RELEASED":
            bind_execution(reservation, proof.invocation_key, proof.fence)
        released = allocator.release(reservation, proof)
        return released.ref == reservation and released.released

    def _observe(
        self, stage: d.StageRun, observed: d.ExecutionObservation, *,
        evidence_override: d.StageEvidence | None = None,
    ) -> d.StageRun:
        evidence = evidence_override if evidence_override is not None else d.StageEvidence()
        artifacts = ()
        if self._stage_files is not None:
            expected_ep = (
                self._expected_score_endpoint(stage)
                if stage.role == "score" and observed.state == d.StageState.SUCCEEDED
                else None
            )
            observed, artifacts = self._stage_files.settle(
                stage, observed, self.access,
                expected_endpoint=expected_ep,
                log_path=self._process_log_path(stage),
            )
            if stage.state == observed.state == d.StageState.EXITED:
                return stage
            settle_err = self._stage_files.pop_settlement_error(stage.invocation_key)
            if settle_err:
                merged_ckpt = dict(evidence.external_checkpoint or {})
                merged_ckpt["settlement_error"] = settle_err
                evidence = replace(evidence, external_checkpoint=merged_ckpt)
        if observed.state in TERMINAL_STAGES and self._evidence is not None and evidence_override is None:
            evidence = self._evidence(observed)
        if (observed.state == d.StageState.SUCCEEDED and evidence == d.StageEvidence()
                and self._stage_files is not None):
            evidence = self._stage_files.collect_stage_evidence(stage, observed, artifacts, self.access)
        if artifacts:
            evidence = replace(
                evidence,
                artifact_refs=tuple(dict.fromkeys((*evidence.artifact_refs, *artifacts))),
            )
        if observed.timed_out:
            merged_ckpt = dict(evidence.external_checkpoint or {})
            merged_ckpt["timed_out"] = True
            if self._stage_files is not None and "last_progress" not in merged_ckpt:
                with suppress(Exception):
                    last_prog = self._stage_files.read_live_progress(
                        stage, log_path=self._process_log_path(stage),
                    )
                    if isinstance(last_prog, Mapping) and last_prog:
                        merged_ckpt["last_progress"] = dict(last_prog)
                        if last_prog.get("step") is not None:
                            merged_ckpt.setdefault("step", last_prog["step"])
                        if last_prog.get("total_steps") is not None:
                            merged_ckpt.setdefault("total_steps", last_prog["total_steps"])
            evidence = replace(evidence, external_checkpoint=merged_ckpt)
        if observed.state in TERMINAL_STAGES and observed.elapsed_s is not None and stage.spec is not None:
            hours = observed.elapsed_s * stage.spec.resources.accelerator_count / 3600
            evidence = replace(evidence, device_hours_spent=max(evidence.device_hours_spent, hours))
        # A runner may legitimately cross RUNNING → UNKNOWN → RUNNING more
        # than once. Each observed transition gets its own authority receipt.
        identity = d.content_digest((stage.invocation_key, stage.execution_fence, stage.observation_rev,
                                     stage.state, observed.state))
        update = d.StageUpdate(observed, "supervisor:observe:" + identity, evidence)
        receipt = self.service.observe_stage(update, self.access)
        _require_receipt(receipt)
        return receipt.response["stage"]

    def _accept_observation(
        self, stage: d.StageRun, observed: d.ExecutionObservation, *,
        evidence: d.StageEvidence | None = None,
    ) -> tuple[d.StageRun, int]:
        state = d.StageState
        if observed.invocation_key != stage.invocation_key or observed.fence != stage.execution_fence:
            raise _unknown("Runner observation does not bind the committed stage")
        if observed.state == stage.state:
            if observed.ref is not None and stage.native_handle and d.to_wire(observed.ref) != stage.native_handle:
                raise _unknown("Runner identity changed for the same stage")
            return stage, 0
        if observed.state == state.STARTING and stage.state in {state.RUNNING, state.UNKNOWN}:
            return stage, 0
        intermediate = None
        if observed.state == state.CRASHED and stage.state != state.UNKNOWN:
            intermediate = state.UNKNOWN
        elif stage.state == state.GRANTED and observed.state not in {state.STARTING, state.UNKNOWN}:
            intermediate = state.STARTING if observed.ref else state.UNKNOWN
        count = 0
        if intermediate is not None:
            stage = self._observe(stage, d.ExecutionObservation(observed.invocation_key, observed.fence,
                                                                intermediate, observed.ref))
            count += 1
        return self._observe(stage, observed, evidence_override=evidence), count + 1

    def _reconcile(self, stage: d.StageRun) -> tuple[d.StageRun, int]:
        compute = self.service.compute
        if compute is None:
            raise _unknown("Execution reconciliation requires a compute backend")
        if not stage.native_handle and self._journal.get("launch", stage.invocation_key) == "PREPARING":
            with self._launch_lock(stage):
                if self._journal.get("launch", stage.invocation_key) == "PREPARING":
                    return self._prepared_exit(stage)
        return self._accept_observation(stage, compute.reconcile(self._lookup(stage)))

    def _all_pending(self, incarnation: str) -> tuple:
        limit = self._outbox_limit
        while True:
            items = self.authority.pending_outbox(self.access, expected_incarnation=incarnation, limit=limit)
            if len(items) < limit:
                return items
            limit *= 2

    def recovery_targets(self) -> tuple[d.StageRun, ...]:
        snapshot = self._snapshot()
        if snapshot.reconciliation_required:
            raise _unknown("Reconcile restored authority first")
        pending = {item.subject_id for item in self._all_pending(snapshot.store_incarnation_id)
                   if item.kind == "release_stage"}
        return tuple(stage for stage in snapshot.stages if stage.execution_fence
                     and stage.execution_fence.store_incarnation_id == snapshot.store_incarnation_id
                     and (stage.state not in TERMINAL_STAGES or stage.invocation_key in pending))

    def recover_local_execution(self, invocation_key: str, *, cancel: bool = False) -> d.StageRun:
        """Reconcile one invocation and drain its physical release while the listener is stopped."""
        snapshot = self._snapshot()
        stage = next((row for row in snapshot.stages if row.invocation_key == invocation_key), None)
        if (snapshot.reconciliation_required or stage is None or stage.execution_fence is None
                or stage.execution_fence.store_incarnation_id != snapshot.store_incarnation_id):
            raise _unknown("No recovery target in the current authority incarnation")
        recovered = stage
        if recovered.state not in TERMINAL_STAGES:
            compute = self.service.compute
            if not isinstance(compute, LocalProcessBackend) and not callable(getattr(compute, "launch_prepared", None)):
                raise _unknown("Recovery needs the local process custody journal")
            lookup = self._lookup(recovered)
            if cancel and lookup.native_ref is not None:
                receipt = compute.cancel(lookup.native_ref, lookup.fence)
                if recovered.cancel_requested and receipt.requested and receipt.delivered:
                    _require_receipt(self.service.record_stage_custody(d.StageCustodyUpdate(
                        recovered.invocation_key, lookup.fence, "supervisor:cancel:" + recovered.invocation_key,
                        cancellation=replace(receipt, termination_confirmed=False),
                    ), self.access))
            recovered, _ = self._reconcile(recovered)
        if recovered.state in TERMINAL_STAGES:
            latest = self._snapshot()
            for item in self._all_pending(latest.store_incarnation_id):
                if item.kind != "release_stage" or item.subject_id != invocation_key or item.study_id is None:
                    continue
                scoped = self._snapshot(item.study_id)
                current = next((row for row in scoped.stages if row.invocation_key == invocation_key), recovered)
                if self._release(item, scoped, current) and not self.authority.acknowledge_outbox(
                    self.access, item.key, expected_incarnation=scoped.store_incarnation_id,
                ):
                    raise _unknown("Authority did not acknowledge the recovered release action")
            refreshed = self._snapshot()
            recovered = next((row for row in refreshed.stages if row.invocation_key == invocation_key), recovered)
        return recovered

    def _observe_active(
        self, incarnation: str, errors: list[str], *, snapshot: d.AuthoritySnapshot | None = None,
    ) -> int:
        if snapshot is None:
            snapshot = self._snapshot()
        if snapshot.store_incarnation_id != incarnation or snapshot.reconciliation_required:
            return 0
        count = 0
        for stage in snapshot.stages:
            if stage.termination_confirmed:
                continue
            if stage.state not in leases.OCCUPIED_STAGES or stage.state == d.StageState.GRANTED:
                continue
            if stage.execution_fence is None or stage.execution_fence.store_incarnation_id != incarnation:
                continue
            # Cancellation will finish the deterministic no-spawn path.
            if self._journal.get("launch", stage.invocation_key) == "suppressed":
                continue
            try:
                reconciled_stage, observed = self._reconcile(stage)
                count += observed
                if reconciled_stage.state == d.StageState.RUNNING and self._stage_files is not None:
                    live_progress = self._stage_files.read_live_progress(
                        reconciled_stage, log_path=self._process_log_path(reconciled_stage),
                    )
                    if live_progress:
                        if (
                            reconciled_stage.spec is not None
                            and reconciled_stage.spec.timeout_s is not None
                            and reconciled_stage.started_at_utc is not None
                        ):
                            t_limit = float(reconciled_stage.spec.timeout_s)
                            elapsed_now = max(
                                0.0, (self._utcnow() - reconciled_stage.started_at_utc).total_seconds(),
                            )
                            rem_timeout = max(0.0, t_limit - elapsed_now)
                            raw_eta_val = live_progress.get("eta_s")
                            step_num = live_progress.get("step")
                            tot_num = live_progress.get("total_steps")
                            past_warmup = t_limit < 600.0 or elapsed_now >= 120.0 or (
                                type(step_num) in (int, float)
                                and type(tot_num) in (int, float)
                                and float(tot_num) > 0
                                and (float(step_num) >= 20 or float(step_num) >= 0.05 * float(tot_num))
                            )
                            if (
                                past_warmup
                                and type(raw_eta_val) in (int, float)
                                and isfinite(float(raw_eta_val))
                                and float(raw_eta_val) > 0.0
                                and float(raw_eta_val) > rem_timeout * 0.90
                            ):
                                eta_f = float(raw_eta_val)
                                live_progress["timeout_risk"] = True
                                live_progress["timeout_s"] = round(t_limit, 1)
                                live_progress["elapsed_s"] = round(elapsed_now, 1)
                                live_progress["remaining_timeout_s"] = round(rem_timeout, 1)
                                live_progress["projected_overrun_s"] = round(max(0.0, eta_f - rem_timeout), 1)
                                live_progress["recommended_timeout_s"] = int(
                                    ceil((elapsed_now + eta_f) * 1.25 / 600.0) * 600
                                )
                            else:
                                live_progress["timeout_risk"] = False
                                live_progress["projected_overrun_s"] = 0.0
                                live_progress["recommended_timeout_s"] = None
                        inv_key = reconciled_stage.invocation_key
                        stable_progress = {
                            k: v for k, v in live_progress.items()
                            if k not in {"last_log_age_s", "elapsed_s", "remaining_timeout_s", "projected_overrun_s"}
                        }
                        prog_digest = d.content_digest(stable_progress)
                        now_prog = time.monotonic()
                        prev_at = self._last_progress_at.get(inv_key)
                        at_end = (
                            live_progress.get("step") is not None
                            and live_progress.get("step") == live_progress.get("total_steps")
                        )
                        if (
                            self._last_progress.get(inv_key) != prog_digest
                            and (prev_at is None or at_end or (now_prog - prev_at) >= self._progress_interval_s)
                        ):
                            self._observe(
                                reconciled_stage,
                                d.ExecutionObservation(
                                    inv_key,
                                    reconciled_stage.execution_fence,
                                    d.StageState.RUNNING,
                                    self._lookup(reconciled_stage).native_ref,
                                    progress=live_progress,
                                ),
                            )
                            self._last_progress[inv_key] = prog_digest
                            self._last_progress_at[inv_key] = now_prog
            except Exception as error:  # noqa: BLE001 — keep unknown execution occupancy available for reconciliation
                errors.append(f"Observe stage {stage.invocation_key}: {error}")
        return count

    def publication_preview(self, study: d.Study, target: str) -> d.JSONMap:
        if self.publications is None:
            return {}
        jobs = [job for job in self.publications.jobs(study.namespace_id)
                if job.draft.study_id == study.study_id and job.draft.phase == PublicationPhase.POST_RUN
                and target in {job.draft.target.connector_id, job.key.action_id}
                and job.status in {PublicationStatus.AWAITING_APPROVAL, PublicationStatus.APPROVED}]
        if len(jobs) != 1:
            return {}
        job, = jobs
        return {"action_id": job.key.action_id, "draft": d.to_wire(job.draft),
                "draft_digest": job.draft.digest, "content_sha256": job.draft.content_ref.sha256}

    def _publish(self, item: d.OutboxItem, snapshot: d.AuthoritySnapshot) -> bool:
        if self.publications is None:
            return False
        if item.kind == "publish" and (draft := item.payload.get("draft")) is not None:
            if not isinstance(draft, PublicationDraft):
                fields = dict(draft)
                fields.setdefault("study_id", item.study_id)
                target_raw = dict(fields["target"])
                target_raw.setdefault("namespace_id", item.namespace_id)
                fields["target"] = d.PublicationTarget(**target_raw)
                fields["preview"] = PublicationPreview(**fields["preview"])
                fields["content_ref"] = d.ArtifactRef(**fields["content_ref"])
                fields["phase"] = PublicationPhase(fields["phase"])
                if "attachments" in fields and fields["attachments"] is not None:
                    fields["attachments"] = tuple(dict(row) for row in fields["attachments"])
                draft = PublicationDraft(**fields)
            if draft.target.namespace_id != item.namespace_id or draft.study_id != item.study_id:
                raise _unknown("Publication draft differs from its authority scope")
            self.publications.enqueue(draft, item.key)
            self._pub_dirty = True
            return True
        obligation = None
        key = item.payload.get("publication_key")
        if key is None:
            obligation = next((row for row in snapshot.obligations if row.obligation_id == item.subject_id), None)
            if obligation is not None and obligation.receipt is not None and obligation.receipt.accepted:
                key = obligation.receipt.payload.get("publication_key", obligation.envelope.context.get("action_id"))
        if key is None:
            key = item.subject_id
        key = key if isinstance(key, d.ActionKey) else d.ActionKey(key)
        job = self.publications.get(item.namespace_id, key)
        if job.draft.study_id != item.study_id:
            raise _unknown("Publication action differs from its approval scope")
        if obligation is not None and obligation.kind == "publish" and job.status == PublicationStatus.PUBLISHED:
            if not job.receipt or not job.approval_ref:
                return False
            self.service.record_publication(item.subject_id, key.action_id, job.draft.digest, job.receipt, self.access)
        if job.status in {PublicationStatus.PARTIAL, PublicationStatus.CONFLICT}:
            # PublicationOutbox owns the durable terminal failure evidence.
            _LOG.warning("Publication %s settled as %s: %s", key.action_id, job.status, job.reason)
        return job.status in {PublicationStatus.PUBLISHED, PublicationStatus.PARTIAL, PublicationStatus.CONFLICT}

    def _drain_publications(self) -> tuple[str, ...]:
        try:
            publisher = self.service.publisher
            if isinstance(publisher, FencedPublisher):
                if Path(publisher.outbox.path).resolve() != Path(self.publications.path).resolve():
                    raise ValueError("The fenced publisher uses a different outbox")
                publisher = publisher.inner
            drained = self.publications.drain(self.access.namespace_id, publisher)
            if not drained:
                self._pub_idle_sig = self._pub_file_sig(self.publications)
            else:
                self._pub_idle_sig = None
            return tuple(f"Publication {job.key.action_id}: {job.reason}"
                         for job in drained
                         if job.reason)
        except Exception as error:  # noqa: BLE001 — preserve publication write fencing and retryable readbacks
            self._pub_idle_sig = None
            return (f"Publication outbox: {error}",)
