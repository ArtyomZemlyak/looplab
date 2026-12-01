import json
import threading

from looplab.harness import status_projection as status


def test_default_status_stays_under_4kib_and_separates_exit_lease_durability_and_gate(tmp_path):
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps({"mode": "imported", "process_exited": True,
                                  "lease_released": False, "artifacts_durable": None,
                                  "gate_verdict": "UNKNOWN", "trace_export_health": "degraded",
                                  "status": "succeeded", "metrics": {"raw": "a" * 8192}}))
    compare = status.compare_attempts([receipt] * 40)
    assert len(status.encode_status(compare)) < 4096 and compare["omitted"] > 0
    row = compare["attempts"][0]
    assert (row["process_exited"], row["lease_released"], row["artifacts_durable"]) == (
        True, False, None)
    assert (row["gate_verdict"], row["trace_export_health"], row["status"]) == (
        "UNKNOWN", "degraded", "succeeded")


def test_stalled_run_source_returns_bounded_stale_within_budget_without_blocking_healthy_runs(
        tmp_path, monkeypatch):
    first = tmp_path / "cached"
    second = tmp_path / "healthy"
    release = threading.Event()

    def source(path):
        return {"mode": "imported", "status": "succeeded"}

    monkeypatch.setattr(status, "_read_source", source)
    assert status.attempt_status(first)["source_health"] == "fresh"

    def stalled(path):
        if path == first:
            release.wait(5)
        return source(path)

    monkeypatch.setattr(status, "_read_source", stalled)
    try:
        assert status.attempt_status(first, timeout=0.01)["source_health"] == "stale"
        assert status.attempt_status(second)["source_health"] == "fresh"
    finally:
        release.set()


def test_http_native_status_uses_same_projection(tmp_path):
    from fastapi.testclient import TestClient

    from looplab.serve.server import make_app

    run = tmp_path / "offline"
    run.mkdir()
    with (run / "events.jsonl").open("w") as stream:
        stream.write(json.dumps({"type": "node_evaluated", "data": {"node_id": 1}}) + "\n")
    response = TestClient(make_app(tmp_path)).get("/api/runs/offline/attempt-status")
    assert response.status_code == 200
    assert response.json() == status.compare_attempts([run])


def test_concurrent_uncached_status_reads_both_receive_fresh_projection_and_surface_revocation(
        tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    run = tmp_path / "concurrent-run"
    run.mkdir()
    entered = threading.Event()
    proceed = threading.Event()

    def slow_healthy(path):
        entered.set()
        proceed.wait(1.0)
        return {"mode": "native", "status": "node_evaluated", "trust": "evaluator_verified"}

    monkeypatch.setattr(status, "_read_source", slow_healthy)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(status.attempt_status, run, timeout=1.0)
        assert entered.wait(1.0)
        f2 = pool.submit(status.attempt_status, run, timeout=1.0)
        proceed.set()
        r1, r2 = f1.result(), f2.result()
    assert r1["source_health"] == r2["source_health"] == "fresh"

    revoked_run = tmp_path / "revoked-run"
    revoked_run.mkdir()
    monkeypatch.undo()
    (revoked_run / "events.jsonl").write_text(
        json.dumps({"type": "node_evaluated", "data": {
            "node_id": 2, "generation": 0, "attempt": 1, "gate_verdict": "PASS"}}) + "\n"
        + "{corrupt-partial-line\n"
        + json.dumps({"type": "evidence_invalidated", "data": {
            "subject": "node:2:1", "reason": "bad split"}}) + "\n",
        encoding="utf-8",
    )
    proj = status.attempt_status(revoked_run)
    assert proj["status"] == "INVALIDATED"
    assert proj["trust"] is None and proj["gate_verdict"] is None
