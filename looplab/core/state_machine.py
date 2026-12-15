"""Pure entity transitions. Callers supply evidence and authority state."""

from dataclasses import replace
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from typing import TypeVar

from looplab.protocol.dto import (
    Attempt, AttemptState, AuthoritySnapshot, Card, CardState, DirectionAssessment, ExecutionOutcome,
    ImplementationStatus, Lesson, Obligation, ObligationState, PriorityClass, Problem, ProblemState, ProtocolRevision,
    StageRun, StageSpec, StageState, Study, StudyState,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

S = StudyState
C = CardState
A = AttemptState
G = StageState
P = ProblemState
_State = TypeVar("_State", bound=StrEnum)

STUDY_TRANSITIONS = {
    S.OPEN: {S.PAUSED, S.DRAINING, S.ABORTING, S.FAILED_ADMIN},
    S.PAUSED: {S.OPEN, S.DRAINING, S.ABORTING},
    S.DRAINING: {S.COMPLETED, S.ABORTING, S.FAILED_ADMIN},
    S.ABORTING: {S.ABORTED},
}
CARD_TRANSITIONS = {
    C.DRAFT: {C.PREPARING, C.CANCELLED, C.SUPERSEDED},
    C.PREPARING: {C.PREPARED, C.STALE, C.CANCELLED, C.SUPERSEDED},
    C.PREPARED: {C.ADMITTED, C.STALE, C.CANCELLED, C.SUPERSEDED},
    C.ADMITTED: {C.CONSUMED},
    C.STALE: {C.PREPARING, C.CANCELLED, C.SUPERSEDED},
}
ATTEMPT_TRANSITIONS = {
    A.QUEUED: {A.READY, A.SKIPPED, A.SUPERSEDED, A.CANCELLED},
    A.READY: {A.STARTING, A.REUSED, A.SKIPPED, A.SUPERSEDED, A.CANCELLED},
    A.STARTING: {A.RUNNING, A.EXITED, A.UNKNOWN},
    A.RUNNING: {A.EXITED, A.UNKNOWN},
    A.EXITED: {A.SUCCEEDED, A.FAILED, A.CANCELLED, A.UNKNOWN},
    A.UNKNOWN: {A.RUNNING, A.EXITED, A.CRASHED},
}
STAGE_TRANSITIONS = {
    G.WAITING: {G.READY, G.QUEUED, G.BLOCKED, G.SKIPPED, G.CANCELLED, G.SUPERSEDED},
    G.BLOCKED: {G.READY, G.SKIPPED, G.CANCELLED, G.SUPERSEDED},
    G.QUEUED: {G.READY, G.SKIPPED, G.CANCELLED, G.SUPERSEDED},
    G.READY: {G.GRANTED, G.REUSED, G.SKIPPED, G.CANCELLED, G.SUPERSEDED},
    G.GRANTED: {G.STARTING, G.UNKNOWN},
    G.STARTING: {G.RUNNING, G.EXITED, G.UNKNOWN},
    G.RUNNING: {G.EXITED, G.UNKNOWN},
    G.EXITED: {G.SUCCEEDED, G.FAILED, G.CANCELLED, G.UNKNOWN},
    G.UNKNOWN: {G.RUNNING, G.EXITED, G.CRASHED},
}
OBLIGATION_TRANSITIONS = {
    ObligationState.PENDING: {ObligationState.CLAIMED, ObligationState.SUPERSEDED, ObligationState.CANCELLED},
    ObligationState.CLAIMED: {
        ObligationState.RUNNING, ObligationState.PENDING, ObligationState.SUPERSEDED, ObligationState.CANCELLED,
    },
    ObligationState.RUNNING: {
        ObligationState.SATISFIED, ObligationState.RETRY_WAIT, ObligationState.NEEDS_BACKFILL,
        ObligationState.FAILED, ObligationState.PENDING, ObligationState.SUPERSEDED, ObligationState.CANCELLED,
    },
    ObligationState.RETRY_WAIT: {ObligationState.PENDING, ObligationState.SUPERSEDED, ObligationState.CANCELLED},
    ObligationState.NEEDS_BACKFILL: {ObligationState.PENDING, ObligationState.SUPERSEDED, ObligationState.CANCELLED},
}
PROBLEM_TRANSITIONS = {
    P.SUSPECTED: {P.PROVEN, P.DISMISSED},
    P.PROVEN: {P.PARTIALLY_MITIGATED, P.RETRACTED},
    P.PARTIALLY_MITIGATED: {P.RESOLVED, P.RETRACTED},
    P.RESOLVED: {P.REOPENED},
    P.REOPENED: {P.PROVEN, P.RETRACTED},
}

TERMINAL_ATTEMPTS = frozenset(A) - ATTEMPT_TRANSITIONS.keys()
TERMINAL_STAGES = frozenset(G) - STAGE_TRANSITIONS.keys()
TERMINAL_OBLIGATIONS = frozenset(ObligationState) - OBLIGATION_TRANSITIONS.keys()
TERMINAL_STUDIES = frozenset(S) - STUDY_TRANSITIONS.keys()


def _allow(transitions: dict[_State, set[_State]], current: _State, target: _State) -> None:
    if type(current) is not type(target) or target not in transitions.get(current, ()):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Illegal transition from {current} to {target}")


def transition_study(
    study: Study, target: StudyState, *, blockers: tuple[str, ...] | None = None,
) -> Study:
    _allow(STUDY_TRANSITIONS, study.state, target)
    if target in {S.COMPLETED, S.ABORTED} and blockers != ():
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Study termination requires settled evidence and custody")
    return replace(study, state=target)


def transition_card(card: Card, target: CardState) -> Card:
    _allow(CARD_TRANSITIONS, card.state, target)
    return replace(card, state=target, card_rev=card.card_rev + 1)


def transition_attempt(attempt: Attempt, target: AttemptState) -> Attempt:
    _allow(ATTEMPT_TRANSITIONS, attempt.state, target)
    outcome = ExecutionOutcome._value2member_map_.get(target.value)
    return replace(attempt, state=target, execution_outcome=outcome)


def transition_stage(
    stage: StageRun, target: StageState, *, producer_verified: bool = False,
) -> StageRun:
    _allow(STAGE_TRANSITIONS, stage.state, target)
    if target == G.REUSED and (
        not producer_verified or not stage.reused_from_attempt or not stage.output_manifest_ref
    ):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage reuse requires a verified producer manifest")
    if target == G.GRANTED and (
        stage.execution_fence is None or stage.reservation_ref is None or stage.boundary is None
    ):
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "A stage grant requires fenced resource and boundary custody")
    if stage.execution_fence is not None and target in {G.SUCCEEDED, G.FAILED, G.CANCELLED, G.CRASHED} and (
        not stage.termination_confirmed
    ):
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Stage settlement requires physical termination evidence")
    return replace(stage, state=target)


