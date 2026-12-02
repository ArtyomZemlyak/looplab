"""Loopback HTTP tests for the armed meter ceiling across generation delta shapes."""

import json

import pytest

from tests.test_meter_counts_tool_call_deltas import (
    CEILING,
    FRAGMENTS,
    _call,
    _row,
    _usage_frames,
    meter,  # noqa: F401 - shared upstream and proxy fixture
)


@pytest.mark.parametrize(("shape", "text", "tools"), [
    ("TEXT", CEILING, 0),
    ("REASONING", CEILING, 0),
    ("TOOLS", 0, CEILING),
    ("LEGACY", 0, CEILING),
])
def test_runaway_deltas_share_the_same_ceiling(meter, shape, text, tools):
    base, log, _ = meter
    raw = _call(base, shape)
    row = _row(log)
    usage, = _usage_frames(raw)

    assert row["stream_cut_by"] == "meter_delta_ceiling"
    assert row["stream_aborted"] is True
    assert row["metered"] is True
    assert row["deltas_seen"] == usage["meter_forwarded_deltas"] == text
    assert row["tool_call_deltas_seen"] == usage["meter_forwarded_tool_call_deltas"] == tools
    assert usage["meter_cut_by"] == "delta_ceiling"
    assert usage["meter_delta_ceiling"] == CEILING
    assert raw.count(b"data: [DONE]") == 1


def test_legacy_function_call_below_ceiling_keeps_upstream_usage(meter, monkeypatch):
    monkeypatch.setenv("METER_STREAM_ADAPT", "1")
    base, log, _ = meter
    response = json.loads(_call(base, "LEGACY PRICED", stream=False))
    message = response["choices"][0]["message"]
    row = _row(log)
    assert message["function_call"] == {"name": "run", "arguments": '{"x": ' + "1" * (FRAGMENTS - 1)}
    assert response["usage"]["completion_tokens"] == 30
    assert row["tool_call_deltas_seen"] == FRAGMENTS
    assert row.get("stream_cut_by") is None
