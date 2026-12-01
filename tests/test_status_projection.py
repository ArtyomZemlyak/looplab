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
        + json.dumps({"type": "evidence_invalidated", "data": {
            "subject": "node:2:0", "reason": "bad split"}}) + "\n"
        + '{"type": "partial_unflushed_tail_without_newline"',
        encoding="utf-8",
    )
    proj = status.attempt_status(revoked_run)
    assert proj["source_health"] == "fresh"
    assert proj["status"] == "INVALIDATED"
    assert proj["trust"] is None and proj["gate_verdict"] is None


def test_status_reads_revocations_past_512kib_uses_generation_key_and_fails_closed_on_corrupt_line(
    tmp_path,
):
    """P1-07 + C5-01 regression: revocations >512 KiB from EOF remain enforced for both native and
    imported attempts; generation (not repair ordinal) keys `node:<id>:<generation>` across resets;
    complete corrupt JSON lines fail closed with `source_health == 'unavailable'`."""
    filler_line = json.dumps({"type": "phase_progress", "data": {"pad": "x" * 1024}}) + "\n"
    filler_700k = filler_line * 720  # > 700 KiB

    # 1. Native run with node_reset to generation 2, repair attempt 0, revoked >700 KiB before EOF!
    nat = tmp_path / "native-long"
    nat.mkdir()
    (nat / "events.jsonl").write_text(
        json.dumps({"type": "node_created", "data": {"node_id": 8}}) + "\n"
        + json.dumps({"type": "node_reset", "data": {"node_id": 8, "generation": 0}}) + "\n"
        + json.dumps({"type": "node_reset", "data": {"node_id": 8, "generation": 1}}) + "\n"
        + json.dumps({"type": "node_evaluated", "data": {
            "node_id": 8, "generation": 2, "attempt": 0, "gate_verdict": "PASS"}}) + "\n"
        # Late stale terminal from abandoned generation 1 must be ignored:
        + json.dumps({"type": "node_failed", "data": {
            "node_id": 8, "generation": 1, "attempt": 0}}) + "\n"
        + json.dumps({"type": "evidence_invalidated", "data": {
            "subject": "node:8:2", "reason": "leaky feature"}}) + "\n"
        + filler_700k,
        encoding="utf-8",
    )
    nat_proj = status.attempt_status(nat, timeout=2.0)
    assert nat_proj["source_health"] == "fresh"
    assert nat_proj["status"] == "INVALIDATED"
    assert nat_proj["trust"] is None and nat_proj["gate_verdict"] is None

    # 2. Imported attempt whose `import:<id>` revocation sits >700 KiB before EOF!
    imp_run = tmp_path / "imp-long"
    (imp_run / "imported-attempts").mkdir(parents=True)
    imp_receipt = imp_run / "imported-attempts" / "ext-a.json"
    imp_receipt.write_text(
        json.dumps({
            "mode": "imported",
            "attempt_id": "ext-a",
            "status": "succeeded",
            "trust": "evaluator_verified",
            "gate_verdict": "PASS",
        }),
        encoding="utf-8",
    )
    (imp_run / "events.jsonl").write_text(
        json.dumps({"type": "evidence_invalidated", "data": {
            "subject": "import:ext-a", "reason": "corrupt manifest"}}) + "\n"
        + filler_700k,
        encoding="utf-8",
    )
    imp_proj = status.attempt_status(imp_receipt, timeout=2.0)
    assert imp_proj["source_health"] == "fresh"
    assert imp_proj["status"] == "INVALIDATED"
    assert imp_proj["trust"] is None

    # 3. Malformed complete `\n`-terminated JSON row fails closed (`unavailable`, never `fresh`)!
    corrupt_run = tmp_path / "corrupt-log"
    corrupt_run.mkdir()
    (corrupt_run / "events.jsonl").write_text(
        json.dumps({"type": "node_evaluated", "data": {"node_id": 1, "generation": 0}}) + "\n"
        + "{corrupt-complete-row\n",
        encoding="utf-8",
    )
    bad_proj = status.attempt_status(corrupt_run, timeout=1.0)
    assert bad_proj["source_health"] == "unavailable"
    assert bad_proj["status"] is None and bad_proj["trust"] is None
