"""Owner decisions on exact authority obligations."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from looplab.core.leases import issue_claim, live_claim
from looplab.core.state_machine import TERMINAL_OBLIGATIONS, transition_obligation
from looplab.protocol import dto as d
from looplab.protocol.commands import AckCommand
from looplab.protocol.errors import ErrorCode, ProtocolError

if TYPE_CHECKING:
    from looplab.core.ports import AuthorityView
    from looplab.core.service import KernelService


def human_acceptance(obligation: d.Obligation, payload: d.JSONMap) -> d.AcceptanceReceipt:
    """Validate the displayed approval envelope. The kernel authenticates its owner."""
    digest = d.content_digest(obligation.envelope)
    if payload != {"decision": "approve", "preview_digest": digest}:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Approval must bind the displayed preview")
    return d.AcceptanceReceipt(True, "human-approval:" + digest, payload=payload)


def decide(service: KernelService, actor: d.AccessContext, obligation_id: str, decision: str, preview_digest: str,
           *, publication: d.Obligation | None = None) -> d.CommandReceipt:
    """Claim the selected row atomically, then settle it through the canonical ack verb."""
    if actor.role != "owner" or not actor.principal_id or not actor.session_id:
        raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "An authenticated owner is required")
    command = None

    def claim(view: AuthorityView, clock: d.AuthorityTime) -> d.CommitPlan:
        nonlocal command
        snapshot = view.get_snapshot(d.AuthorityQuery(actor.namespace_id))
        row = next((item for item in snapshot.obligations if item.obligation_id == obligation_id), publication)
        if row is None or row.acceptance != d.AcceptanceMode.HUMAN_APPROVAL or row.namespace_id != actor.namespace_id:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "This approval is unavailable")
        if publication is not None and row.envelope != publication.envelope:
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "The publication approval preview changed")
        if preview_digest != d.content_digest(row.envelope):
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Review the current obligation before deciding")
        if row.study_id is not None and not any(item.study_id == row.study_id for item in snapshot.studies):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "The approval study is unavailable")
        if row.state == d.ObligationState.NEEDS_BACKFILL:
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "The approval requires backfill")
        events = ()
        if row.state not in TERMINAL_OBLIGATIONS:
            if live_claim(row.claim, clock):
                if (row.claim.holder_principal, row.claim.holder_session_id) != (actor.principal_id, actor.session_id):
                    raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Another owner session is reviewing this approval")
            else:
                token = issue_claim(row, actor, clock)
                if row.state != d.ObligationState.PENDING:
                    row = transition_obligation(row, d.ObligationState.PENDING)
                row = transition_obligation(replace(row, claim=token), d.ObligationState.CLAIMED)
                event_id = d.content_digest(("dashboard.claim", actor.namespace_id, obligation_id,
                                             token.claim_rev, token.store_incarnation_id))
                events = (d.AuthorityEvent(
                    event_id, actor.namespace_id, "obligation_claimed", actor.principal_id,
                    {"obligation_id": row.obligation_id, "claim_rev": row.claim_rev},
                    row.study_id, row.envelope.protocol_rev, created_at_utc=clock.now,
                ),)
        action = d.content_digest(("dashboard.decision", obligation_id, row.claim_rev, decision, preview_digest,
                                   actor.session_id))
        command = AckCommand(obligation_id, row.claim_rev, "ok" if decision == "approve" else "failed",
                             row.envelope, {"decision": decision, "preview_digest": preview_digest}, action)
        if row.state in TERMINAL_OBLIGATIONS:
            key = d.CommandKey(actor.principal_id, d.content_digest((actor.namespace_id, obligation_id)), action)
            if view.get_receipt(key) is None:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "A decision has already settled this approval")
        return d.CommitPlan(events=events, changes=d.AuthorityChanges(obligations=(row,) if events else ()))

    # The canonical next verb selects by priority and kind. It cannot safely claim a
    # specific row when two obligations of that kind are displayed in the inbox.
    service.authority.transact(d.LockScope(actor.namespace_id, ("namespace",)), claim)
    if command is None:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Approval claim did not produce an ACK command")
    return service.ack(command, actor)
