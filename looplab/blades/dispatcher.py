"""Event fan-out, timer delivery, and bounded execution of blade work."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import logging
from time import monotonic
from typing import TypeVar

from looplab.protocol.dto import (
    AcceptanceReceipt, AuthorityEvent, BladeSelection, FrozenManifest, JSONMap, ObligationState,
    PolicySnapshot, TaskEnvelope, Trigger, content_digest,
)
from looplab.protocol.errors import ProtocolError

from .registry import (
    CRON, EVERY_NODES, EVERY_SECONDS, MANUAL, Cron, SQLiteBladeRegistry,
    _TIMEOUT_REASON, _WORKER_CAPACITY_REASON, compile_enforcement, invalid,
)


@dataclass(frozen=True, slots=True)
class BladeDelivery:
    selection: BladeSelection
    event_id: str
    correlation_id: str
    state: ObligationState
    receipt: AcceptanceReceipt
    holds_transition: bool = False
    fallback: str | None = None
    emitted: tuple[AuthorityEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class DispatchReport:
    blocking: tuple[BladeDelivery, ...] = ()
    background: tuple[asyncio.Task[BladeDelivery], ...] = ()
    blocking_ms: float = 0.0
    dropped: str | None = None

    @property
    def allowed(self) -> bool:
        return self.dropped is None and not any(delivery.holds_transition for delivery in self.blocking)


@dataclass(slots=True)
class _Circuit:
    tokens: float
    updated_at: float
    consecutive_timeouts: int = 0


@dataclass(frozen=True, slots=True)
class _DeliveryInput:
    event: AuthorityEvent
    policy: PolicySnapshot
    trigger: Trigger
    digest: str
    blocking: Mapping[str, bool]
    available: Mapping[str, FrozenManifest] = field(repr=False)


_compile = lru_cache(maxsize=256)(compile_enforcement)
_cron = lru_cache(maxsize=256)(Cron.parse)
_logger = logging.getLogger(__name__)
_TIMEOUT_THRESHOLD = 3
_MINUTE = timedelta(minutes=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_Key = tuple[object, ...]
_Value = TypeVar("_Value")


class BladeDispatcher:
    """One event-loop consumer. The host supplies authority events and clock ticks.

    Background delivery never owns a transition. A caller that requests a
    named barrier gets its verdict before proceeding. Emissions are extension
    events carrying the originating namespace, visibility and chain identity.
    """

    max_hop_depth = 8

    def __init__(
        self, registry: SQLiteBladeRegistry, *, clock: Callable[[], float] = monotonic,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc), max_pending: int = 256,
    ) -> None:
        if type(max_pending) is not int or max_pending < 1:
            raise invalid("Dispatcher capacity must be positive")
        self.registry = registry
        self._clock = clock
        self._utcnow = utcnow
        self._max_pending = max_pending
        self._pending: dict[_Key, asyncio.Task[BladeDelivery]] = {}
        self._coalescing: dict[_Key, asyncio.Task[BladeDelivery]] = {}
        self._completed: OrderedDict[_Key, BladeDelivery] = OrderedDict()
        self._attempts: OrderedDict[_Key, int] = OrderedDict()
        self._evidence: OrderedDict[_Key, AcceptanceReceipt] = OrderedDict()
        self._circuits: dict[BladeSelection, _Circuit] = {}
        self._timers: set[_Key] = set()

    async def dispatch(
        self, event: AuthorityEvent, policy: PolicySnapshot, *, context: JSONMap | None = None,
        transition: str | None = None,
    ) -> DispatchReport:
        if type(event.hop_depth) is not int or not 0 <= event.hop_depth <= self.max_hop_depth:
            return DispatchReport(dropped="hop_depth")
        if not event.event_id or not event.namespace_id or event.study_id != policy.revision.study_id or (
            event.protocol_rev not in (None, policy.revision.protocol_rev)
        ):
            raise invalid("Authority event does not bind the policy scope and revision")
        event_type = event.event_type
        if event_type == "run_finished" and event.payload.get("outcome") == "COMPLETED":
            event_type = "study.completed"
        event = replace(
            event, event_type=event_type, protocol_rev=policy.revision.protocol_rev,
            correlation_id=event.correlation_id or event.event_id,
        )
        values = {**event.payload, **(context or {})}
        subject = values.get("subject_id", event.study_id)
        if subject is not None and type(subject) is not str:
            raise invalid("A blade subject ID must be a string")
        trigger = Trigger(event.event_type, event.namespace_id, event.study_id, subject, values)
        matches = self.registry.match(trigger, policy)
        blocking = {
            manifest.blade_id: self._is_gate(manifest, values, transition)
            for manifest in matches
        }
        explicit = values.get("input_digest")
        digest = content_digest((subject, explicit if type(explicit) is str and explicit
                                 else (event.event_type, values)))
        delivered = _DeliveryInput(event, policy, trigger, digest, blocking,
                                   {manifest.blade_id: manifest for manifest in matches})

        tasks: dict[str, asyncio.Task[BladeDelivery]] = {}
        # Schedule in dependency order. A dependent awaits only tasks admitted
        # on this event, or uses previously verified, current evidence.
        priority = {name for name, gate in blocking.items() if gate}
        frontier = list(priority)
        while frontier:
            for name in self._dependencies(delivered.available[frontier.pop()]):
                if name in delivered.available and name not in priority:
                    priority.add(name)
                    frontier.append(name)
        pending = sorted(matches, key=lambda manifest: (manifest.blade_id not in priority, manifest.blade_id))
        while pending:
            remaining = []
            for manifest in pending:
                deps = self._dependencies(manifest)
                if any(dep in delivered.available and dep not in tasks for dep in deps) or (
                    manifest.blade_id not in priority and not priority.issubset(tasks)
                ):
                    remaining.append(manifest)
                    continue
                tasks[manifest.blade_id] = self._schedule(
                    manifest, delivered, tuple(tasks[dep] for dep in deps if dep in tasks),
                )
            if len(remaining) == len(pending):
                raise invalid("Active blade dependencies contain a cycle")
            pending = remaining
        gates = tuple(task for key, task in tasks.items() if blocking[key])
        background = tuple(task for key, task in tasks.items() if not blocking[key])
        if not gates:
            return DispatchReport(background=background)
        start = self._clock()
        verdicts = await asyncio.gather(*(asyncio.shield(task) for task in gates))
        return DispatchReport(tuple(verdicts), background, max(0, (self._clock() - start) * 1000))

    @staticmethod
    def _is_gate(manifest: FrozenManifest, context: JSONMap, transition: str | None) -> bool:
        if transition not in manifest.blocks:
            return False
        return _compile(manifest.enforcement)(context)

    @staticmethod
    def _dependencies(manifest: FrozenManifest) -> tuple[str, ...]:
        return tuple(dep["blade"] for dep in manifest.manifest["depends_on"])

    @staticmethod
    def _scope(delivered: _DeliveryInput) -> tuple[str, str | None, int]:
        return delivered.event.namespace_id, delivered.event.study_id, delivered.policy.revision.protocol_rev

    @staticmethod
    def _selection(manifest: FrozenManifest) -> BladeSelection:
        return BladeSelection(manifest.blade_id, manifest.version)

    def _evidence_key(self, selection: BladeSelection, delivered: _DeliveryInput) -> _Key:
        return (*self._scope(delivered), selection, delivered.digest)

    def _schedule(
        self, manifest: FrozenManifest, delivered: _DeliveryInput,
        dependencies: tuple[asyncio.Task[BladeDelivery], ...],
    ) -> asyncio.Task[BladeDelivery]:
        event, trigger = delivered.event, delivered.trigger
        selection = self._selection(manifest)
        gate = delivered.blocking[manifest.blade_id]
        fields = manifest.manifest["delivery"]["coalesce_by"]
        coalesce_values = {
            **trigger.context, "subject_id": trigger.subject_id, "input_digest": delivered.digest,
            "version": manifest.version, "event_type": event.event_type, "correlation_id": event.correlation_id,
            "namespace_id": event.namespace_id, "study_id": event.study_id,
        }
        key = (*self._scope(delivered), selection, manifest.enforcement, gate, event.visibility_class)
        event_key = (*key, "event", event.event_id, delivered.digest)
        if event_key in self._completed:
            return asyncio.create_task(self._return(self._completed[event_key]))
        if event_key in self._pending:
            return self._pending[event_key]

        coalesce_key = None
        if fields and all(field in coalesce_values and coalesce_values[field] is not None for field in fields):
            values = tuple(coalesce_values[field] for field in fields)
            # Gates can coalesce only for the same frozen inputs.
            coalesce_key = (*key, content_digest(values), delivered.digest if gate else None)
            if coalesce_key in self._coalescing:
                return self._coalescing[coalesce_key]
        if len(self._pending) >= self._max_pending:
            return asyncio.create_task(self._return(self._fallback(
                manifest, delivered, ObligationState.NEEDS_BACKFILL, "Dispatcher capacity reached", gate=gate,
            )))
        task = asyncio.create_task(self._deliver(manifest, delivered, dependencies, gate, event_key))
        self._pending[event_key] = task
        if coalesce_key is not None:
            self._coalescing[coalesce_key] = task

        def done(finished: asyncio.Task[BladeDelivery]) -> None:
            self._pending.pop(event_key, None)
            if coalesce_key is not None:
                self._coalescing.pop(coalesce_key, None)
            if finished.cancelled():
                return
            error = finished.exception()
            if error is not None:
                _logger.error("Delivery failed for blade %s on event %s", selection.blade_id, event.event_id,
                              exc_info=error)
                return
            result = finished.result()
            if result.state in {ObligationState.SATISFIED, ObligationState.FAILED}:
                self._remember(self._completed, event_key, result)

        task.add_done_callback(done)
        return task

    @staticmethod
    async def _return(delivery: BladeDelivery) -> BladeDelivery:
        return delivery

    def _remember(self, ledger: OrderedDict[_Key, _Value], key: _Key, value: _Value) -> None:
        ledger[key] = value
        ledger.move_to_end(key)
        if len(ledger) > self._max_pending * 16:
            ledger.popitem(last=False)

    def _permit(self, selection: BladeSelection, manifest: FrozenManifest) -> _Circuit | None:
        rate = manifest.manifest["delivery"]["rate_limit"]
        now = self._clock()
        state = self._circuits.setdefault(selection, _Circuit(rate["burst"], now))
        if now > state.updated_at:
            state.tokens = min(rate["burst"], state.tokens + (now - state.updated_at) * rate["per_s"])
            state.updated_at = now
        if state.tokens < 1:
            return None
        state.tokens -= 1
        return state

    def reset_circuit(self, selection: BladeSelection) -> None:
        """Allow the host to retry after diagnosing a failed adapter."""
        self.registry.resolve(selection)
        circuit = self._circuits.get(selection)
        if circuit is not None:
            # Earlier in-flight attempts can still finish against their old circuit.
            self._circuits[selection] = replace(circuit, consecutive_timeouts=0)

    async def _deliver(
        self, manifest: FrozenManifest, delivered: _DeliveryInput,
        dependencies: tuple[asyncio.Task[BladeDelivery], ...], gate: bool, event_key: _Key,
    ) -> BladeDelivery:
        """Check dependencies, admit one attempt, and settle its delivery."""
        selection = self._selection(manifest)
        deadline = self._clock() + manifest.manifest["timeout"]["total_s"]
        evidence = await self._dependency_evidence(manifest, delivered, dependencies, deadline, gate=gate)
        if isinstance(evidence, BladeDelivery):
            return evidence

        circuit = self._circuits.get(selection)
        if circuit is not None and circuit.consecutive_timeouts >= _TIMEOUT_THRESHOLD:
            return self._fallback(manifest, delivered, ObligationState.NEEDS_BACKFILL,
                                  "Blade circuit is open", gate=gate)
        attempts = self._attempts.get(event_key, 0)
        if attempts >= manifest.manifest["delivery"]["max_attempts"]:
            return self._fallback(manifest, delivered, ObligationState.NEEDS_BACKFILL,
                                  "Blade delivery attempt limit reached", gate=gate)
        circuit = self._permit(selection, manifest)
        if circuit is None:
            return self._fallback(manifest, delivered, ObligationState.RETRY_WAIT,
                                  "Blade delivery rate limit reached", gate=gate)

        envelope = self._envelope(manifest, delivered, evidence)
        start = self._clock()
        remaining = deadline - start
        if remaining <= 0:
            return self._fallback(manifest, delivered, ObligationState.NEEDS_BACKFILL,
                                  "Blade delivery deadline exceeded", gate=gate)
        attempt = attempts + 1
        self._remember(self._attempts, event_key, attempt)
        try:
            receipt = await asyncio.wait_for(
                asyncio.to_thread(self.registry.execute, manifest, envelope, timeout_s=remaining),
                remaining,
            )
        except TimeoutError:
            receipt = AcceptanceReceipt(False, retryable=True, reason=_TIMEOUT_REASON)
        latency = max(0, (self._clock() - start) * 1000)
        self.registry._record_utility(
            selection, f"{envelope.obligation_id}:{attempt}", self._utcnow().timestamp(),
            caught=False, false_alarm=False, labeled=0, latency_ms=latency, usd=receipt.payload.get("usd", 0),
        )
        retry_state = self._retry_state(circuit, receipt)
        if retry_state is not None:
            return self._fallback(manifest, delivered, retry_state, receipt.reason, gate=gate)
        if gate and receipt.accepted and not receipt.evidence_ref:
            return self._fallback(manifest, delivered, ObligationState.NEEDS_BACKFILL,
                                  "A gate requires accepted evidence", gate=True)
        return await self._complete_delivery(manifest, delivered, receipt, gate=gate)

    async def _dependency_evidence(
        self, manifest: FrozenManifest, delivered: _DeliveryInput,
        dependencies: tuple[asyncio.Task[BladeDelivery], ...], deadline: float, *, gate: bool,
    ) -> dict[str, str | None] | BladeDelivery:
        """Collect evidence for the current inputs, or produce a dependency fallback."""
        needs = self._dependencies(manifest)
        if not needs:
            return {}
        fresh: dict[BladeSelection, AcceptanceReceipt] = {}
        if dependencies:
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*(asyncio.shield(task) for task in dependencies)),
                    max(0, deadline - self._clock()),
                )
            except TimeoutError:
                return self._fallback(manifest, delivered, ObligationState.NEEDS_BACKFILL,
                                      "Blade dependency deadline exceeded", gate=gate)
            fresh = {result.selection: result.receipt for result in results}
        active = {
            blade.blade_id: self._selection(blade)
            for blade in self.registry.active(delivered.event.namespace_id, delivered.policy)
        }
        evidence = {}
        for dep in needs:
            selected = active.get(dep)
            receipt = self._evidence.get(self._evidence_key(selected, delivered)) if selected is not None else None
            if receipt is None or selected in fresh and not fresh[selected].accepted:
                return self._fallback(manifest, delivered, ObligationState.NEEDS_BACKFILL,
                                      f"Current dependency evidence is unavailable for {dep}", gate=gate)
            evidence[dep] = receipt.evidence_ref
        return evidence

    def _envelope(
        self, manifest: FrozenManifest, delivered: _DeliveryInput, dependency_evidence: Mapping[str, str | None],
    ) -> TaskEnvelope:
        """Build the adapter input and its stable action ID for all attempt retries."""
        event = delivered.event
        event_context = {
            **delivered.trigger.context, "event_id": event.event_id, "event_type": event.event_type,
            "blade_id": manifest.blade_id,
            "subject_id": delivered.trigger.subject_id, "namespace_id": event.namespace_id,
            "study_id": event.study_id, "causation_id": event.causation_id,
            "correlation_id": event.correlation_id, "hop_depth": event.hop_depth,
            "dependency_evidence": dependency_evidence, "enforcement": manifest.enforcement,
            "blade_lifecycle": manifest.manifest["lifecycle"],
            "execution_limits": {"timeout_s": manifest.manifest["timeout_s"],
                                 "budget_usd": manifest.manifest["budget_usd"]},
        }
        action_id = content_digest((
            self._scope(delivered), self._selection(manifest), event.event_id, delivered.digest,
        ))
        return TaskEnvelope(
            f"blade:{action_id}", delivered.digest, delivered.policy.revision.protocol_rev,
            manifest.manifest.get("output_schema_ref", manifest.manifest_digest), event_context,
        )

    @staticmethod
    def _retry_state(circuit: _Circuit, receipt: AcceptanceReceipt) -> ObligationState | None:
        """Update the timeout streak and classify recoverable receipts."""
        if receipt.reason == _TIMEOUT_REASON:
            circuit.consecutive_timeouts += 1
            if circuit.consecutive_timeouts >= _TIMEOUT_THRESHOLD:
                return ObligationState.NEEDS_BACKFILL
            return ObligationState.RETRY_WAIT
        if circuit.consecutive_timeouts < _TIMEOUT_THRESHOLD and receipt.reason != _WORKER_CAPACITY_REASON:
            circuit.consecutive_timeouts = 0
        if receipt.needs_backfill:
            return ObligationState.NEEDS_BACKFILL
        return ObligationState.RETRY_WAIT if receipt.retryable else None

    async def _complete_delivery(
        self, manifest: FrozenManifest, delivered: _DeliveryInput, receipt: AcceptanceReceipt, *, gate: bool,
    ) -> BladeDelivery:
        """Publish current evidence and dispatch validated extension events."""
        event = delivered.event
        selection = self._selection(manifest)
        # A shadow outcome can inform telemetry only. It cannot emit live events
        # or satisfy another blade's declared dependency.
        shadow = manifest.manifest["lifecycle"] == "shadow"
        try:
            emitted = () if shadow else self._emissions(manifest, delivered, receipt)
        except ProtocolError as error:
            return self._fallback(manifest, delivered, ObligationState.NEEDS_BACKFILL, str(error), gate=gate)
        evidence_key = self._evidence_key(selection, delivered)
        if receipt.accepted and receipt.evidence_ref and not shadow:
            self._remember(self._evidence, evidence_key, receipt)
        else:
            self._evidence.pop(evidence_key, None)
        child_context = {
            name: delivered.trigger.context[name]
            for name in ("preset", "domain", "subject_kind") if name in delivered.trigger.context
        }
        for child in emitted:
            await self.dispatch(child, delivered.policy, context=child_context)
        return BladeDelivery(selection, event.event_id, event.correlation_id,
                             ObligationState.SATISFIED if receipt.accepted else ObligationState.FAILED,
                             receipt, gate and not receipt.accepted, emitted=emitted)

    def _fallback(
        self, manifest: FrozenManifest, delivered: _DeliveryInput, state: ObligationState, reason: str, *, gate: bool,
    ) -> BladeDelivery:
        action = manifest.manifest["fallback"]["action"]
        payload = {"fallback_reason": manifest.manifest["fallback"].get("reason")}
        receipt = AcceptanceReceipt(False, retryable=state == ObligationState.RETRY_WAIT,
                                    needs_backfill=state == ObligationState.NEEDS_BACKFILL, reason=reason,
                                    payload=payload)
        event = delivered.event
        return BladeDelivery(self._selection(manifest), event.event_id, event.correlation_id, state, receipt,
                             gate and action == "hold_transition", action)

    def _emissions(
        self, manifest: FrozenManifest, delivered: _DeliveryInput, receipt: AcceptanceReceipt,
    ) -> tuple[AuthorityEvent, ...]:
        event = delivered.event
        proposed = receipt.payload.get("events", ())
        if not isinstance(proposed, tuple) or len(proposed) > 32:
            raise invalid("A blade must return a bounded list of events")
        children = []
        for index, record in enumerate(proposed):
            if not isinstance(record, Mapping) or record.get("type") not in manifest.manifest["emits"]:
                raise invalid("Blade attempted to emit an undeclared event")
            payload = record.get("payload", {})
            if not isinstance(payload, Mapping):
                raise invalid("Blade event payload must be a mapping")
            if event.hop_depth == self.max_hop_depth:
                continue
            event_type = record["type"]
            try:
                digest = content_digest((event.event_id, manifest.manifest_digest, index, event_type, payload))
            except (TypeError, ValueError, RecursionError):
                raise invalid("Blade emitted a non-JSON event") from None
            children.append(AuthorityEvent(
                digest, event.namespace_id, event_type, f"blade:{manifest.blade_id}", payload,
                event.study_id, event.protocol_rev, authority_class="extension",
                visibility_class=event.visibility_class, created_at_utc=self._utcnow(),
                causation_id=event.event_id, correlation_id=event.correlation_id, hop_depth=event.hop_depth + 1,
            ))
        return tuple(children)

    async def drain(self) -> tuple[BladeDelivery, ...]:
        """Wait for the currently queued background tree to settle."""
        results = []
        while self._pending:
            pending = tuple(self._pending.values())
            results.extend(await asyncio.gather(*(asyncio.shield(task) for task in pending)))
        return tuple(results)

    async def manual(
        self, selection: BladeSelection, policy: PolicySnapshot, *, namespace_id: str, action_id: str,
        context: JSONMap | None = None,
    ) -> DispatchReport:
        if not action_id or not any(
            self._selection(row) == selection and row.manifest["on"]["manual"]
            for row in self.registry.active(namespace_id, policy)
        ):
            raise invalid("Manual trigger requires an active blade revision and an action ID")
        event = self._timer_event(MANUAL, selection, namespace_id, policy, action_id, {})
        return await self.dispatch(event, policy, context={**(context or {}), "blade_id": selection.blade_id})

    async def tick(
        self, policy: PolicySnapshot, *, namespace_id: str, now: datetime, study_started_at: datetime,
        settled_nodes: int = 0, context: JSONMap | None = None,
    ) -> tuple[DispatchReport, ...]:
        """Offer each timer's newest due window once. Cadence includes crossed windows."""
        if now.utcoffset() is None or study_started_at.utcoffset() is None:
            raise invalid("Blade clocks require timezone-aware datetimes")
        if type(settled_nodes) is not int or settled_nodes < 0:
            raise invalid("Settled nodes must be a nonnegative count")
        now = now.astimezone(timezone.utc)
        elapsed = now - study_started_at.astimezone(timezone.utc)
        if elapsed < timedelta(0):
            return ()
        reports = []
        for manifest in self.registry.active(namespace_id, policy):
            on = manifest.manifest["on"]
            due: dict[str, int] = {}
            if on.get("cron") and _cron(on["cron"]).matches(now):
                due[CRON] = (now - _EPOCH) // _MINUTE
            if on.get("every_s"):
                due[EVERY_SECONDS] = elapsed // timedelta(seconds=on["every_s"])
            if on.get("every_nodes"):
                due[EVERY_NODES] = settled_nodes // on["every_nodes"]
            selection = self._selection(manifest)
            for kind, window in due.items():
                values = {**(context or {}), "blade_id": selection.blade_id}
                trigger = Trigger(kind, namespace_id, policy.revision.study_id, policy.revision.study_id, values)
                if not self.registry.match(trigger, policy) or len(self._pending) >= self._max_pending:
                    continue
                scope = (namespace_id, policy.revision.study_id, policy.revision.protocol_rev, selection, kind)
                previous = self.registry.timer_watermark(namespace_id, policy, selection, kind)
                if window <= previous or scope in self._timers:
                    continue
                payload = {"window": window, "settled_nodes": settled_nodes}
                if kind != CRON:
                    payload["windows_elapsed"] = window - previous
                event = self._timer_event(kind, selection, namespace_id, policy, window, payload)
                report = await self.dispatch(event, policy, context=values)
                if report.background:
                    self._timers.add(scope)
                    for task in report.background:
                        task.add_done_callback(self._settle_timer(scope, policy, window))
                reports.append(report)
        return tuple(reports)

    def _settle_timer(
        self, scope: _Key, policy: PolicySnapshot, window: int,
    ) -> Callable[[asyncio.Task[BladeDelivery]], None]:
        namespace, _, _, selection, kind = scope

        def finish(task: asyncio.Task[BladeDelivery]) -> None:
            self._timers.discard(scope)
            if not task.cancelled() and task.exception() is None and task.result().state in {
                ObligationState.SATISFIED, ObligationState.FAILED,
            }:
                self.registry.claim_timer_window(namespace, policy, selection, kind, window)

        return finish

    def _timer_event(
        self, kind: str, selection: BladeSelection, namespace: str, policy: PolicySnapshot,
        occurrence: str | int, payload: JSONMap,
    ) -> AuthorityEvent:
        revision = policy.revision
        event_id = content_digest((kind, namespace, revision.study_id, revision.protocol_rev, selection, occurrence))
        return AuthorityEvent(event_id, namespace, kind, "blade-scheduler", payload, revision.study_id,
                              revision.protocol_rev, authority_class="extension", created_at_utc=self._utcnow())
