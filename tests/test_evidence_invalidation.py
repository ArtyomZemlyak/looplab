import json

import pytest

from looplab.events.eventstore import EventStore
from looplab.events.invalidation import invalidated, node_evidence, revoke_evidence, validate_publication
from looplab.events.replay import fold
from looplab.harness.attempt_import import ingest_attempt


def test_node_revocation_removes_incumbent_and_propagates_to_bound_comparisons_and_exports(tmp_path):
    store = EventStore(tmp_path / "events.jsonl")
    store.append("run_started", {"direction": "max", "run_id": "test"})
    for idx, metric in ((0, 100), (1, 80)):
        store.append("node_created", {"node_id": idx, "idea": {"operator": "draft"},
                                      "code": "", "files": {}, "operator": "draft",
                                      "parent_ids": []})
        store.append("node_evaluated", {"node_id": idx, "metric": metric})
    assert fold(store.read_all()).best_node_id == 0
    key = node_evidence(0, 0)
    revoke_evidence(store, key, "wrong protocol")
    events = store.read_all()
    state = fold(events)
    assert state.best_node_id == 1
    assert state.nodes[0].metric == 100
    assert invalidated(events, {"comparison:abc": [key], "claim:xyz": ["comparison:abc"],
                                "export:report": ["claim:xyz"]}) == {
        key: "INVALIDATED", "comparison:abc": "STALE", "claim:xyz": "STALE",
        "export:report": "STALE"}


def test_publication_validator_refuses_unsynced_report_and_posthoc_ingest_cannot_erase_revocation(
        tmp_path):
    key = "import:attempt-a"
    store = EventStore(tmp_path / "events.jsonl")
    with pytest.raises(ValueError, match="unsynchronized"):
        validate_publication("report:1", dependencies={"report:1": [key]},
                             evidence=set(), events=[])
    manifest = tmp_path / "attempt.json"
    manifest.write_text(json.dumps({"version": 1, "attempt_id": "attempt-a", "exit_code": 0}))
    ingest_attempt(manifest, tmp_path, apply=True)
    revoke_evidence(store, key, "input snapshot withdrawn")
    replayed = ingest_attempt(manifest, tmp_path, apply=True)
    assert replayed["replayed"]
    with pytest.raises(ValueError, match="STALE"):
        validate_publication("report:1", dependencies={"report:1": [key]},
                             evidence={key}, events=store.read_all())


def test_external_report_publication_rejects_an_unsynchronized_reference(tmp_path):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from looplab.core.models import RunState
    from looplab.serve.control_validation import _normalize_report_generated

    ctx = SimpleNamespace(data={"content": {"headline": "Result", "key_metrics": {
        "metrics": [{"key": "score"}], "nodes": [{"node_id": 37}]}}},
        state=RunState)
    with pytest.raises(HTTPException, match="unsynchronized evidence") as refusal:
        _normalize_report_generated(ctx)
    assert refusal.value.status_code == 409


def test_bind_report_nodes_does_not_mutate_caller_dicts(tmp_path):
    from looplab.events.invalidation import bind_report_nodes

    store = EventStore(tmp_path / "events.jsonl")
    store.append("run_started", {"direction": "max", "run_id": "test"})
    store.append("node_created", {"node_id": 0, "idea": {"operator": "draft"},
                                  "code": "", "files": {}, "operator": "draft", "parent_ids": []})
    store.append("node_evaluated", {"node_id": 0, "metric": 1.0})
    state = fold(store.read_all())
    original_ref = {"node_id": 0}
    km = {"nodes": [original_ref]}
    bind_report_nodes(state, km)
    assert "node_generation" not in original_ref
    assert km["nodes"][0]["node_generation"] == 0
