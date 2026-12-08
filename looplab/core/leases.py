"""Authority-clock leases and physical execution fences."""

from dataclasses import replace
from datetime import timedelta
from math import isfinite

from looplab.protocol.dto import (
    AccessContext, AuthorityTime, ClaimToken, DriverLease, ExecutionFence,
    Obligation, ReleaseProof, StageRun, StageState, StoreHealth, Study,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

DRIVER_TTL_S = 300
CLAIM_TTL_S = 120
MAX_CLAIM_TTL_S = 28_800
OCCUPIED_STAGES = frozenset({StageState.GRANTED, StageState.STARTING, StageState.RUNNING,
                            StageState.EXITED, StageState.UNKNOWN})


def require_revision(study: Study, protocol_rev: int | None) -> None:
    if protocol_rev is not None and protocol_rev != study.protocol_rev:
        raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "The active protocol revision has changed")


def _holds(lease: DriverLease, actor: AccessContext, time: AuthorityTime) -> bool:
    return (lease.holder_principal, lease.holder_session_id) == (actor.principal_id, actor.session_id) and (
        lease.revoked_at_utc is None and time.now < lease.expires_at_utc
    )


def require_driver(
    study: Study, lease: DriverLease | None, actor: AccessContext, time: AuthorityTime, driver_term: int | None,
) -> None:
    if actor.role == "owner":
        return
    if lease is None or driver_term != study.driver_term or lease.driver_term != study.driver_term or (
        not _holds(lease, actor, time)
    ):
        raise ProtocolError(ErrorCode.STALE_DRIVER_TERM, "The driver seat belongs to a different or expired term")


def acquire_driver(
    study: Study, lease: DriverLease | None, actor: AccessContext, time: AuthorityTime, *, takeover: bool = False,
) -> DriverLease:
    expires = time.now + timedelta(seconds=DRIVER_TTL_S)
    if lease is not None and _holds(lease, actor, time) and not takeover:
        return replace(lease, expires_at_utc=expires)
    if lease is not None and lease.revoked_at_utc is None and time.now < lease.expires_at_utc and not takeover:
        raise ProtocolError(ErrorCode.STALE_DRIVER_TERM, "Taking over an occupied driver seat requires explicit intent")
    return DriverLease(study.study_id, study.driver_term + 1, actor.principal_id, actor.session_id, expires)


def _claim_ttl(ttl_s: float | None) -> float:
    if ttl_s is None:
        return float(CLAIM_TTL_S)
    if type(ttl_s) not in (int, float) or not isfinite(ttl_s) or not 0 < ttl_s <= MAX_CLAIM_TTL_S:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Obligation lease duration is out of bounds")
    return float(ttl_s)


def issue_claim(
    obligation: Obligation, actor: AccessContext, time: AuthorityTime, *, ttl_s: float | None = None,
) -> ClaimToken:
    duration = _claim_ttl(ttl_s)
    return ClaimToken(obligation.obligation_id, obligation.claim_rev + 1, actor.principal_id,
                      time.now + timedelta(seconds=duration), actor.session_id, time.store_incarnation_id)


def renew_claim(
    obligation: Obligation, revision: int, actor: AccessContext, time: AuthorityTime, *, ttl_s: float | None = None,
) -> ClaimToken:
    require_claim(obligation, revision, actor, time)
    return issue_claim(obligation, actor, time, ttl_s=ttl_s)


def live_claim(claim: ClaimToken | None, time: AuthorityTime) -> bool:
    return (
        claim is not None
        and claim.store_incarnation_id == time.store_incarnation_id
        and time.now < claim.expires_at_utc
    )


def require_claim(obligation: Obligation, revision: int, actor: AccessContext, time: AuthorityTime) -> None:
    claim = obligation.claim
    if claim is None or not live_claim(claim, time) or revision != obligation.claim_rev or (
        claim.holder_principal, claim.holder_session_id
    ) != (actor.principal_id, actor.session_id):
        raise ProtocolError(ErrorCode.STALE_CLAIM_REV, "The obligation claim is expired or has been reassigned")


def issue_execution_fence(health: StoreHealth, previous: ExecutionFence | None = None) -> ExecutionFence:
    if not health.healthy or health.reconciliation_required or not health.store_incarnation_id:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Restore reconciliation is required before granting execution")
    if previous is not None and previous.store_incarnation_id != health.store_incarnation_id:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The prior execution fence requires reconciliation")
    return ExecutionFence(health.store_incarnation_id, 1 if previous is None else previous.execution_fence + 1)


def require_execution_fence(expected: ExecutionFence | None, presented: ExecutionFence, incarnation: str) -> None:
    if expected != presented or presented.store_incarnation_id != incarnation:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Execution fence is stale and requires reconciliation")


def mark_restored(stages: tuple[StageRun, ...], incarnation: str) -> tuple[StageRun, ...]:
    """Keep unknown occupancy and historical fence evidence until runner reconciliation."""
    return tuple(
        replace(stage, state=StageState.UNKNOWN)
        if stage.state in OCCUPIED_STAGES and (
            stage.execution_fence is None or stage.execution_fence.store_incarnation_id != incarnation
        ) else stage
        for stage in stages
    )


def require_release_proof(stage: StageRun, proof: ReleaseProof | None, incarnation: str) -> None:
    if proof is None or not proof.evidence_ref or proof.invocation_key != stage.invocation_key or (
        proof.tree_terminated == proof.never_spawned
    ):
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Physical occupancy requires verified release evidence")
    require_execution_fence(stage.execution_fence, proof.fence, incarnation)
