"""Promote a verified source snapshot to the next LoopLab-managed study base."""

from dataclasses import dataclass, replace

from looplab_v2.core.ports import ArtifactStore, AuthorityStore, AuthorityView
from looplab_v2.core.state_machine import (
    TERMINAL_OBLIGATIONS, TERMINAL_STUDIES, stale_cards, transition_obligation,
)
from looplab_v2.protocol import dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError


def _base_prefix(study_id: str) -> str:
    return "study-base:" + d.content_digest(study_id) + ":"


@dataclass(frozen=True, slots=True)
class ManagedBase:
    protocol_rev: int
    attempt_id: str
    source: d.ArtifactRef


def current_base(snapshot: d.AuthoritySnapshot, study_id: str) -> ManagedBase | None:
    prefix = _base_prefix(study_id)
    candidates = []
    for fact in snapshot.fact_refs:
        if fact.startswith(prefix):
            revision, attempt_id = fact[len(prefix):].split(":", 1)
            candidates.append((int(revision), attempt_id))
    if not candidates:
        return None
    revision, attempt_id = max(candidates)
    attempt = next((row for row in snapshot.attempts if row.study_id == study_id and row.attempt_id == attempt_id), None)
    if attempt is None:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Managed base points to an unavailable attempt")
    return ManagedBase(revision, attempt_id, d.ArtifactRef(attempt.source_digest))


def promote_base(
    authority: AuthorityStore, artifacts: ArtifactStore, actor: d.OwnerGrant, action: d.ActionKey, *,
    study_id: str, expected_protocol_rev: int, attempt_id: str, source: d.ArtifactRef,
    reason: str, previous_base_attempt_id: str | None = None,
) -> d.CommandReceipt:
    """Atomically bind the next base and invalidate preparation pinned to the replaced parent."""
    access = actor.access
    if access.role != "owner":
        raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Base promotion requires the owner")
    if not action.action_id or not study_id or not attempt_id or not reason.strip():
        raise ValueError("Base promotion requires an action, study, attempt, and reason")
    if attempt_id == previous_base_attempt_id:
        raise ValueError("The chosen attempt is already the base")
    key = d.CommandKey(access.principal_id, d.content_digest((access.namespace_id, "base", study_id)), action.action_id)
    digest = d.content_digest((access.session_id, study_id, expected_protocol_rev, attempt_id, source, reason,
                               previous_base_attempt_id))

    def apply(view: AuthorityView, time: d.AuthorityTime) -> d.CommitPlan:
        previous = view.get_receipt(key)
        if previous is not None:
            if previous.request_digest != digest:
                raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Promotion action payload changed")
            return d.CommitPlan(previous, replayed=True)
        snapshot = view.get_snapshot(d.AuthorityQuery(access.namespace_id, study_id))
        study = next((row for row in snapshot.studies if row.study_id == study_id), None)
        if study is None or study.state in TERMINAL_STUDIES or snapshot.reconciliation_required:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Base promotion requires an active reconciled study")
        if expected_protocol_rev != study.protocol_rev:
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Study protocol changed before promotion")
        pinned_base = current_base(snapshot, study_id)
        if pinned_base is not None and pinned_base.attempt_id != previous_base_attempt_id:
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Study base changed before promotion")
        if previous_base_attempt_id is not None and not any(
            row.attempt_id == previous_base_attempt_id and row.study_id == study_id for row in snapshot.attempts
        ):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Previous base does not belong to this study")
        revision = next((row for row in snapshot.revisions
                         if row.study_id == study_id and row.protocol_rev == study.protocol_rev), None)
        attempt = next((row for row in snapshot.attempts
                        if row.study_id == study_id and row.attempt_id == attempt_id), None)
        if revision is None or attempt is None or attempt.state not in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED} or (
            attempt.measurement_validity not in {d.MeasurementValidity.VALID_OBSERVED, d.MeasurementValidity.VALID_PROTECTED}
            or attempt.implementation_assessment != d.ImplementationAssessment.CLEAN
            or attempt.scientific_assessment in {d.ScientificAssessment.KILL, d.ScientificAssessment.RETRACTED}
            or attempt.source_digest != source.sha256
        ):
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Promotion requires a clean measured attempt and its exact source")
        origin = next((row for row in snapshot.revisions
                       if row.study_id == study_id and row.protocol_rev == attempt.protocol_rev), None)
        if origin is None or origin.measurement_digest != revision.measurement_digest:
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Attempt measurement is incompatible with the current protocol")
        verified = artifacts.verify(source, access)
        if not verified.verified or verified.ref != source:
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Source snapshot failed artifact verification")
        next_rev = study.protocol_rev + 1
        updated_study = replace(study, protocol_rev=next_rev)
        updated_revision = replace(revision, protocol_rev=next_rev, author_principal=access.principal_id, reason=reason)
        parents = (previous_base_attempt_id,) if previous_base_attempt_id is not None else ()
        cards = tuple(sorted(stale_cards(snapshot.cards, updated_revision, parents), key=lambda row: row.card_id))
        affected = {card.card_id for card in cards}
        obligations = tuple(
            transition_obligation(row, d.ObligationState.SUPERSEDED)
            for row in snapshot.obligations
            if row.study_id == study_id and row.kind == "prepare_card"
            and row.state not in TERMINAL_OBLIGATIONS and row.envelope.context.get("card_id") in affected
        )
        payload = {
            "attempt_id": attempt_id, "source_ref": source.sha256, "previous_base_attempt_id": previous_base_attempt_id,
            "stale_cards": sorted(affected), "fact_ref": f"{_base_prefix(study_id)}{next_rev}:{attempt_id}",
            "reason": reason,
        }
        event = d.AuthorityEvent(
            "base:" + d.content_digest(key), access.namespace_id, "base.promoted", access.principal_id, payload,
            study_id=study_id, protocol_rev=next_rev, created_at_utc=time.now,
        )
        changes = d.AuthorityChanges(studies=(updated_study,), revisions=(updated_revision,), cards=cards,
                                     obligations=obligations)
        return d.CommitPlan(d.CommandReceipt(key, digest, {**payload, "protocol_rev": next_rev}), (event,), changes)

    receipt = authority.transact(d.LockScope(access.namespace_id, ("namespace",)), apply).receipt
    if receipt is None:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Base promotion did not return a commit receipt")
    return receipt
