"""Regression tests for malformed transport and interrupted harness state."""
import io
import json
from types import SimpleNamespace

import pytest

from looplab.harness import campaign_rbac, client_doctor, evaluation_faithfulness
from looplab.harness import gpu_telemetry, midrun_switch, protocol_epochs, report_bindings
from looplab.harness import report_delivery, stage_dag, status_projection
from looplab.harness.stdlib_mcp import StdlibMcpServer


def test_stdio_recovers_with_correct_rpc_codes_and_large_response():
    server = StdlibMcpServer("test")

    @server.tool()
    def big():
        return {"text": "é" * 100_000}

    @server.tool()
    def invalid():
        return {"value": float("nan")}

    output = io.BytesIO()
    server.run(stdin=io.BytesIO(
        b'\n{bad}\n{"jsonrpc":"2.0"}\n{"jsonrpc":"2.0","id":[],"method":"ping"}\n'
        b'{"jsonrpc":"2.0","id":1,"method":"notifications/unknown"}\n'
        b'{"jsonrpc":"2.0","id":2,"method":"ping","params":false}\n'
        b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"big"}}\n'
        b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"invalid"}}\n'
        b'{"jsonrpc":"2.0","id":5,"method":"ping"}'
    ), stdout=output)
    parse, request, request_id, method, params, big, invalid, ping = map(
        json.loads, output.getvalue().splitlines()
    )
    assert [row["error"]["code"] for row in (parse, request, request_id, method, params)] == [
        -32700, -32600, -32600, -32601, -32602
    ]
    assert request_id["id"] is None
    assert big["result"]["structuredContent"]["text"] == "é" * 100_000
    assert invalid["error"]["code"] == -32603
    assert ping["result"] == {}


@pytest.mark.parametrize("text_stream", [False, True])
def test_stdio_frame_counts_unicode_bytes_and_handles_partial_eof(text_stream):
    payload = '{"jsonrpc":"2.0","id":"é","method":"ping"}'
    wire = f"Content-Length: {len(payload.encode())}\r\n\r\n{payload}Content-Length: 9\r\n\r\n{{"
    stream = io.StringIO if text_stream else io.BytesIO
    output = stream()
    StdlibMcpServer("test").run(stdin=stream(wire if text_stream else wire.encode()), stdout=output)
    raw = output.getvalue()
    raw = raw.encode() if text_stream else raw
    header, rest = raw.split(b"\r\n\r\n", 1)
    size = int(header.split(b":", 1)[1])
    assert json.loads(rest[:size])["id"] == "é"
    assert json.loads(rest[size:].split(b"\r\n\r\n", 1)[1])["error"]["code"] == -32700


@pytest.mark.parametrize("bad_receipt", ["", "[]", "{}", '{"status":[]}', '{"status":"started"}'])
def test_dag_corrupt_receipt_preserved_and_independent_stage_runs(tmp_path, bad_receipt):
    journal = tmp_path / "journal"
    journal.mkdir()
    receipt = journal / "first.json"
    receipt.write_text(bad_receipt)
    stages = [
        {"id": name, "argv": [name], "outputs": [name], "needs": needs}
        for name, needs in (("first", []), ("child", ["first"]), ("independent", []))
    ]
    manifest = {"version": 1, "stages": stages,
                "inputs": {"dataset_schema": "a", "dataset_cutoff": "b", "checkpoint": None}}
    called = []

    def runner(name, **kwargs):
        called.append(name)
        (tmp_path / name).write_text(name)
        return {"status": "succeeded", "exit_code": 0}

    result = stage_dag.run_stage_dag(manifest, tmp_path, journal, runner=runner)
    assert called == ["independent"]
    assert result["first"]["status"] == "outcome_unknown"
    assert result["first"]["next_safe_action"] in {
        "inspect_producer_receipt", "reconcile_producer_attempt"
    }
    assert result["child"]["status"] == "blocked"
    assert result["independent"]["status"] == "succeeded"
    assert receipt.read_text() == bad_receipt
    stages[0]["needs"] = ["child"]
    with pytest.raises(ValueError, match="cyclic"):
        stage_dag.run_stage_dag(manifest, tmp_path, journal, runner=runner)


