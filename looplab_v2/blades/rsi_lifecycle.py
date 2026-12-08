"""RSI promotion and utility evidence for installed blade revisions."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from math import ceil, fsum
from time import monotonic

from looplab_v2.protocol.dto import (
    AuthorityEvent, BladeRevision, BladeSelection, FixtureRef, FrozenDTO, OwnerGrant, TaskEnvelope,
    TestReport, content_digest,
)
from looplab_v2.protocol.errors import ErrorCode, ProtocolError

from .registry import SQLiteBladeRegistry, _number, _text, invalid, require_owner

_WINDOW = timedelta(days=30)


class RSIState(StrEnum):
    PROPOSED = "proposed"
    SELFTESTED = "selftested"
    SHADOW = "shadow"
    ADVISORY = "advisory"
    BLOCKING = "blocking"
    RETIRED = "retired"


@dataclass(frozen=True, slots=True)
class ReplayCase(FrozenDTO):
    event: AuthorityEvent
    expected_pass: bool


@dataclass(frozen=True, slots=True)
class BladeTelemetry:
    caught: int = 0
    false_alarms: int = 0
    p95_ms: float | None = None
    usd: float = 0.0
    labeled: int = 0
    checked: int = 0

    @property
    def false_alarm_rate(self) -> float | None:
        return self.false_alarms / self.checked if self.checked else None


@dataclass(frozen=True, slots=True)
class RetirementProposal:
    selection: BladeSelection
    reason: str
    telemetry: BladeTelemetry
    observed_at: datetime


def _timestamp(value: datetime) -> float:
    if value.utcoffset() is None:
        raise invalid("Governance timestamps must include a timezone")
    return value.timestamp()


def telemetry_30d(registry: SQLiteBladeRegistry, selection: BladeSelection, now: datetime) -> BladeTelemetry:
    """Summarize the last 30 days using adjudicated counts and nearest-rank p95."""
    rows = registry._utility(selection, _timestamp(now - _WINDOW), _timestamp(now))
    latencies = sorted(row["latency_ms"] for row in rows if row["latency_ms"] is not None)
    return BladeTelemetry(
        caught=sum(row["caught"] for row in rows),
        false_alarms=sum(row["false_alarm"] for row in rows),
        labeled=sum(row["labeled"] != 0 for row in rows),
        checked=sum(row["labeled"] == 2 for row in rows),
        p95_ms=latencies[ceil(.95 * len(latencies)) - 1] if latencies else None,
        usd=fsum(row["usd"] for row in rows),
    )


class RSILifecycle:
    """Promotion is owner-authorized and uses evidence from distinct corpora."""

    def __init__(
        self, registry: SQLiteBladeRegistry, *,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.registry = registry
        self._utcnow = utcnow
        self._clock = clock

    def selftest(self, selection: BladeSelection, corpus: FixtureRef, actor: OwnerGrant) -> TestReport:
        revision = self._expect(selection, RSIState.PROPOSED, actor)
        report = self.registry.selftest(revision, corpus)
        if report.passed:
            self.registry._advance(selection, actor, RSIState.PROPOSED, RSIState.SELFTESTED, self._now())
        return report

    def shadow(
        self, selection: BladeSelection, cases: Iterable[ReplayCase], actor: OwnerGrant,
    ) -> TestReport:
        """Replay a historical corpus with no live side effects."""
        return self._review(selection, cases, actor, RSIState.SELFTESTED, RSIState.SHADOW)

    def advise(
        self, selection: BladeSelection, cases: Iterable[ReplayCase], actor: OwnerGrant,
    ) -> TestReport:
        """Require held-back evidence before making a shadow blade visible."""
        return self._review(selection, cases, actor, RSIState.SHADOW, RSIState.ADVISORY)

    def promote_blocking(
        self, selection: BladeSelection, canary: Iterable[ReplayCase], actor: OwnerGrant,
    ) -> TestReport:
        """Require explicit owner promotion and a separate canary corpus."""
        require_owner(actor)
        manifest = self.registry.resolve(selection)
        if not manifest.blocks or manifest.manifest["authority_tier"] != "authority":
            raise invalid("Blocking promotion requires an authority blade with a declared transition")
        return self._review(selection, canary, actor, RSIState.ADVISORY, RSIState.BLOCKING)

    def retire(self, selection: BladeSelection, actor: OwnerGrant) -> BladeRevision:
        self._expect(selection, RSIState.BLOCKING, actor)
        return self.registry._advance(selection, actor, RSIState.BLOCKING, RSIState.RETIRED, self._now())

    def _expect(self, selection: BladeSelection, state: RSIState, actor: OwnerGrant) -> BladeRevision:
        with self.registry._lock:
            row = self.registry._owned(selection, actor)
            if row["lifecycle"] != state or self.registry._manifest(row).manifest["origin"]["type"] != "rsi_proposal":
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, f"An RSI blade must be {state} for this action")
            return self.registry._revision(row)

    def _review(
        self, selection: BladeSelection, cases: Iterable[ReplayCase], actor: OwnerGrant,
        current: RSIState, target: RSIState,
    ) -> TestReport:
        revision = self._expect(selection, current, actor)
        manifest = self.registry.resolve(selection)
        fixtures = tuple(cases)
        ids = tuple(case.event.event_id for case in fixtures)
        outcomes = [case.expected_pass for case in fixtures]
        if len(set(ids)) != len(ids) or any(not item for item in ids) or (
            not all(type(value) is bool for value in outcomes) or set(outcomes) != {False, True}
        ):
            raise invalid("Replay requires distinct events with both positive and negative verdicts")
        if any(case.event.namespace_id != actor.access.namespace_id or
               case.event.visibility_class != "normal" for case in fixtures):
            raise ProtocolError(
                ErrorCode.FORBIDDEN_CAPABILITY, "Replay requires visible events in the owner's namespace",
            )
        # Payload fingerprints also prevent recycling fixtures under new event IDs.
        inputs = tuple(f"input:{content_digest(case.event.payload)}" for case in fixtures)
        if len(set(inputs)) != len(inputs):
            raise invalid("Replay fixtures must contain distinct inputs")
        corpus_ref = content_digest(sorted(inputs))
        self.registry._require_fresh_replay(selection, target, inputs, ids)
        observations = []
        for case in fixtures:
            event = case.event
            digest = content_digest((
                revision.manifest_digest, target, event.event_id, event.payload, event.protocol_rev,
            ))
            envelope = TaskEnvelope(
                f"blade-replay:{digest}", digest, event.protocol_rev or 0,
                manifest.manifest.get("output_schema_ref", manifest.manifest_digest),
                {**event.payload, "event_id": event.event_id, "event_type": event.event_type,
                 "study_id": event.study_id, "replay": True},
            )
            start = self._clock()
            receipt = self.registry.execute(manifest, envelope)
            latency = max(0, (self._clock() - start) * 1000)
            definitive = not (receipt.retryable or receipt.needs_backfill)
            observations.append((digest, definitive and receipt.accepted == case.expected_pass))
            self.registry._record_utility(
                selection, envelope.obligation_id, self._now(),
                caught=definitive and not receipt.accepted and not case.expected_pass,
                false_alarm=definitive and not receipt.accepted and case.expected_pass,
                labeled=(2 if case.expected_pass else 1) if definitive else 0,
                latency_ms=latency, usd=receipt.payload.get("usd", 0),
            )
        passed = all(verdict for _, verdict in observations)
        evidence = f"blade-replay:{content_digest(sorted(observations))}"
        self.registry._save_replay(
            selection, actor, current, target, inputs, ids, corpus_ref, evidence, passed, self._now(),
        )
        return TestReport(passed, outcomes.count(False), outcomes.count(True), evidence)

    def _now(self) -> float:
        return _timestamp(self._utcnow())

    def record_outcome(
        self, selection: BladeSelection, actor: OwnerGrant, *, evidence_ref: str,
        expected_pass: bool, accepted: bool, observed_at: datetime | None = None,
    ) -> None:
        """Record an independently adjudicated live verdict."""
        with self.registry._lock:
            self.registry._owned(selection, actor)
        _text(evidence_ref, "evidence_ref")
        if type(expected_pass) is not bool or type(accepted) is not bool:
            raise invalid("An adjudicated outcome requires boolean verdicts")
        self.registry._record_utility(
            selection, f"adjudicated:{evidence_ref}", _timestamp(observed_at or self._utcnow()),
            caught=not accepted and not expected_pass, false_alarm=not accepted and expected_pass,
            labeled=2 if expected_pass else 1, latency_ms=None, usd=0,
        )

    def retirement_proposals(
        self, actor: OwnerGrant, *, false_alarm_threshold: float = .25, min_labeled: int = 5,
    ) -> tuple[RetirementProposal, ...]:
        """Suggest retirement once 30 days of live utility are available."""
        require_owner(actor)
        threshold = _number(false_alarm_threshold, "false-alarm threshold", 0, 1)
        if type(min_labeled) is not int or min_labeled < 1:
            raise invalid("Retirement requires a positive minimum sample")
        now = self._utcnow()
        cutoff = _timestamp(now - _WINDOW)
        proposals = []
        for selection in self.registry._retirement_candidates(actor, cutoff):
            summary = telemetry_30d(self.registry, selection, now)
            if summary.labeled < min_labeled:
                continue
            rate = summary.false_alarm_rate
            noisy = summary.checked >= min_labeled and rate is not None and rate > threshold
            if noisy or summary.caught == 0:
                reason = "False alarm rate exceeds the threshold" if noisy else "No confirmed catches in 30 days"
                proposals.append(RetirementProposal(selection, reason, summary, now))
        return tuple(proposals)
