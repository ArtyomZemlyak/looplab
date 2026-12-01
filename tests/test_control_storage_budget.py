"""Diagnostic trace growth yields before authoritative event and command storage."""
from __future__ import annotations

import json

import pytest

from looplab.core.trace_append import (SPAN_APPEND_JOURNAL_NAME, SPAN_INDEX_NAME,
                                       TraceQuotaExceeded)
from looplab.core.tracing import JsonlSpanExporter
from looplab.events.eventstore import EventStore


def _trace_bytes(path):
    return sum(candidate.stat().st_size for candidate in
               (path, path.with_name(SPAN_INDEX_NAME), path.with_name(SPAN_APPEND_JOURNAL_NAME))
               if candidate.exists())


def test_span_flood_hits_trace_quota_while_eventstore_and_receipts_stay_writable(tmp_path):
    path = tmp_path / "run" / "spans.jsonl"
    writer = JsonlSpanExporter(path, max_total_bytes=1024, control_reserve_bytes=0)
    with pytest.raises(TraceQuotaExceeded):
        for index in range(100):
            writer.export({"name": f"span-{index}", "attributes": {"payload": "x" * 128}})
    assert _trace_bytes(path) <= 1024
    assert writer._quota_exhausted is True
    with pytest.raises(TraceQuotaExceeded):
        writer.export({"name": "still-degraded"})

    store = EventStore(path.with_name("events.jsonl"))
    store.append("run_started", {"run_id": "run", "task_id": "task", "goal": "g",
                                 "direction": "max"})
    store.append("node_evaluated", {"node_id": 0, "generation": 0, "attempt": 0, "metric": 1.0})
    assert [event.type for event in store.read_all()] == ["run_started", "node_evaluated"]
    receipt = path.with_name(".commands") / "receipt.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({"status": "succeeded", "receipt_id": "r1"}), encoding="utf-8")
    assert json.loads(receipt.read_text())["status"] == "succeeded"


def test_free_reserve_refuses_trace_before_its_first_row_not_the_control_plane(tmp_path, monkeypatch):
    import looplab.core.trace_append as trace_append

    monkeypatch.setattr(trace_append.shutil, "disk_usage",
                        lambda path: type("Usage", (), {"free": 128})())
    writer = JsonlSpanExporter(tmp_path / "spans.jsonl", max_total_bytes=1024 * 1024,
                               control_reserve_bytes=256)
    with pytest.raises(TraceQuotaExceeded):
        writer.export({"name": "must-not-land"})
    assert (tmp_path / "spans.jsonl").stat().st_size == 0
    assert not (tmp_path / SPAN_APPEND_JOURNAL_NAME).exists()
    store = EventStore(tmp_path / "events.jsonl")
    store.append("run_started", {"run_id": "run"})
    assert len(store.read_all()) == 1