def test_midrun_rejects_boolean_step_and_corrupt_replay(tmp_path):
    checkpoint = {"version": 1, "attempt_id": "a", "incarnation": "i", "arm_id": "x",
                  "step": 1, "rank_metrics": {"0": {"loss": 1.0}}}
    request = {**checkpoint, "step": True, "verdict": "continue"}
    with pytest.raises(ValueError, match="subject mismatch"):
        midrun_switch.decide_midrun(tmp_path, checkpoint, request, workspace=tmp_path)
    request["step"] = 1
    midrun_switch.decide_midrun(tmp_path, checkpoint, request, workspace=tmp_path)
    next(tmp_path.glob("*.json")).write_text("[]")
    with pytest.raises(ValueError, match="invalid recorded"):
        midrun_switch.decide_midrun(tmp_path, checkpoint, request, workspace=tmp_path)


def test_status_budget_and_failed_native_action(tmp_path):
    row = dict.fromkeys(("mode", "status", "trust", "attempt_id", "incarnation",
                         "gate_verdict", "trace_export_health"), "🪁" * 100)
    projected = status_projection._projection(tmp_path, row, "fresh")
    assert len(status_projection.encode_status(projected)) <= 4096
    (tmp_path / "events.jsonl").write_text(json.dumps({
        "type": "node_failed", "data": {"node_id": 1, "generation": 0}
    }) + "\n")
    assert status_projection.attempt_status(tmp_path, timeout=1)["next_safe_action"] == "review_failure"
    (tmp_path / "events.jsonl").write_text('{"type":"node_failed","data":{"node_id":NaN}}\n')
    assert status_projection.attempt_status(tmp_path, timeout=1)["source_health"] == "unavailable"


def test_invalid_telemetry_is_a_miss_and_reservation_overflow_refused():
    collector = gpu_telemetry.AttemptGpuTelemetryCollector(attempt_id="a", devices=["fake"])
    reading = {"fake": {"sm_pct": 10**400}}
    assert not collector.poll_once(lambda devices: reading, timestamp=0)["devices"]
    assert not collector.poll_once(lambda devices: pytest.fail("invalid clock queried a device"),
                                   timestamp=float("nan"))["devices"]
    assert collector.summarize()["per_device"]["fake"]["missed_samples"] == 2
    with pytest.raises(ValueError, match="overflow"):
        gpu_telemetry.integrate_device_reservations([
            {"devices": ["fake1", "fake2"], "acquired_at": 0, "released_at": 1e308}
        ])


def test_report_outbox_rejects_incomplete_verified_receipt(tmp_path):
    outbox = report_delivery.PublicationOutbox(tmp_path, clock=lambda: 0)
    page = report_delivery.Page("header", "42", 1, b"example")
    digest = "a" * 64
    key = report_delivery.canonical_json_digest([page.slot, page.destination_id, digest])
    (tmp_path / f"{key}.json").write_text('{"status":"VERIFIED"}')
    with pytest.raises(ValueError, match="invalid publication outbox receipt"):
        outbox.deliver([page], fact_manifest_sha256=digest, gate_ready_at=0, adapter=None)


def test_doctor_refuses_error_content_and_reads_json_text_after_plain_text():
    result = SimpleNamespace(isError=True, structuredContent={"ready": True})
    with pytest.raises(ValueError, match="execution error"):
        client_doctor._extract_mcp_json(result)
    result = SimpleNamespace(content=[SimpleNamespace(text="Details"),
                                      SimpleNamespace(text='{"ready":true}')])
    assert client_doctor._extract_mcp_json(result) == {"ready": True}


def test_report_objective_ignores_same_named_secondary_metric():
    node = SimpleNamespace(status="evaluated", metric=0.4, extra_metrics={"objective": 0.9})
    assert report_bindings._measurement(node, "objective", "accuracy") == {
        "status": "recorded", "value": 0.4, "channel": "objective"
    }


def test_unbound_vector_and_epoch_remain_unavailable(tmp_path):
    assert evaluation_faithfulness.vector_verdict(
        {"node_id": 4, "attempt": 2, "status": "attested"},
        {"node_id": 4, "node_generation": 2}, "score"
    )["status"] == "unknown"
    ledger = protocol_epochs.ProtocolEpochLedger(tmp_path, "run")
    with pytest.raises(protocol_epochs.ProtocolEpochError, match="attempt identity"):
        ledger.attempt_epoch({"node_id": 4, "node_generation": 2})


def test_campaign_rejects_corrupt_principal_with_typed_refusal():
    with pytest.raises(campaign_rbac.CampaignRbacRefusal) as failure:
        campaign_rbac.authenticate_campaign_action(
            {"version": 1, "principals": {"executor": None}}, action="launch_gpu", token="test"
        )
    assert failure.value.code == "policy_invalid"


