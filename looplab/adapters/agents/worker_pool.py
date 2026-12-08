"""Optional unprivileged wave executor with bounded provider and host admission."""

from argparse import ArgumentParser
from collections import Counter
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
import json
import logging
from pathlib import Path
import sys
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic

import psutil

from looplab.core.ports import AgentBackend
from looplab.protocol import dto as d
from looplab.protocol.commands import decode_value
from looplab.protocol.errors import ErrorCode, ProtocolError

from .exec_backend import BackendRegistry, ExecBackend, TERMINAL_AGENT_STATES, _valid_retry_delay, validate_invocation

_POLL = 0.02
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WaveMember(d.FrozenDTO):
    slot: int
    provider: str
    family: str
    model: str
    attempts: int
    observation: d.AgentObservation


@dataclass(frozen=True, slots=True)
class WaveManifest(d.FrozenDTO):
    wave: d.WaveRef
    order_digest: str
    quorum: int
    min_families: int
    state: str
    members: tuple[WaveMember, ...]
    synthesis: d.JSONMap = field(default_factory=dict)

    @property
    def ref(self) -> str:
        return "wave:" + d.content_digest(self)


Arbiter = Callable[[d.WaveOrder, tuple[WaveMember, ...]], d.JSONMap]


def _synthesize(order: d.WaveOrder, accepted: tuple[WaveMember, ...]) -> d.JSONMap:
    """Group equivalent outputs with source attribution and provider-family counts."""
    families = Counter(member.family for member in accepted)
    proposals: dict[str, tuple[d.JSONMap, list[int]]] = {}
    for member in accepted:
        output = member.observation.output
        _, sources = proposals.setdefault(d.content_digest(output), (output, []))
        sources.append(member.slot)
    return {
        "wave_id": order.wave_id, "families": dict(sorted(families.items())),
        "proposals": tuple({"output": output, "slots": tuple(slots)} for output, slots in proposals.values()),
    }


@dataclass(slots=True)
class _Provider:
    capacity: BoundedSemaphore
    resume_at: float = 0.0


@dataclass(slots=True)
class _Wave:
    action: d.ActionKey
    digest: str
    claim: d.ClaimToken
    slot_count: int
    receipt: d.WaveReceipt
    cancelled: Event = field(default_factory=Event)
    complete: Event = field(default_factory=Event)
    manifest: WaveManifest | None = None