def transition_obligation(obligation: Obligation, target: ObligationState) -> Obligation:
    _allow(OBLIGATION_TRANSITIONS, obligation.state, target)
    if target == ObligationState.SATISFIED and (obligation.receipt is None or not obligation.receipt.accepted):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Obligation satisfaction requires accepted evidence")
    if target == ObligationState.CLAIMED and (
        obligation.claim is None or obligation.claim.claim_rev != obligation.claim_rev + 1
        or obligation.claim.obligation_id != obligation.obligation_id
    ):
        raise ProtocolError(ErrorCode.STALE_CLAIM_REV, "A claim must advance the obligation revision")
    if target == ObligationState.CLAIMED:
        return replace(obligation, state=target, claim_rev=obligation.claim.claim_rev)
    keep_claim = target == ObligationState.RUNNING
    return replace(obligation, state=target, claim=obligation.claim if keep_claim else None)


def valid_knowledge_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def transition_problem(
    problem: Problem, target: ProblemState, *, evidence_ref: str | None = None, criteria_met: bool = False,
) -> Problem:
    _allow(PROBLEM_TRANSITIONS, problem.state, target)
    if (target != P.DISMISSED or evidence_ref is not None) and not valid_knowledge_text(evidence_ref):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "This problem transition requires evidence")
    if target == P.RESOLVED and (criteria_met is not True or not valid_knowledge_text(problem.resolution_criteria)):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Resolution requires the predeclared criteria to pass")
    refs = problem.evidence_refs
    if evidence_ref and evidence_ref not in refs:
        refs = (*refs, evidence_ref)
    return replace(problem, state=target, evidence_refs=refs)


