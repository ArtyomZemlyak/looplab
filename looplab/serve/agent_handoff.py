"""Optional, addressed self-attested handoffs on LoopLab's existing durable outbox.

A handoff wakes a recipient; it does not validate readiness, grant authority or schedule work.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import unquote
from fastapi import HTTPException
from looplab.core.atomicio import append_jsonl_bytes_locked
from looplab.core.redact import redact_persisted_text
from looplab.events.replay import fold
from looplab.events.run_generation import run_generation_token
from looplab.serve.agent_events import (_lock, _read_outbox_state, _rotate_if_large,
    _write_json, check_hook_name, events_dir, OUTBOX, STATE, _OUTBOX_MAX_BYTES)


def publish(root: Path, run_id: str, generation: str, action_id: str, recipient: str,
            reason: str, next_read: str, urgency: str) -> dict:
    from looplab.harness.journals import read_event_source, read_source
    from looplab.core.run_ref import resolve_run_address
    address = resolve_run_address(root, run_id)
    if address.defect is not None:
        raise HTTPException(404, 'no such run')
    rd = address.path
    events = read_event_source(rd)
    if run_generation_token(events) != generation:
        raise HTTPException(409, 'run generation changed')
    uid = fold(events).run_uid
    recipient = check_hook_name(recipient)
    try:
        reason_sha256 = hashlib.sha256(reason.encode("utf-8")).hexdigest()
    except UnicodeEncodeError as exc:
        raise HTTPException(400, 'reason must be valid UTF-8') from exc
    reason = redact_persisted_text(reason, max_chars=300, entropy=False, single_line=True)
    # Allow encoded campaign separators while checking the decoded path that routers see.
    decoded = unquote(next_read)
    if (not re.fullmatch(r'/api/[A-Za-z0-9_./%:-]+', next_read)
            or not re.fullmatch(r'/api/[A-Za-z0-9_./:-]+', decoded)
            or '..' in next_read or '//' in decoded
            or any(part in ('.', '..') for part in decoded.split('/'))):
        raise HTTPException(400, 'next_read must be a relative API path')
    fields = {'run_id': run_id, 'run_uid': uid, 'generation': generation, 'action_id': action_id,
              'recipient_hook': recipient, 'reason': reason, 'next_read': next_read, 'urgency': urgency}
    legacy_digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    digest = hashlib.sha256(f'{legacy_digest}:{reason_sha256}'.encode()).hexdigest()
    key = f'{uid}:handoff:{action_id}'
    d = events_dir(root)
    with _lock(root):
        if run_generation_token(read_event_source(rd)) != generation:
            raise HTTPException(409, 'run generation changed')
        state = _read_outbox_state(d / STATE)
        actions = state.setdefault('handoff_actions', {})
        if not isinstance(actions, dict):
            raise HTTPException(503, 'handoff ledger malformed; operator recovery required')
        next_id = state.get('next_id', 0)
        retained = []
        for path in (d / f'{OUTBOX}.1', d / OUTBOX):
            source, health = read_source(path)
            if not health.get('read_complete'):
                raise HTTPException(503, 'outbox incomplete; operator recovery required')
            retained.extend(source)
        existing = next((row for row in retained if row.get('key') == key), None)
        if key in actions or existing is not None:
            known = actions[key] if key in actions else existing
            if (not isinstance(known, dict) or type(known.get('id')) is not int
                    or known['id'] < 0 or not isinstance(known.get('request_sha256'), str)):
                raise HTTPException(503, 'handoff receipt malformed; operator recovery required')
            known_digest = known['request_sha256']
            if known_digest not in (digest, legacy_digest):
                raise HTTPException(409, 'handoff action_id already used with different content')
            if key not in actions:
                actions[key] = {'id': known['id'], 'request_sha256': known_digest}
                state['next_id'] = max(next_id, known['id'] + 1)
                _write_json(d / STATE, state)
            return {'event_id': known['id'], 'request_sha256': known_digest, 'replayed': True}
        if len(actions) >= 20000:
            raise HTTPException(409, 'handoff idempotency ledger full; operator recovery required')
        max_id = max((r.get('id', -1) for r in retained if type(r.get('id')) is int), default=-1)
        eid = max(next_id, max_id + 1)
        row = {'id': eid, 'ts': time.time(), 'key': key, 'kind': 'agent_handoff', **fields,
               'summary': reason, 'owner': recipient, 'authority': 'notification_only',
               'request_sha256': digest}
        _rotate_if_large(d / OUTBOX, _OUTBOX_MAX_BYTES)
        append_jsonl_bytes_locked(d / OUTBOX, json.dumps(row, sort_keys=True).encode() + b'\n')
        actions[key] = {'id': eid, 'request_sha256': digest}
        state['next_id'] = eid + 1
        _write_json(d / STATE, state)
        return {'event_id': eid, 'request_sha256': digest, 'replayed': False}