class WorkerPool:
    """WaveExecutor implementation over a claim-aware agent backend."""

    def __init__(
        self, backend: AgentBackend, *, provider_limits: Mapping[str, int] | None = None,
        max_workers: int = 12, max_retries: int = 3, initial_backoff_s: float = 0.2,
        max_backoff_s: float = 15, memory_floor_bytes: int = 128 * 1024**2,
        worker_memory_bytes: int = 64 * 1024**2, available_memory: Callable[[], int] | None = None,
        family: Callable[[str], str] | None = None, min_families: int | None = None,
        arbiter: Arbiter = _synthesize, arbiter_timeout_s: float = 30, finish_on_quorum: bool = True,
    ) -> None:
        if max_workers < 1 or max_retries < 0 or memory_floor_bytes < 0 or worker_memory_bytes < 0:
            raise ValueError("Invalid worker pool capacity")
        if not (0 < initial_backoff_s <= max_backoff_s < float("inf") and 0 < arbiter_timeout_s < float("inf")):
            raise ValueError("Invalid worker pool timing")
        self._local_backend = backend if isinstance(backend, ExecBackend) else None
        if self._local_backend is not None:
            providers = set(self._local_backend.registry.backends)
        else:
            capabilities = backend.capabilities()
            providers = set(capabilities.providers) - set(capabilities.unavailable_providers)
        self._provider_overrides = frozenset(provider_limits or {})
        limits = dict.fromkeys(sorted(providers), 6)
        limits.update(provider_limits or {})
        if any(type(limit) is not int or limit < 1 for limit in limits.values()):
            raise ValueError("Provider limits must be positive integers")
        if min_families is not None and (type(min_families) is not int or min_families < 1):
            raise ValueError("Required provider-family count must be positive")
        self._backend = backend
        self._family = family or (backend.family if isinstance(backend, ExecBackend) else str)
        self._providers = {name: _Provider(BoundedSemaphore(limit)) for name, limit in limits.items()}
        self._workers = BoundedSemaphore(max_workers)
        self._max_workers = max_workers
        self._max_retries = max_retries
        self._initial_backoff, self._max_backoff = initial_backoff_s, max_backoff_s
        self._floor, self._memory_per_worker = memory_floor_bytes, worker_memory_bytes
        self._available = available_memory or (lambda: psutil.virtual_memory().available)
        self._reserved = 0
        self._unconfirmed: dict[d.AgentInvocationRef, _Provider] = {}
        self._min_families = min_families
        self._arbiter, self._arbiter_timeout = arbiter, arbiter_timeout_s
        self._finish_on_quorum = finish_on_quorum
        self._lock = Lock()
        self._waves: dict[d.WaveRef, _Wave] = {}
        self._actions: dict[d.ActionKey, d.WaveRef] = {}

    def dispatch(self, order: d.WaveOrder, key: d.ActionKey) -> d.WaveRef:
        if not key.action_id or not order.wave_id or not 1 <= order.quorum <= len(order.invocations):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Wave requires unique IDs and a reachable quorum")
        ref = d.WaveRef(order.wave_id)
        digest = d.content_digest(order)
        with self._lock:
            previous = self._actions.get(key)
            if previous is not None or ref in self._waves:
                if previous != ref or self._waves[ref].digest != digest:
                    raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Wave dispatch payload changed")
                return ref
            claim = order.invocations[0].claim
            for request in order.invocations:
                validate_invocation(request)
                if request.claim != claim:
                    raise ProtocolError(ErrorCode.STALE_CLAIM_REV, "Wave invocations must bind the same envelope claim")
                if request.provider not in self._providers:
                    raise ProtocolError(
                        ErrorCode.INVALID_REQUEST, f"Provider {request.provider!r} has no worker capacity",
                    )
            if self._local_backend is not None:
                for provider in {request.provider for request in order.invocations} - self._provider_overrides:
                    if not self._local_backend.provider_available(provider):
                        raise ProtocolError(
                            ErrorCode.INVALID_REQUEST, f"Provider {provider!r} has no worker capacity",
                        )
            families = tuple(self._family(request.provider) for request in order.invocations)
            distinct = len(set(families))
            required = self._min_families if self._min_families is not None else min(2, distinct, order.quorum)
            if not all(families) or required > min(order.quorum, distinct):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Wave cannot reach its provider-family requirement")
            wave = _Wave(key, digest, claim, len(order.invocations), d.WaveReceipt(ref, "RUNNING"))
            self._waves[ref], self._actions[key] = wave, ref
            try:
                Thread(target=self._run, args=(wave, order, families, required), daemon=True).start()
            except RuntimeError:
                del self._waves[ref]
                del self._actions[key]
                raise
            return ref

    def observe(self, wave: d.WaveRef) -> d.WaveReceipt:
        with self._lock:
            return self._waves[wave].receipt

    def wait(self, wave: d.WaveRef, timeout: float | None = None) -> d.WaveReceipt:
        with self._lock:
            completion = self._waves[wave].complete
        completion.wait(timeout)
        return self.observe(wave)

    def manifest(self, wave: d.WaveRef) -> WaveManifest | None:
        with self._lock:
            return self._waves[wave].manifest

    def cancel(self, wave: d.WaveRef, claim: d.ClaimToken) -> d.CancelReceipt:
        with self._lock:
            entry = self._waves.get(wave)
            if entry is None:
                return d.CancelReceipt(False)
            if claim != entry.claim:
                raise ProtocolError(ErrorCode.STALE_CLAIM_REV, "Wave cancellation claim does not match")
            if entry.complete.is_set():
                confirmed = (entry.receipt.state == "CANCELLED"
                             and len(entry.receipt.observations) == entry.slot_count and all(
                    row.state in TERMINAL_AGENT_STATES for row in entry.receipt.observations
                ))
                return d.CancelReceipt(True, confirmed, confirmed)
            entry.cancelled.set()
            return d.CancelReceipt(True, True)

    def _run(
        self, wave: _Wave, order: d.WaveOrder, families: tuple[str, ...], min_families: int,
    ) -> None:
        try:
            manifest = self._collect(wave, order, families, min_families)
        except Exception as error:  # noqa: BLE001 — A coordinator failure must still settle the observed wave.
            _LOG.warning("Wave coordinator failed (%s)", type(error).__name__)
            manifest = WaveManifest(wave.receipt.wave, wave.digest, order.quorum, min_families, "FAILED", ())
        with self._lock:
            if wave.cancelled.is_set() and manifest.state != "CANCELLED":
                manifest = replace(manifest, state="CANCELLED", synthesis={})
            wave.manifest = manifest
            observations = tuple(member.observation for member in manifest.members)
            wave.receipt = d.WaveReceipt(manifest.wave, manifest.state, observations, manifest.ref)
            wave.complete.set()

    def _collect(
        self, wave: _Wave, order: d.WaveOrder, families: tuple[str, ...], min_families: int,
    ) -> WaveManifest:
        ordered = self._collect_members(wave, order, families, min_families)
        successes = tuple(member for member in ordered if member.observation.state == "SUCCEEDED")
        if wave.cancelled.is_set():
            state, synthesis = "CANCELLED", {}
        elif self._reached_quorum(successes, order.quorum, min_families):
            result = self._arbitrate(order, successes, wave.cancelled)
            state, synthesis = ("SUCCEEDED", result) if result is not None else ("FAILED", {})
        else:
            state, synthesis = "FAILED", {}
        return WaveManifest(wave.receipt.wave, wave.digest, order.quorum, min_families, state, ordered, synthesis)

    @staticmethod
    def _reached_quorum(successes: tuple[WaveMember, ...], quorum: int, min_families: int) -> bool:
        """Check both the successful slot count and provider-family requirement."""
        return len(successes) >= quorum and len({member.family for member in successes}) >= min_families

    def _collect_members(
        self, wave: _Wave, order: d.WaveOrder, families: tuple[str, ...], min_families: int,
    ) -> tuple[WaveMember, ...]:
        """Collect slot results and signal workers before the executor joins them."""
        members: dict[int, WaveMember] = {}
        stop = Event()
        with ThreadPoolExecutor(max_workers=min(self._max_workers, len(order.invocations))) as executor:
            try:
                pending = {
                    executor.submit(self._run_member, wave, slot, request, families[slot], stop): slot
                    for slot, request in enumerate(order.invocations)
                }
                while pending:
                    completed, _ = wait(pending, timeout=_POLL, return_when=FIRST_COMPLETED)
                    for future in sorted(completed, key=pending.__getitem__):
                        slot = pending.pop(future)
                        members[slot] = self._member_result(future, wave, slot, order.invocations[slot], families[slot])
                    if wave.cancelled.is_set():
                        stop.set()
                    elif self._finish_on_quorum and completed:
                        successes = tuple(row for row in members.values() if row.observation.state == "SUCCEEDED")
                        if self._reached_quorum(successes, order.quorum, min_families):
                            stop.set()
            finally:
                stop.set()
        return tuple(members[slot] for slot in sorted(members))

    def _arbitrate(self, order: d.WaveOrder, successes: tuple[WaveMember, ...], cancelled: Event) -> d.JSONMap | None:
        result: list[d.JSONMap] = []
        complete = Event()

        def run() -> None:
            try:
                value = self._arbiter(order, successes)
                if isinstance(value, Mapping) and value:
                    result.append(json.loads(d.canonical_json(value)))
            except Exception as error:  # noqa: BLE001 — An invalid or unavailable arbiter fails the wave.
                _LOG.warning("Wave arbiter failed (%s)", type(error).__name__)
            finally:
                complete.set()

        # A caller-supplied arbiter may block beyond the deadline.
        arbiter = Thread(target=run, daemon=True)
        arbiter.start()
        deadline = monotonic() + self._arbiter_timeout
        while not cancelled.is_set():
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            if complete.wait(min(remaining, _POLL)):
                arbiter.join()
                return result[0] if result else None
        return None

    @staticmethod
    def _member_key(wave: _Wave, slot: int, attempt: int) -> d.ActionKey:
        return d.ActionKey("worker:" + d.content_digest((wave.action, wave.digest, slot, attempt)))

    def _member_result(
        self, future: Future[WaveMember], wave: _Wave, slot: int, request: d.AgentInvocation, family: str,
    ) -> WaveMember:
        try:
            result = future.result()
            d.canonical_json(result.observation)
            return result
        except Exception as error:  # noqa: BLE001 — An adapter failure must not stop unrelated worker slots.
            _LOG.warning("Wave slot %d failed (%s)", slot, type(error).__name__)
            ref = d.AgentInvocationRef(self._member_key(wave, slot, 1).action_id)
            return WaveMember(slot, request.provider, family, request.model, 0,
                              d.AgentObservation(ref, "FAILED", {"reason": "agent_adapter_failed"}))

    def _release_capacity(self, provider: _Provider) -> None:
        self._reserved -= self._memory_per_worker
        self._workers.release()
        provider.capacity.release()

    def _reconcile_capacity(self) -> None:
        with self._lock:
            pending = tuple(self._unconfirmed)
        for ref in pending:
            try:
                observation = self._backend.observe(ref)
            except (KeyError, OSError, ProtocolError):
                continue
            if observation.state in TERMINAL_AGENT_STATES:
                with self._lock:
                    if (provider := self._unconfirmed.pop(ref, None)) is not None:
                        self._release_capacity(provider)

    def _admit(self, provider: _Provider, stop: Event, deadline: float) -> bool:
        while not stop.is_set() and (remaining := deadline - monotonic()) > 0:
            self._reconcile_capacity()
            with self._lock:
                cooldown = provider.resume_at - monotonic()
            if cooldown > 0:
                stop.wait(min(cooldown, _POLL, remaining))
                continue
            if not provider.capacity.acquire(timeout=min(_POLL, remaining)):
                continue
            reserved = False
            worker = False
            try:
                worker = self._workers.acquire(blocking=False)
                if worker:
                    with self._lock:
                        required = self._floor + self._reserved + self._memory_per_worker
                        if not stop.is_set() and provider.resume_at <= monotonic() < deadline and (
                            self._available() >= required
                        ):
                            self._reserved += self._memory_per_worker
                            reserved = True
                            return True
            finally:
                if not reserved:
                    if worker:
                        self._workers.release()
                    provider.capacity.release()
            stop.wait(min(_POLL, remaining))
        return False

    def _rate_limit(self, provider: _Provider, key: d.ActionKey, attempt: int, observation: d.AgentObservation) -> None:
        jitter = 1 + int(d.content_digest(key)[:4], 16) / 65535 / 4
        delay = min(self._max_backoff, self._initial_backoff * 2 ** min(attempt - 1, 30) * jitter)
        hint = observation.output.get("retry_after_s")
        if _valid_retry_delay(hint):
            delay = max(delay, hint)
        with self._lock:
            provider.resume_at = max(provider.resume_at, monotonic() + delay)

    def _run_member(
        self, wave: _Wave, slot: int, request: d.AgentInvocation, family: str, stop: Event,
    ) -> WaveMember:
        deadline = monotonic() + validate_invocation(request)
        provider = self._providers[request.provider]
        key = self._member_key(wave, slot, 1)
        observation = d.AgentObservation(d.AgentInvocationRef(key.action_id), "TIMED_OUT")
        attempts = 0
        for attempt in range(1, self._max_retries + 2):
            if not self._admit(provider, stop, deadline):
                if stop.is_set():
                    observation = d.AgentObservation(observation.ref, "CANCELLED")
                break
            try:
                attempts = attempt
                key = self._member_key(wave, slot, attempt)
                observation = self._execute(request, key, deadline, stop)
                if observation.state == "RATE_LIMITED" or observation.output.get("status_code") == 429:
                    self._rate_limit(provider, key, attempt, observation)
                else:
                    break
            finally:
                with self._lock:
                    if observation.state == "UNKNOWN":
                        self._unconfirmed[observation.ref] = provider
                    else:
                        self._release_capacity(provider)
        return WaveMember(slot, request.provider, family, request.model, attempts, observation)

    def _execute(
        self, request: d.AgentInvocation, key: d.ActionKey, deadline: float, stop: Event,
    ) -> d.AgentObservation:
        remaining = deadline - monotonic()
        if stop.is_set() or remaining <= 0:
            state = "CANCELLED" if stop.is_set() else "TIMED_OUT"
            return d.AgentObservation(d.AgentInvocationRef(key.action_id), state)
        bounded = d.AgentInvocation(request.envelope, request.provider, request.model, request.claim,
                                    min(request.timeout_s, remaining), request.budget_usd)
        observation = self._backend.invoke(bounded, key)
        ref = observation.ref
        while observation.state not in TERMINAL_AGENT_STATES:
            remaining = deadline - monotonic()
            if stop.is_set() or remaining <= 0:
                cancellation = self._backend.cancel(ref, request.claim)
                state = "CANCELLED" if stop.is_set() else "TIMED_OUT"
                if cancellation.termination_confirmed:
                    return d.AgentObservation(ref, state)
                # Give the backend time to reap the tree, without treating signal delivery as proof.
                cleanup = monotonic() + 1
                delay = Event()
                while monotonic() < cleanup:
                    observation = self._backend.observe(ref)
                    if observation.state in TERMINAL_AGENT_STATES:
                        if observation.state in {"CANCELLED", "TIMED_OUT"}:
                            return d.AgentObservation(ref, state, evidence_ref=observation.evidence_ref)
                        return observation
                    delay.wait(_POLL)
                return d.AgentObservation(ref, "UNKNOWN", {"reason": "agent_termination_unconfirmed"})
            stop.wait(min(remaining, _POLL))
            observation = self._backend.observe(ref)
        return observation


def main() -> None:
    """Run one wave out of process through stdin/stdout with an owner-supplied registry."""
    parser = ArgumentParser(prog="looplab-worker-pool")
    parser.add_argument("--registry", type=Path, action="append", default=[])
    options = parser.parse_args()
    order = decode_value(d.WaveOrder, json.load(sys.stdin.buffer))
    assert isinstance(order, d.WaveOrder)
    pool = WorkerPool(ExecBackend(BackendRegistry.from_yaml(options.registry)))
    key = d.ActionKey("wave-cli:" + d.content_digest(order))
    wave = pool.dispatch(order, key)
    receipt = pool.wait(wave)
    sys.stdout.buffer.write(d.canonical_json({"receipt": receipt, "manifest": pool.manifest(wave)}) + b"\n")
    raise SystemExit(0 if receipt.state == "SUCCEEDED" else 1)


if __name__ == "__main__":
    main()
