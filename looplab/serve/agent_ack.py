"""Optional recipient acknowledgement of an existing outbox event.

An acknowledgement tracks a handoff only. It does not resolve a checkpoint, change
an admission gate, or establish that any execution or scientific action occurred.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from fastapi import HTTPException
from looplab.core.atomicio import append_jsonl_bytes_locked
from looplab.events.run_generation import run_generation_token
from looplab.serve.agent_events import _lock, events_dir, read_outbox

ACKS = 'acknowledgements.jsonl'
SIGNAL_PHASES = ('recorded', 'delivered', 'external_acked', 'working_observed', 'effect_started')


def is_loopback_ack(row: dict) -> bool:
    action = row.get('action_id', '')
    return isinstance(action, str) and action.startswith('doctor-') and action.endswith('-ack')


def _signal_phase(rows: list[dict], *, delivered: bool = False) -> str:
    phase = 'delivered' if delivered else 'recorded'
    for row in rows:
        if is_loopback_ack(row) or row.get('disposition') not in ('acknowledged', 'resolved'):
            continue
        observed = row.get('phase', 'external_acked')
        if observed in SIGNAL_PHASES and SIGNAL_PHASES.index(observed) > SIGNAL_PHASES.index(phase):
            phase = observed
    return phase


def signal_phase(root: Path, run_id: str, generation: str, event_id: int,
                 recipient: str, *, delivered: bool = False) -> str:
    from looplab.serve.agent_events import delivery_observed

    rows = _ack_rows(root, run_id, generation, recipient)
    return _signal_phase(
        [row for row in rows if row.get('event_id') == event_id],
        delivered=delivered or delivery_observed(root, run_id, event_id, recipient),
    )


def acknowledge(root: Path, run_id: str, generation: str, event_id: int,
                recipient: str, action_id: str, disposition: str, *,
                phase: str | None = None, evidence_ref: str | None = None) -> dict:
    from looplab.harness.journals import read_event_source, read_source
    from looplab.core.run_ref import resolve_run_address
    address = resolve_run_address(root, run_id)
    if address.defect is not None:
        raise HTTPException(404, 'no such run')
    rd = address.path
    events = read_event_source(rd)
    if run_generation_token(events) != generation:
        raise HTTPException(409, 'run generation changed')
    from looplab.events.replay import fold
    uid = fold(events).run_uid
    body = {'run_id': run_id, 'run_uid': uid, 'generation': generation, 'event_id': event_id,
            'recipient': recipient, 'action_id': action_id, 'disposition': disposition}
    if phase is not None or evidence_ref is not None:
        if (phase not in ('working_observed', 'effect_started') or is_loopback_ack(body)
                or disposition != 'acknowledged' or not isinstance(evidence_ref, str)
                or not evidence_ref.strip() or len(evidence_ref) > 240):
            raise HTTPException(400, 'a working or effect observation requires an evidence reference')
        from looplab.core.redact import redact_persisted_text

        try:
            evidence_bytes = evidence_ref.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise HTTPException(400, 'evidence reference must be valid UTF-8') from exc
        body.update(phase=phase, evidence_ref=redact_persisted_text(evidence_ref, max_chars=240),
                    evidence_ref_sha256=hashlib.sha256(evidence_bytes).hexdigest())
    request_sha = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    with _lock(root):
        path = events_dir(root) / ACKS
        rows, health = read_source(path)
        if not health.get('read_complete'):
            raise HTTPException(503, 'acknowledgement journal incomplete; repair before retry')
        previous = [r for r in rows if r.get('run_id') == run_id and r.get('run_uid') == uid
                    and r.get('generation') == generation and r.get('recipient') == recipient
                    and r.get('action_id') == action_id]
        if previous:
            if previous[-1].get('request_sha256') != request_sha:
                raise HTTPException(409, 'action_id already used for a different acknowledgement')
            return previous[-1]
        if phase is None:
            page = read_outbox(root, after=event_id - 1, run_id=run_id, limit=1)
            event = next((e for e in page['events'] if e['id'] == event_id), None)
            if event is None or event.get('run_id') != run_id or event.get('run_uid') != uid:
                raise HTTPException(404, 'event not retained for this run incarnation')
            if event.get('recipient_hook') and event.get('recipient_hook') != recipient:
                raise HTTPException(409, 'event is addressed to another recipient')
            if event.get('generation') is not None and event['generation'] != generation:
                raise HTTPException(409, 'event belongs to another generation')
        else:
            current = _signal_phase([
                r for r in rows if r.get('run_id') == run_id and r.get('run_uid') == uid
                and r.get('generation') == generation and r.get('recipient') == recipient
                and r.get('event_id') == event_id
            ])
            if SIGNAL_PHASES.index(current) < SIGNAL_PHASES.index(phase) - 1:
                raise HTTPException(409, 'signal observation is missing its preceding phase')
        # Recheck identity while holding the acknowledgement lock; it does not lock the event log.
        if run_generation_token(read_event_source(rd)) != generation:
            raise HTTPException(409, 'run generation changed')
        receipt = {**body, 'request_sha256': request_sha, 'recorded_at': time.time(),
                   'meaning': 'handoff acknowledgement only; underlying action remains separately governed'}
        if phase is not None:
            receipt['meaning'] = 'client observation with evidence reference; execution authority is separate'
        elif is_loopback_ack(body):
            receipt['meaning'] = 'transport_loopback_only'
        append_jsonl_bytes_locked(path, json.dumps(receipt, sort_keys=True).encode() + b'\n')
        return receipt


def _ack_rows(root: Path, run_id: str, generation: str, recipient: str | None) -> list[dict]:
    from looplab.harness.journals import read_source
    rows, health = read_source(events_dir(root) / ACKS)
    if not health.get('read_complete'):
        raise HTTPException(503, 'acknowledgement journal incomplete')
    return [r for r in rows if r.get('run_id') == run_id and r.get('generation') == generation
            and (recipient is None or r.get('recipient') == recipient)]


def acknowledgements(root: Path, run_id: str, generation: str, recipient: str | None = None) -> list[dict]:
    return _ack_rows(root, run_id, generation, recipient)[-100:]