def test_emergency_midrun_decision_records_nonfinite_failure_evidence(tmp_path):
    checkpoint = {"version": 1, "attempt_id": "a", "incarnation": "i", "arm_id": "x",
                  "step": 1, "rank_metrics": {"0": {"loss": float("nan")}}}
    request = {**checkpoint, "verdict": "emergency_abort"}
    args = {"workspace": tmp_path, "emergency_rule": lambda ranks: True}
    first = midrun_switch.decide_midrun(tmp_path, checkpoint, request, **args)
    assert first["verdict"] == "emergency_abort"
    assert midrun_switch.decide_midrun(tmp_path, checkpoint, request, **args) == first


def test_dag_refuses_nonboolean_technical_retry_before_running(tmp_path):
    manifest = {
        "version": 1,
        "stages": [{"id": "fit", "argv": ["fit"], "outputs": ["out"],
                    "hypothesis": {"technical_retry": "false"}}],
        "inputs": {"dataset_schema": "a", "dataset_cutoff": "b", "checkpoint": None},
        "admission_registry": {"version": 1},
    }
    result = stage_dag.run_stage_dag(
        manifest, tmp_path, tmp_path / "journal",
        runner=lambda **kwargs: pytest.fail("a malformed technical retry reached the runner"),
    )
    assert result["fit"]["status"] == "blocked_by_admission"
    assert result["fit"]["code"] == "invalid_technical_retry"


def test_campaign_queue_rejects_integer_accounting_overflow(tmp_path):
    policy = tmp_path / "campaign_policy.json"
    campaign_rbac.create_campaign_policy(
        policy, role_tokens={"director": {"role": "director", "token": "director-token"}},
        budget_gpu_hours=1,
    )
    queue = campaign_rbac.CampaignNextStepQueue(tmp_path, policy_path=policy)
    queue.state_path.write_text(json.dumps({
        "version": 1, "committed_gpu_hours": 10 ** 400,
        "quarantine_overrun_gpu_hours": 0, "items": [],
    }), encoding="utf-8")
    with pytest.raises(campaign_rbac.CampaignRbacRefusal) as failure:
        queue.snapshot(token="director-token")
    assert failure.value.code == "queue_corrupt"


def test_telemetry_overflow_makes_mean_unavailable_instead_of_non_json():
    collector = gpu_telemetry.AttemptGpuTelemetryCollector(attempt_id="a", devices=["fake"])
    reading = {"fake": {"sm_pct": 1, "sec_per_step": 1e308}}
    for timestamp in (0, 1):
        collector.poll_once(lambda devices: reading, timestamp=timestamp)
    summary = collector.summarize()
    assert summary["per_device"]["fake"]["mean_sec_per_step"] is None
    json.dumps(summary, allow_nan=False)


def test_wrap_command_refuses_nonboolean_technical_retry_before_spawn(tmp_path):
    import sys
    from looplab.core.admission_registry import AdmissionRefusal
    from looplab.harness.external_attempts import wrap_command

    marker = tmp_path / "spawned"
    with pytest.raises(AdmissionRefusal) as exc_info:
        wrap_command(
            argv=[sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
            name="fit-arm",
            run_root=tmp_path / "runs",
            cwd=tmp_path,
            stage="fit",
            hypothesis={"factors": {"arch": "ut1"}, "technical_retry": "false"},
            admission_registry={"version": 1, "bugs": [], "kill_list": []},
        )
    assert exc_info.value.code == "invalid_technical_retry"
    assert not marker.exists()


def test_publication_outbox_rejects_overflowing_verified_timestamp(tmp_path):
    outbox = report_delivery.PublicationOutbox(tmp_path, clock=lambda: 10.0)
    page = report_delivery.Page("report", "42", 1, b"<p>ok</p>")
    digest = "b" * 64
    key = report_delivery.canonical_json_digest([page.slot, page.destination_id, digest])
    intent = {"key": [page.slot, page.destination_id, digest],
              "body_sha256": report_delivery._digest(page.body),
              "attachments": {}, "original_base_version": 1, "gate_ready_at": 1.0}
    (tmp_path / f"{key}.json").write_text(json.dumps({
        "intent": intent, "status": "VERIFIED", "base_version": 1,
        "published_version": 2, "readback_sha256": intent["body_sha256"],
        "attachments": {}, "put_pending": False, "verified_at": 10 ** 400, "rebases": [],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid publication outbox receipt"):
        outbox.deliver([page], fact_manifest_sha256=digest, gate_ready_at=1.0, adapter=None)
