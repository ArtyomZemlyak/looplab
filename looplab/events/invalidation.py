"""Append-only evidence withdrawal and dependency propagation."""
from __future__ import annotations

import re
from collections import defaultdict, deque
from graphlib import TopologicalSorter

from looplab.events.types import EV_EVIDENCE_INVALIDATED


def node_evidence(node_id: int, attempt: int) -> str:
    return f"node:{node_id}:{attempt}"


def invalidated(events, dependencies=None) -> dict[str, str]:
    """Project direct revocations and mark every dependent item stale."""
    rows = {event.data["subject"]: "INVALIDATED" for event in events
            if event.type == EV_EVIDENCE_INVALIDATED and isinstance(event.data.get("subject"), str)}
    consumers = defaultdict(set)
    for consumer, producers in (dependencies or {}).items():
        for producer in producers:
            consumers[producer].add(consumer)
    queue = deque(rows)
    while queue:
        for consumer in consumers[queue.popleft()]:
            if consumer not in rows:
                rows[consumer] = "STALE"
                queue.append(consumer)
    return rows


def validate_publication(subject: str, *, dependencies: dict, evidence: set, events) -> None:
    """Refuse publication if any transitive dependency is missing or withdrawn."""
    status = invalidated(events, dependencies)
    pending = deque([subject])
    seen = set()
    graph = {}
    while pending:
        current = pending.popleft()
        if current in seen:
            continue
        seen.add(current)
        if current in status:
            raise ValueError(f"{current}: {status[current]}")
        if current in dependencies and dependencies[current]:
            graph[current] = dependencies[current]
            pending.extend(dependencies[current])
        elif current not in evidence:
            raise ValueError(f"{current}: unsynchronized evidence")
    tuple(TopologicalSorter(graph).static_order())


def bind_report_nodes(state, key_metrics: dict) -> None:
    """Require each published node reference to identify current, eligible evidence."""
    evaluated = {node.id: node for node in state.evaluated_nodes()}
    references = list(key_metrics.get("nodes", []))
    baseline = key_metrics.get("baseline_node_id")
    if baseline is not None and not any(ref["node_id"] == baseline for ref in references):
        references.append({"node_id": baseline, "label": "baseline"})
    for ref in references:
        node = evaluated.get(ref["node_id"])
        if node is None or ref.get("node_generation", node.attempt) != node.attempt:
            raise ValueError(f"node {ref['node_id']}: unsynchronized evidence")
        if node_evidence(node.id, node.attempt) in state.invalidated_evidence:
            raise ValueError(f"node {node.id}: INVALIDATED")
        ref["node_generation"] = node.attempt
    key_metrics["nodes"] = references


def revoke_evidence(store, subject: str, reason: str):
    """Append a withdrawal under the caller's offline run fence."""
    from looplab.core.redact import redact_persisted_text

    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", subject) \
            or not isinstance(reason, str) or not reason.strip():
        raise ValueError("revocation needs a valid evidence identity and reason")
    return store.append(EV_EVIDENCE_INVALIDATED, {
        "subject": subject, "reason": redact_persisted_text(reason, max_chars=500)})