def record_lesson(lesson: Lesson) -> Lesson:
    if not valid_knowledge_text(lesson.lesson_id):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "A lesson requires a nonempty ID")
    if not isinstance(lesson.direction_assessment, DirectionAssessment) or not isinstance(
        lesson.implementation_status, ImplementationStatus,
    ):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "A lesson requires both assessment axes")
    valid_implementation = lesson.implementation_status == ImplementationStatus.VALID_IMPL
    direction_tested = lesson.direction_assessment != DirectionAssessment.UNTESTED_DUE_TO_IMPL
    if valid_implementation != direction_tested:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "The lesson's direction and implementation assessments conflict")
    if not lesson.applicability_scope or not lesson.evidence_refs or not all(
        valid_knowledge_text(ref) for ref in lesson.evidence_refs
    ):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "A lesson requires an applicability scope and evidence")
    return replace(lesson, evidence_refs=tuple(dict.fromkeys(lesson.evidence_refs)))


def stale_cards(
    cards: tuple[Card, ...], revision: ProtocolRevision, invalid_parents: tuple[str, ...] = (),
) -> tuple[Card, ...]:
    return tuple(
        transition_card(card, C.STALE)
        for card in cards
        if card.study_id == revision.study_id and card.state in {C.PREPARING, C.PREPARED} and (
            card.depends_on.parent_attempt_id in invalid_parents
            or not set(card.depends_on.parent_attempt_ids).isdisjoint(invalid_parents)
            or card.depends_on.measurement_digest not in (None, revision.measurement_digest)
            or card.depends_on.admission_digest not in (None, revision.admission_digest)
        )
    )


def stage_order(stages: tuple[StageSpec, ...]) -> tuple[str, ...]:
    dependencies = {stage.stage_id: stage.needs for stage in stages}
    if not stages or len(dependencies) != len(stages) or any(
        not stage_id or not set(needs) <= dependencies.keys() for stage_id, needs in dependencies.items()
    ):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stages require unique IDs and declared prerequisites")
    try:
        return tuple(TopologicalSorter(dependencies).static_order())
    except CycleError:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage prerequisites contain a cycle") from None


def completion_blockers(snapshot: AuthoritySnapshot, study: Study, *, abort: bool = False) -> tuple[str, ...]:
    attempts = [attempt for attempt in snapshot.attempts if attempt.study_id == study.study_id]
    blockers = [attempt.attempt_id for attempt in attempts if attempt.state not in TERMINAL_ATTEMPTS]
    attempt_ids = {attempt.attempt_id for attempt in attempts}
    blockers.extend(
        stage.invocation_key for stage in snapshot.stages
        if stage.attempt_id in attempt_ids and (
            stage.state not in TERMINAL_STAGES or stage.release_pending
            or stage.execution_fence is not None and not stage.termination_confirmed
        )
    )
    if snapshot.reconciliation_required:
        blockers.append("restore_reconciliation")
    blockers.extend(study.unresolved_disclosures)
    blockers.extend(
        row.protected_binding.attempt_id for row in snapshot.experiments
        if row.study_id == study.study_id and row.protected_binding and row.disclosed_artifact is None
    )
    if not abort:
        revision = next(
            (item for item in snapshot.revisions
             if item.study_id == study.study_id and item.protocol_rev == study.protocol_rev), None,
        )
        blockers.extend(ob.obligation_id for ob in snapshot.obligations if ob.study_id == study.study_id and (
            ob.priority_class == PriorityClass.MUST or ob.blocks_transition == "run_finish"
            or ob.kind == "publish" and revision is not None and revision.publication_barrier
        ) and ob.state not in {ObligationState.SATISFIED, ObligationState.SUPERSEDED, ObligationState.CANCELLED})
        if revision is not None and revision.publication_barrier:
            blockers.extend(ob.obligation_id for ob in snapshot.obligations
                            if ob.study_id == study.study_id and ob.kind == "publish"
                            and ob.envelope.protocol_rev == revision.protocol_rev and not ob.delivery_ref)
        blockers.extend(sorted(set(study.required_evidence) - set(snapshot.fact_refs)))
    return tuple(dict.fromkeys(blockers))
