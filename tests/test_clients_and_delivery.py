"""Lane 9 contract, delivery, and web tests against the frozen kernel."""

from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
import warnings

import pytest
from starlette.exceptions import StarletteDeprecationWarning

# The frozen environment provides the legacy HTTPX backend required by this TestClient.
with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*",
                            category=StarletteDeprecationWarning, module=r"fastapi\.testclient")
    from fastapi.testclient import TestClient

from looplab.adapters.delivery.confluence_plugin import ConfluencePublisher, Page
from looplab.adapters.delivery.mlflow_sink import FileTracker, MLflowSink, MLflowRESTTracker
from looplab.adapters.delivery.outbox_publisher import (
    ApprovalSelection, PublicationDraft, PublicationOutbox, PublicationPhase, PublicationPreview, PublicationStatus,
)
from looplab.clients import cli, guide, http_server
from looplab.clients.sdk import OWNER_HEADER, WORKER_HEADER, LoopLabClient, Reply, dispatch
from looplab.clients.stdlib_mcp import MCPServer
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.protocol.schema_gen import mcp_tools, openapi_schema
from looplab.web.app import create_app

_START = {
    "create_spec": {"study_id": "ranking", "task_key": "retrieval"},
    "domain": "search",
    "protocol": {"eval_contracts": [{"eval_contract_id": "quality", "closure_sha256": "score",
                                      "release_id": "r1", "endpoint": "ndcg"}]},
    "idempotency_key": "create-ranking",
}
_OWNER = {OWNER_HEADER: "owner-key"}


def _auth(lab):
    return http_server.HeaderAuth(
        owners={"owner-key": lab.owner}, workers={
            "worker-key": lab.worker, "event-key": replace(lab.worker, capabilities=("read_events",)),
        },
    )


def _submit(attempt, *, kind="adopt", **payload):
    return {
        "study_id": "ranking", "idempotency_key": "submit-" + attempt, "protocol_rev": 1, "driver_term": 1,
        "kind": kind, "payload": {
            "experiment_id": "experiment-" + attempt, "attempt_id": attempt, "arm_name": "Arm " + attempt,
            "eval_contract_id": "quality", "source_digest": "source", "applied_config_digest": "config", **payload,
        },
    }


def _tools_call(server, verb, args):
    request = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": verb, "arguments": args}}
    result = server.handle(request)["result"]
    return result["content"][0]["text"].encode(), result["isError"]


def test_generated_command_transport_parity(lab):
    client = LoopLabClient(lab.service, lab.owner)
    mcp = MCPServer(client)
    app = http_server.create_app(lab.service, auth=_auth(lab))
    with TestClient(app) as http:
        assert http.get("/openapi.json").json() == openapi_schema()
        assert {tool["name"] for tool in mcp_tools()} == {"start", "submit", "ack", "finish", "status", "next"}

        def same(verb, arguments, status=200):
            cli_stdout = StringIO()
            args = [verb, "--json", "--request", json.dumps(arguments)]
            assert cli.main(args, client=client, stdout=cli_stdout) == int(status >= 400)
            sdk_reply = client.invoke(verb, arguments)
            wire_verb = "next" if verb == "wait" else verb
            mcp_body, mcp_error = _tools_call(mcp, wire_verb, arguments)
            response = http.post("/v1/" + wire_verb, json=arguments, headers=_OWNER)
            assert response.status_code == sdk_reply.status == status
            assert mcp_error == (status >= 400)
            assert response.content == mcp_body == d.canonical_json(sdk_reply.body) == cli_stdout.getvalue().encode()
            return response.json()

        assert same("start", _START)["response"]["study"]["driver_term"] == 1
        assert same("start", {**_START, "takeover": True}, 409)["code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"
        assert same("submit", _submit("first"))["response"]["attempt"]["state"] == "SUCCEEDED"
        bad_submit = {**_submit("second"), "protocol_rev": 2}
        assert same("submit", bad_submit, 409)["error"]["code"] == "PROTOCOL_REV_CONFLICT"
        assert same("status", {"study_id": "ranking"})["science"]["attempts"] == 1
        assert same("status", {"detail": "unknown"}, 400)["code"] == "INVALID_REQUEST"
        envelope = d.TaskEnvelope("check", "input", 1, "receipt/v1")
        lab.authority.add_obligation(d.Obligation("check", "ns", "ranking", "check", envelope))
        assert same("next", {"study_id": "ranking"})["obligation"]["state"] == "PENDING"
        claim = same("next", {"study_id": "ranking", "claim": True, "idempotency_key": "claim"})
        assert claim["response"]["claim"]["claim_rev"] == 1
        ack = same("ack", {"obligation_id": "check", "claim_rev": 1, "envelope": d.to_wire(envelope),
                           "status": "ok", "payload": {"verified": True}, "idempotency_key": "ack-check"})
        assert ack["response"]["obligation"]["state"] == "SATISFIED"
        finish = same("finish", {"study_id": "ranking", "intent": "complete", "summary": "Done", "fact_refs": [],
                                 "protocol_rev": 1, "driver_term": 1, "idempotency_key": "finish"})
        assert finish["response"]["study"]["state"] == "COMPLETED"
        assert same("wait", {"targets": ["ranking", "first", "check"], "timeout_s": 0})["timed_out"] is False
    assert [row.event_type for row in lab.authority.journal].count("study.started") == 1
    assert [row.event_type for row in lab.authority.journal].count("attempt_adopted") == 1


def test_sdk_retries_lost_reply_and_fences_old_driver(lab):
    owner = LoopLabClient(lab.service, lab.owner)
    owner.start(_START)
    calls = []

    def lost_once(verb, arguments):
        reply = dispatch(lab.service, lab.driver, verb, arguments)
        if verb == "submit":
            calls.append(dict(arguments))
            if len(calls) == 1:
                raise BrokenPipeError
        return reply

    # A different principal takes a fresh seat after explicit owner handoff.
    driver = LoopLabClient(transport=lost_once, backoff_s=0, key_factory=lambda: "lost-reply-key")
    takeover = driver.start(study_id="ranking", takeover=True, idempotency_key="takeover")
    assert takeover["response"]["driver"]["driver_term"] == 2
    request = _submit("lost")
    for field in ("protocol_rev", "driver_term", "idempotency_key"):
        request.pop(field)
    assert driver.submit(request)["response"]["attempt"]["attempt_id"] == "lost"
    assert calls[0] == calls[1]
    assert (calls[0]["protocol_rev"], calls[0]["driver_term"], calls[0]["idempotency_key"]) == (1, 2, "lost-reply-key")
    assert sum(row.event_type == "attempt_adopted" for row in lab.authority.journal) == 1

    owner.start(study_id="ranking", takeover=True)
    stale = _submit("stale")
    stale.pop("driver_term")
    with pytest.raises(ProtocolError) as error:
        driver.submit(stale)
    assert error.value.code == ErrorCode.STALE_DRIVER_TERM
    assert calls[-1]["driver_term"] == 2


def test_cli_generated_flags_and_guide(lab, tmp_path):
    client = LoopLabClient(lab.service, lab.owner)
    out = StringIO()
    assert cli.main(["start", "--create-spec", '{"study_id":"generated","task_key":"demo"}', "--domain", "tests",
                     "--json"], client=client, stdout=out) == 0
    assert json.loads(out.getvalue())["response"]["study"]["study_id"] == "generated"
    out = StringIO()
    assert cli.main(["guide"], stdout=out) == 0
    assert 180 <= len(out.getvalue().split()) <= 400
    assert all(item in out.getvalue() for item in ("ll wrap", "ll adopt", "ll wait", "ll stage checkpoint"))
    paths = guide.generate(tmp_path)
    assert guide.generate(tmp_path) == paths
    assert (tmp_path / "AGENTS.md").read_text() == out.getvalue()
    assert len((tmp_path / "SKILL.md").read_text().split()) <= 400
    assert set(json.loads((tmp_path / "hooks.json").read_text())["hooks"]) == {"PreToolUse", "Stop"}
    reply = StringIO()
    guide.run_hook("PreToolUse", StringIO('{"hook_event_name":"PreToolUse"}'), reply)
    assert "Plain bash" in json.loads(reply.getvalue())["hookSpecificOutput"]["additionalContext"]


def test_cli_stages_submit_to_authority(lab, tmp_path):
    client = LoopLabClient(lab.service, lab.owner)
    client.start(_START)
    stage_file = tmp_path / "stages.yaml"
    stage_file.write_text("api_version: looplab.stages/v1\nstages:\n"
                          "  - id: prep\n    role: prepare\n    run: {argv: [true-command]}\n")
    output = StringIO()
    request = _submit("staged", kind="experiment")
    assert cli.main(["submit", "--request", json.dumps(request), "--stages", str(stage_file), "--json"],
                    client=client, stdout=output) == 0
    stages = json.loads(output.getvalue())["response"]["stages"]
    assert stages[0]["spec"]["argv"] == ["true-command"]
    assert stages[0]["state"] == "READY"


def test_compact_meter_with_unicode_and_thousand_experiments(lab):
    client = LoopLabClient(lab.service, lab.owner)
    client.start(_START)
    snapshot = lab.authority.rows["ns"]
    contract = snapshot.revisions[0].eval_contracts[0]
    attempts = tuple(d.Attempt(f"attempt-{i}", f"experiment-{i}", "ranking", 1, 1, "code", "config")
                     for i in range(1000))
    experiments = tuple(d.Experiment(row.experiment_id, "ranking", "Unicode arm β", contract, 1) for row in attempts)
    obligations = tuple(d.Obligation("check-" + str(i) + "界" * 180, "ns", "ranking", "test",
                                     d.TaskEnvelope(f"ob-{i}", "source", 1, "schema")) for i in range(1000))
    lab.authority.rows["ns"] = replace(snapshot, attempts=attempts, experiments=experiments, obligations=obligations)
    with TestClient(http_server.create_app(lab.service, auth=_auth(lab))) as http:
        response = http.post("/v1/status", json={}, headers=_OWNER)
    assert len(response.content) <= 2048
    assert response.json()["science"]["attempts"] == 1000
    assert response.json()["overflow"]["items"] > 0
    out = StringIO()
    assert cli.main(["status"], client=client, stdout=out) == 0
    assert len(out.getvalue().encode()) <= 2048
    assert _tools_call(MCPServer(client), "status", {})[0] == response.content


def test_stdlib_stdio_framing_and_schema(lab):
    messages = [
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}',
        '{"jsonrpc":"2.0","method":"notifications/initialized"}',
        '{"jsonrpc":"2.0","id":2,"method":"tools/list"}',
        'bad-json',
        '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"wait"}}',
    ]
    reply = StringIO()
    MCPServer(LoopLabClient(lab.service, lab.owner)).serve(StringIO("\n".join(messages)), reply)
    init, listing, parse_error, unknown_tool = map(json.loads, reply.getvalue().splitlines())
    assert init["result"]["protocolVersion"] == "2024-11-05"
    assert listing["result"]["tools"] == mcp_tools()
    assert parse_error["error"]["code"] == -32700
    assert unknown_tool["error"]["code"] == -32602


def test_mcp_keeps_serving_after_an_unencodable_tool_result() -> None:
    server = MCPServer(LoopLabClient(transport=lambda _verb, _args: Reply(
        200, {"study": "trial", "state": "OPEN", "value": float("nan")},
    )))
    output = StringIO()
    server.serve(StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"status"}}\n'
        '{"jsonrpc":"2.0","id":2,"method":"ping"}\n',
    ), output)
    failed, ping = map(json.loads, output.getvalue().splitlines())
    assert failed == {
        "jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "Tool response could not be encoded"},
    }
    assert ping == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_sdk_uses_http_status_for_retry_when_refusal_fields_are_malformed() -> None:
    body = {"code": "INVALID_REQUEST", "message": "bad reply", "retryable": "true"}
    error = Reply(400, body).error()
    assert error is not None and error.code == ErrorCode.EXECUTION_UNKNOWN and not error.detail.retryable
    unavailable = Reply(503, body).error()
    assert unavailable is not None and unavailable.code == ErrorCode.EXECUTION_UNKNOWN
    assert unavailable.detail.retryable


def test_stdlib_mcp_starts_without_site_packages():
    request = '{"jsonrpc":"2.0","id":9,"method":"tools/list"}\n'
    process = subprocess.run(
        [sys.executable, "-S", "-m", "looplab.clients.stdlib_mcp"], input=request, text=True,
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True, timeout=5, check=True,
    )
    assert json.loads(process.stdout)["result"]["tools"] == mcp_tools()
    assert not process.stderr


def test_sdk_http_endpoint_roundtrip(lab, monkeypatch):
    class Connection:
        def __init__(self, host, port, *, timeout):
            assert (host, port) == ("localhost", 8765) and timeout > 0

        def request(self, method, path, *, body, headers):
            self.result = http.request(method, path, content=body, headers=headers)

        def getresponse(self):
            from types import SimpleNamespace

            return nullcontext(SimpleNamespace(status=self.result.status_code, read=lambda: self.result.content))

        def close(self):
            return None

    monkeypatch.setattr("looplab.clients.sdk.http_client.HTTPConnection", Connection)
    with TestClient(http_server.create_app(lab.service, auth=_auth(lab))) as http:
        client = LoopLabClient(url="http://localhost:8765", owner_token="owner-key")
        assert client.start(_START)["response"]["study"]["study_id"] == "ranking"
        assert client.status(study_id="ranking")["state"] == "OPEN"
        assert client.next(claim=True)["obligation"] is None


def test_scoped_http_auth_guards_control_and_events(lab):
    app = http_server.create_app(lab.service, auth=_auth(lab))
    with TestClient(app) as http:
        for headers in ({}, {OWNER_HEADER: "worker-key"}, {**_OWNER, WORKER_HEADER: "worker-key"}):
            assert http.post("/v1/start", json=_START, headers=headers).status_code == 401
        forbidden = http.post("/v1/start", json=_START, headers={WORKER_HEADER: "worker-key"})
        assert forbidden.status_code == 403
        assert http.post("/v1/start", json=_START, headers=_OWNER).status_code == 200
        assert http.get("/api/events", headers={WORKER_HEADER: "worker-key"}).status_code == 403
        page = http.get("/api/events", headers={WORKER_HEADER: "event-key"}).json()
        assert [row["event_type"] for row in page["items"]] == ["study.started"]
        assert http.post("/v1/status", content=b'{"detail":NaN}', headers=_OWNER).status_code == 400
        assert http.post("/v1/wait", json={"targets": ["ranking"]}, headers=_OWNER).status_code == 404


def test_mlflow_retries_incomplete_http_page_without_advancing_cursor(tmp_path):
    from http.client import IncompleteRead

    stop = Event()
    requests = []

    class Interrupted:
        def request(self, method, url):
            requests.append((method, url))
            if len(requests) == 1:
                raise IncompleteRead(b"partial")
            stop.set()
            return Reply(200, {"items": []})

    sink = MLflowSink(tmp_path / "delivery.sqlite")
    sink.serve(FileTracker(tmp_path / "tracking"), source="feed", transport=Interrupted(), stop=stop, interval_s=.01)
    assert requests == [("GET", "/api/events?after=0")] * 2


def test_mlflow_event_sink_queues_while_tracker_is_stalled(tmp_path):
    sink = MLflowSink(tmp_path / "delivery.sqlite")
    tracked = FileTracker(tmp_path / "tracking")
    slow, release = Event(), Event()

    class Tracker:
        def record(self, event):
            slow.set()
            assert release.wait(5)
            tracked.record(event)

    live = d.AuthorityEvent("e1", "ns", "attempt.settled", "runner", {
        "metrics": {"ndcg": 0.9}, "params": {"depth": 7}, "artifacts": [{"sha256": "weights"}],
    }, seq=1)
    embargoed = replace(live, event_id="e2", seq=2, visibility_class="embargoed", payload={"secret": 99})
    batch = d.DeliveryBatch((live, embargoed), d.Cursor(2))
    queued = sink.deliver(batch, d.ActionKey("a"))
    assert queued.delivered == 0
    thread = Thread(target=sink.drain, args=(Tracker(),))
    thread.start()
    try:
        assert slow.wait(5)
        assert not list((tmp_path / "tracking").iterdir())
        assert sink.deliver(batch, d.ActionKey("b")).delivered == 0
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert MLflowSink(tmp_path / "delivery.sqlite").drain(tracked) == 0
    assert sink.deliver(batch, d.ActionKey("a")) == d.DeliveryReceipt(d.Cursor(2), 1)
    assert sink.deliver(batch, d.ActionKey("b")).delivered == 1
    artifact, = (tmp_path / "tracking").glob("*.json")
    record = json.loads(artifact.read_text())
    assert record["metrics"] == {"ndcg": 0.9} and record["params"] == {"depth": 7}
    assert record["artifacts"] == [{"sha256": "weights"}]
    with pytest.raises(ProtocolError) as error:
        sink.deliver(d.DeliveryBatch((), d.Cursor(2)), d.ActionKey("a"))
    assert error.value.code == ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH


def test_mlflow_http_tail_keeps_cursor_and_uploads_artifact(lab, tmp_path):
    client = LoopLabClient(lab.service, lab.owner)
    client.start(_START)
    raw = b"binary artifact"
    ref = lab.artifacts.put(d.BlobPut(), [raw], lab.owner).ref
    client.submit(_submit("first", self_reported_metrics={"ndcg": 0.5}, artifacts=[d.to_wire(ref)]))
    fake_http = TestClient(http_server.create_app(lab.service, auth=_auth(lab)))

    class EventFeed:
        def request(self, method, path):
            response = fake_http.request(method, path, headers={WORKER_HEADER: "event-key"})
            return Reply(response.status_code, response.json())

    calls = []

    class TrackingAPI:
        def request(self, method, path, body=None, **kwargs):
            calls.append((method, path, kwargs.get("data", body)))
            return Reply(200, {})

    spool = tmp_path / "tail.sqlite"
    sink = MLflowSink(spool)
    assert sink.poll(EventFeed(), source="test") == 2
    assert MLflowSink(spool).poll(EventFeed(), source="test") == 0
    tracker = MLflowRESTTracker("http://localhost", "run", "experiment/run/artifacts",
                                read_artifact=lambda ref, ns: lab.artifacts.blobs[ns, ref])
    tracker.transport = TrackingAPI()
    assert sink.drain(tracker) == 2
    batch, = [call for call in calls if call[0] == "POST"]
    assert batch[2]["metrics"][0]["key"] == "self_reported/ndcg"
    assert len([call for call in calls if call[0] == "PUT" and call[1].endswith(".json")]) == 2
    assert ("PUT", "/api/2.0/mlflow-artifacts/artifacts/experiment/run/artifacts/blobs/" + ref.sha256, raw) in calls


class _Confluence:
    def __init__(self):
        self.pages = {}
        self.writes = []
        self.mismatch = False
        self.fail_reads = False

    def get(self, page_id):
        if self.fail_reads:
            raise OSError("Temporary read failure")
        return self.pages.get(page_id)

    def find(self, space, title):
        return next((page for page in self.pages.values() if (page.space, page.title) == (space, title)), None)

    def write(self, preview, storage, base_version, key):
        from looplab.adapters.delivery.confluence_plugin import publication_action_marker

        self.writes.append((preview, base_version, key))
        page = Page(
            preview.page_id or "new-id", preview.space, preview.title,
            str(int(base_version or 0) + 1), storage, preview.expected_parent_id,
            publication_action_marker(key),
        )
        self.pages[page.page_id] = replace(page, storage=storage + " changed") if self.mismatch else page
        return page


_CONTENT = b"<p>Study findings</p>"


def _publication(outbox, phase, key, *, page_id=None, base=None):
    target = d.PublicationTarget("confluence", page_id or f"space/title/{key}", "ns")
    draft = PublicationDraft(target, PublicationPreview("712", "Ranking scorecard " + key, page_id),
                             d.ArtifactRef(sha256(_CONTENT).hexdigest()), phase, base, "ranking")
    return outbox.enqueue(draft, d.ActionKey(key))


def _selection(job):
    return ApprovalSelection(job.key, job.revision, job.draft.digest)


def test_confluence_requires_exact_approval_and_flags_readback_mismatch(lab, tmp_path):
    db = tmp_path / "publication.sqlite"
    outbox = PublicationOutbox(db)
    remote = _Confluence()
    publisher = ConfluencePublisher(outbox, remote, lambda ref, ns: _CONTENT, namespace_id="ns")
    job = _publication(outbox, PublicationPhase.PRE_RUN, "design")
    assert job.draft.preview.title == "Ranking scorecard design"
    with pytest.raises(ProtocolError) as missing:
        outbox.deliver("ns", job.key, publisher)
    assert missing.value.code == ErrorCode.FORBIDDEN_CAPABILITY
    with pytest.raises(ProtocolError):
        publisher.publish(d.ApprovedPublication(job.draft.target, job.draft.content_ref, "forged"), job.key)
    with pytest.raises(ProtocolError):
        outbox.approve(_selection(job), lab.worker)
    with pytest.raises(ProtocolError) as changed:
        outbox.approve(replace(_selection(job), preview_digest="changed"), lab.owner)
    assert changed.value.code == ErrorCode.PROTOCOL_REV_CONFLICT
    assert remote.writes == []
    approval = outbox.approve(_selection(job), lab.owner)
    assert approval.approval_ref
    assert outbox.approve(_selection(job), lab.owner) == approval
    remote.mismatch = True
    restarted = PublicationOutbox(db)
    result = restarted.deliver("ns", job.key, publisher)
    assert result.status == PublicationStatus.PARTIAL
    assert result.receipt.target.remote_id == "new-id"
    assert restarted.deliver("ns", job.key, publisher) == result
    assert len(remote.writes) == 1


def test_outbox_recovers_dead_writer_by_readback_once(lab, tmp_path):
    class WorkerExited(BaseException):
        pass

    class Interrupted(_Confluence):
        def write(self, preview, storage, base_version, key):
            super().write(preview, storage, base_version, key)
            raise WorkerExited

    db = tmp_path / "outbox.sqlite"
    outbox = PublicationOutbox(db)
    remote = Interrupted()
    job = _publication(outbox, PublicationPhase.PRE_RUN, "pending")
    outbox.approve(_selection(job), lab.owner)
    publisher = ConfluencePublisher(outbox, remote, lambda *_: _CONTENT, namespace_id="ns")
    with pytest.raises(WorkerExited):
        outbox.deliver("ns", job.key, publisher)
    assert outbox.get("ns", job.key).status == PublicationStatus.WRITING
    restarted = PublicationOutbox(db)
    publisher = ConfluencePublisher(restarted, remote, lambda *_: _CONTENT, namespace_id="ns")
    settled, = restarted.drain("ns", publisher)
    assert settled.status == PublicationStatus.PUBLISHED
    assert not restarted.drain("ns", publisher)
    assert len(remote.writes) == 1


def test_publication_delivery_lock_preserves_live_writer(lab, tmp_path):
    started, resume = Event(), Event()

    class SlowRemote(_Confluence):
        def write(self, preview, storage, base_version, key):
            started.set()
            assert resume.wait(5)
            return super().write(preview, storage, base_version, key)

    outbox = PublicationOutbox(tmp_path / "outbox.sqlite")
    remote = SlowRemote()
    publisher = ConfluencePublisher(outbox, remote, lambda *_: _CONTENT, namespace_id="ns")
    job = _publication(outbox, PublicationPhase.PRE_RUN, "pending")
    outbox.approve(_selection(job), lab.owner)
    thread = Thread(target=outbox.deliver, args=("ns", job.key, publisher))
    thread.start()
    try:
        assert started.wait(5)
        second = PublicationOutbox(outbox.path)
        in_flight = second.deliver("ns", job.key, publisher)
        assert in_flight.status == PublicationStatus.WRITING
        with pytest.raises(ProtocolError, match="still active"):
            second.reconcile_write("ns", job.key, in_flight.revision)
        assert not remote.writes
    finally:
        resume.set()
        thread.join(5)
    assert outbox.get("ns", job.key).status == PublicationStatus.PUBLISHED
    assert len(remote.writes) == 1


def test_confluence_batch_approval_and_conflicting_remote_base(lab, tmp_path):
    outbox = PublicationOutbox(tmp_path / "publisher.sqlite")
    remote = _Confluence()
    publisher = ConfluencePublisher(outbox, remote, lambda ref, ns: _CONTENT, namespace_id="ns")
    mid = _publication(outbox, PublicationPhase.MID_RUN, "progress", page_id="known", base="2")
    post = _publication(outbox, PublicationPhase.POST_RUN, "result")
    remote.pages["known"] = Page("known", mid.draft.preview.space, mid.draft.preview.title, "3", "Other edit")
    with pytest.raises(ProtocolError):
        outbox.approve_many([_selection(mid), replace(_selection(post), revision=2)], lab.owner)
    assert outbox.get("ns", mid.key).status == PublicationStatus.AWAITING_APPROVAL
    outbox.approve_many([_selection(mid), _selection(post)], lab.owner)
    results = outbox.drain("ns", publisher)
    assert [row.status for row in results] == [PublicationStatus.CONFLICT, PublicationStatus.PUBLISHED]
    assert [write[2] for write in remote.writes] == [post.key]
    assert remote.pages["known"].version == "3"


class _Director:
    def __init__(self):
        self.mode = "advisory"

    def view(self, access, study_id):
        blade = {"id": "early-checks", "version": "1", "enforcement": self.mode, "blocks": ["admit"]}
        return {"shelves": [{"name": "Blocking Gates", "blades": []},
                            {"name": "Advisory", "blades": [blade]},
                            {"name": "Parallel Background & Cron", "blades": []}]}

    def set(self, access, study_id, blade_id, enforcement):
        assert access.role == "owner" and blade_id == "early-checks"
        self.mode = enforcement
        return {"enforcement": self.mode}


def test_fastapi_ui_screens_and_controls(lab, tmp_path):
    client = LoopLabClient(lab.service, lab.owner)
    client.start(_START)
    for i in range(3):
        client.submit(_submit(f"cluster-{i}"))
    client.finish(study_id="ranking", intent="complete", summary="Done", fact_refs=[])
    snapshot = lab.authority.rows["ns"]
    lockbox = d.Obligation("lockbox", "ns", "ranking", "lockbox_reveal",
                           d.TaskEnvelope("lockbox", "release-input", 1, "human/v1", {"release": "r1"}),
                           acceptance=d.AcceptanceMode.HUMAN_APPROVAL)
    lab.authority.rows["ns"] = replace(snapshot, obligations=(lockbox,), guards=(
        d.Guard("kill", "ns", "search", "ranking", "KILL_LIST_BAN", "seen"),
    ))
    outbox = PublicationOutbox(tmp_path / "outbox.sqlite")
    job = _publication(outbox, PublicationPhase.POST_RUN, "final")
    director = _Director()
    lab.service._accept.pop(d.AcceptanceMode.HUMAN_APPROVAL)
    app = create_app(lab.service, auth=_auth(lab), publications=outbox, director=director,
                     attempt_detail=lambda row, actor: {"diff": row.source_digest, "logs": ["finished"], "cohorts": []},
                     approve_obligation=lambda ob, actor, args: {"recorded": ob.obligation_id})
    with TestClient(app) as http:
        for path, label in [("/overview", "Overview / Graph / Attempt"), ("/pipeline", "Pipeline"),
                            ("/approvals", "Approvals &amp; Knowledge")]:
            screen = http.get(path)
            assert screen.status_code == 200 and label in screen.text
            assert "frame-ancestors 'none'" in screen.headers["Content-Security-Policy"]
        overview = http.get("/api/overview?study_id=ranking", headers=_OWNER).json()
        assert overview["meter"]["state"] == "COMPLETED"
        group = overview["graph"]["bands"][0]["groups"][0]
        assert group["collapsed"] and len(group["attempts"]) == 3
        expanded = http.get("/api/overview?collapse=false", headers=_OWNER).json()
        assert not expanded["graph"]["bands"][0]["groups"][0]["collapsed"]
        attempt = http.get("/api/attempts/cluster-0", headers=_OWNER).json()
        assert attempt["badges"]["science"] == "EXPLORATORY_ONLY" and attempt["diff"] == "source"
        pipeline = http.get("/api/pipeline", headers=_OWNER).json()
        assert pipeline["can_configure"] and len(pipeline["shelves"]) == 3
        forbidden = http.put("/api/pipeline/early-checks", headers={WORKER_HEADER: "worker-key"},
                             json={"enforcement": "off"})
        assert forbidden.status_code == 403
        changed = http.put("/api/pipeline/early-checks", headers=_OWNER, json={"enforcement": "off"})
        assert changed.json() == {"enforcement": "off"}
        inbox = http.get("/api/approvals", headers=_OWNER).json()
        assert inbox["publications"][0]["job"]["draft"]["preview"]["space"] == "712"
        selection = {"action_id": job.key.action_id, "revision": job.revision,
                     "preview_digest": inbox["publications"][0]["preview_digest"]}
        approved = http.post("/api/approvals/publications", headers=_OWNER, json={"selections": [selection]})
        assert approved.status_code == 200
        assert outbox.get("ns", job.key).status == PublicationStatus.APPROVED
        row = inbox["obligations"][0]
        assert http.post("/api/approvals/obligations/lockbox", headers=_OWNER, json={
            "preview_digest": row["preview_digest"],
        }).json() == {"recorded": "lockbox"}
        for kind in ("Problem", "Concept", "Kill-List"):
            items = http.get("/api/knowledge", headers=_OWNER, params={"kind": kind, "domain": ""}).json()["items"]
            assert len(items) == int(kind == "Kill-List")


def test_dashboard_decides_exact_obligation_and_replays_its_receipt(lab, monkeypatch):
    client = LoopLabClient(lab.service, lab.owner)
    client.start(_START)
    lab.service._accept.pop(d.AcceptanceMode.HUMAN_APPROVAL)
    for name in ("lockbox/a", "lockbox/b", "rsi"):
        kind = "rsi_promotion" if name == "rsi" else "lockbox_reveal"
        lab.authority.add_obligation(d.Obligation(
            name, "ns", "ranking", kind, d.TaskEnvelope(name, "frozen", 1, "human/v1", {"release": name}),
            acceptance=d.AcceptanceMode.HUMAN_APPROVAL,
        ))
    real_ack, calls = lab.service.ack, []

    def spy(command, access):
        calls.append((command.obligation_id, command.claim_rev, command.status, access))
        return real_ack(command, access)

    monkeypatch.setattr(lab.service, "ack", spy)
    with TestClient(create_app(lab.service, auth=_auth(lab))) as http:
        inbox = http.get("/api/approvals", headers=_OWNER).json()
        previews = {row["obligation"]["obligation_id"]: row["preview_digest"] for row in inbox["obligations"]}
        route = "/api/approvals/lockbox/b/decision"
        approve = {"preview_digest": previews["lockbox/b"], "decision": "approve"}
        assert http.post(route, json=approve, headers={WORKER_HEADER: "worker-key"}).status_code == 403
        assert http.post(route, json={**approve, "preview_digest": "stale"}, headers=_OWNER).status_code == 409
        assert calls == []
        response = http.post(route, json=approve, headers=_OWNER)
        assert response.status_code == 200 and response.json()["response"]["obligation"]["state"] == "SATISFIED"
        assert http.post(route, json=approve, headers=_OWNER).json() == response.json()
        assert http.post(route, json={**approve, "decision": "reject"}, headers=_OWNER).status_code == 409
        rejected = http.post("/api/approvals/rsi/decision", headers=_OWNER,
                             json={"preview_digest": previews["rsi"], "decision": "reject"})
        assert rejected.json()["response"]["obligation"]["state"] == "FAILED"
        assert [row["obligation"]["obligation_id"] for row in
                http.get("/api/approvals", headers=_OWNER).json()["obligations"]] == ["lockbox/a"]
    assert calls == [("lockbox/b", 1, "ok", lab.owner)] * 2 + [("rsi", 1, "failed", lab.owner)]
    events = [row for row in lab.authority.journal if row.event_type == "obligation_acknowledged"]
    assert len(events) == 2


def test_default_attempt_details_show_runner_log_source_diff_and_weighted_cohorts(lab, tmp_path):
    from time import monotonic, sleep

    from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
    from looplab.adapters.artifacts.parquet_store import ParquetStore
    from looplab.adapters.compute.local_process import LocalProcessBackend

    artifacts = LocalCASArtifactStore(tmp_path / "artifacts")
    lab.service.artifacts = artifacts
    compute = LocalProcessBackend(tmp_path / "processes")
    lab.service.compute = compute
    closure = sha256(b"scorer").hexdigest()
    start = {**_START, "protocol": {"eval_contracts": [
        {**_START["protocol"]["eval_contracts"][0], "closure_sha256": closure},
    ]}}
    client = LoopLabClient(lab.service, lab.owner)
    client.start(start)
    query_rows = [
        {"query_id": "q1", "cluster_id": "q1", "cohort": "head", "weight": 1.0, "eligible": True,
         "metric_name": "ndcg", "value": 0.6, "baseline_value": 0.5},
        {"query_id": "q2", "cluster_id": "q2", "cohort": "head", "weight": 3.0, "eligible": True,
         "metric_name": "ndcg", "value": 0.8, "baseline_value": 0.7},
        {"query_id": "q3", "cluster_id": "q2", "cohort": "head", "weight": 10.0, "eligible": False,
         "metric_name": "ndcg", "value": 0.0, "baseline_value": None},
    ]
    parquet = ParquetStore(artifacts).write_per_query(
        query_rows, expected_row_ids=["q1", "q2", "q3"], release_id="r1",
        scorer_closure_sha256=closure, attempt_id="fit", access=lab.owner,
    )
    patch = artifacts.put(d.BlobPut("text/plain", metadata={"kind": "source_diff"}),
                          [b"+set learning_rate = 0.01"], lab.owner).ref
    client.submit(_submit("fit", artifacts=[d.to_wire(parquet), d.to_wire(patch)]))
    spec = d.StageSpec("train", "training", (sys.executable, "-c", "print('fit completed')"), str(tmp_path))
    stage = d.StageRun("fit", "train", 1, "training", "invocation-fit", d.StageState.RUNNING, spec)
    fence = d.ExecutionFence("runner-incarnation", 1)
    launch = compute.launch(d.ExecutionGrant(stage.invocation_key, d.content_digest(spec), fence,
                                            d.ReservationRef("test"), d.BoundaryRef("test"), spec))
    deadline = monotonic() + 5
    lookup = d.ExecutionLookup(stage.invocation_key, fence, launch.ref)
    while compute.reconcile(lookup).state != d.StageState.SUCCEEDED and monotonic() < deadline:
        sleep(0.01)
    assert compute.reconcile(lookup).state == d.StageState.SUCCEEDED
    snap = lab.authority.rows["ns"]
    lab.authority.rows["ns"] = replace(snap, stages=(replace(stage, state=d.StageState.SUCCEEDED),))
    with TestClient(create_app(lab.service, auth=_auth(lab))) as http:
        assert http.get("/api/attempts/missing", headers=_OWNER).status_code == 400
        payload = http.get("/api/attempts/fit", headers=_OWNER).json()
        assert payload["badges"]["provenance"] == "UNMANAGED_ADOPTED"
        assert payload["stages"][0]["stage_id"] == "train"
        assert payload["diff"]["patch"] == "+set learning_rate = 0.01"
        log, = payload["logs"]
        assert log["text"] == "fit completed\n" and log["stage_id"] == "train"
        cohort, = payload["cohorts"]
        assert (cohort["cohort"], cohort["metric"], cohort["rows"], cohort["eligible_rows"]) == ("head", "ndcg", 3, 2)
        assert (cohort["mean"], cohort["baseline_mean"]) == pytest.approx((0.75, 0.65))
        scoped = http.get("/api/attempts/fit", headers={WORKER_HEADER: "worker-key"}).json()
        assert scoped["logs"] == scoped["cohorts"] == [] and "patch" not in scoped["diff"]


def test_live_pipeline_toggle_moves_real_registry_row_and_exposes_telemetry(lab, tmp_path):
    from looplab.blades import SQLiteBladeRegistry, parse_manifest

    manifest = parse_manifest("""
api_version: looplab.blade/v1
id: audit
version: 1.0.0
kind: validator
on: {events: [study.started], every_nodes: 3}
blocks: []
enforcement: advisory
origin: {type: incident, ref: 'issue:9'}
selftest:
  positive: [{input: {bad: true}, expected: fail}]
  negative: [{input: {bad: false}, expected: pass}]
implementation: {adapter: python-pure, entry: 'local:run', digest: '""" + "a" * 64 + """'}
""")
    client = LoopLabClient(lab.service, lab.owner)
    client.start(_START)
    grant = d.OwnerGrant(lab.owner)
    policy = d.PolicySnapshot(lab.authority.rows["ns"].revisions[0])
    with SQLiteBladeRegistry(tmp_path / "blades.sqlite") as registry:
        revision = registry.install(d.VerifiedBundle(manifest, d.ArtifactRef(manifest.manifest_digest)), grant)
        registry.activate(revision.selection, policy, grant)
        lab.service.blades = registry
        with TestClient(create_app(lab.service, auth=_auth(lab))) as http:
            before = http.get("/api/pipeline", headers=_OWNER).json()
            row, = before["shelves"][1]["blades"]
            assert row["id@version"] == "audit@1.0.0"
            assert row["on"]["every_nodes"] == 3 and row["origin"]["ref"] == "issue:9"
            assert {"caught", "false_alarms", "p95_ms", "usd"} <= row["telemetry_30d"].keys()
            route = "/api/pipeline/audit/enforcement"
            denied = http.post(route, json={"enforcement": "async"}, headers={WORKER_HEADER: "worker-key"})
            assert denied.status_code == 403
            changed = http.post(route, json={"enforcement": "async"}, headers=_OWNER)
            assert changed.status_code == 200 and changed.json()["enforcement"] == "async"
            after = http.get("/api/pipeline", headers=_OWNER).json()
            assert after["shelves"][1]["blades"] == []
            assert after["shelves"][2]["blades"][0]["enforcement"] == "async"


def test_confluence_feed_schedules_three_timings_and_dashboard_acks_each_page(lab, tmp_path):
    from looplab.adapters.delivery.confluence_plugin import ConfluenceSchedule

    remote = _Confluence()
    outbox = PublicationOutbox(tmp_path / "publications.sqlite")
    sink = MLflowSink(tmp_path / "events.sqlite")
    tracker = FileTracker(tmp_path / "tracker")
    client = LoopLabClient(lab.service, lab.owner)
    lab.service._accept.pop(d.AcceptanceMode.HUMAN_APPROVAL)

    def render(phase, source):
        labels = ["Overview", "Evidence"] if phase == PublicationPhase.POST_RUN else ["Overview"]
        return tuple(PublicationDraft(
            d.PublicationTarget("confluence", "new/" + phase + "/" + label, source.namespace_id),
            PublicationPreview("712", phase + " " + label), d.ArtifactRef(sha256(_CONTENT).hexdigest()),
            phase, study_id=source.study_id,
        ) for label in labels)

    scope = ConfluenceSchedule(outbox, schedule_id="rank-report", namespace_id="ns", render=render, every_nodes=2)
    publisher = ConfluencePublisher(outbox, remote, lambda ref, ns: _CONTENT, namespace_id="ns")
    with TestClient(create_app(lab.service, auth=_auth(lab), publications=outbox)) as http:
        class Feed:
            def request(self, method, path):
                response = http.request(method, path, headers={WORKER_HEADER: "event-key"})
                return Reply(response.status_code, response.json())

        def poll():
            return sink.poll(Feed(), source="ranking", publication_schedule=scope)

        def pending():
            return http.get("/api/approvals", headers=_OWNER).json()["publications"]

        client.start(_START)
        assert poll() == 1
        assert [row["job"]["draft"]["phase"] for row in pending()] == ["pre_run"]
        client.submit(_submit("n1"))
        assert poll() == 1 and len(pending()) == 1
        client.submit(_submit("n2"))
        assert poll() == 1 and len(pending()) == 2
        client.finish(study_id="ranking", intent="complete", summary="Reports ready", fact_refs=[])
        assert poll() == 2 and poll() == 0
        assert [row["job"]["draft"]["phase"] for row in pending()] == ["pre_run", "mid_run", "post_run", "post_run"]
        assert sink.poll(Feed(), source="feed-replay", publication_schedule=scope) == 5
        assert sink.drain(tracker) == 5 and len(pending()) == 4
        assert outbox.drain("ns", publisher) == () and remote.writes == []
        for i, row in enumerate(pending()):
            job = row["job"]
            assert job["draft"]["preview"]["space"] == "712"
            url = "/api/approvals/" + row["obligation_id"] + "/decision"
            args = {"decision": "reject" if i == 3 else "approve", "preview_digest": row["decision_digest"],
                    "publication": {"action_id": job["key"]["action_id"], "revision": job["revision"],
                                    "preview_digest": row["preview_digest"]}}
            result = http.post(url, headers=_OWNER, json=args)
            assert result.status_code == 200, result.text
            assert http.post(url, headers=_OWNER, json=args).json() == result.json()
            assert result.json()["acknowledgement"]["response"]["obligation"]["state"] == (
                "FAILED" if i == 3 else "SATISFIED"
            )
        assert pending() == [] and remote.writes == []
    jobs = outbox.jobs("ns")
    assert outbox.deliver("ns", jobs[0].key, publisher).status == PublicationStatus.PUBLISHED
    assert outbox.deliver("ns", jobs[1].key, publisher).status == PublicationStatus.PUBLISHED
    remote.mismatch = True
    assert outbox.deliver("ns", jobs[2].key, publisher).status == PublicationStatus.PARTIAL
    assert jobs[3].status == PublicationStatus.REJECTED
    assert len(remote.writes) == 3


def test_cross_study_graph_packs_shared_artifact_and_inherits_fit_lineage(lab):
    client = LoopLabClient(lab.service, lab.owner)
    client.start(_START)
    client.start({**_START, "create_spec": {"study_id": "similarity", "task_key": "discover"},
                  "domain": "embeddings", "idempotency_key": "create-similarity"})
    for name, study in (("fit-a", "ranking"), ("fit-b", "similarity"), ("score-a", "ranking")):
        client.submit({**_submit(name), "study_id": study})
    snapshot = lab.authority.rows["ns"]
    data_ref = "a" * 64
    score_input = d.ArtifactRef("b" * 64)
    attempts = {
        row.attempt_id: replace(row, parent_attempt_id="fit-a", attempt_kind="eval") if row.attempt_id == "score-a"
        else replace(row, artifact_refs=(score_input,), attempt_kind="experiment") if row.attempt_id == "fit-a"
        else replace(row, attempt_kind="experiment")
        for row in snapshot.attempts
    }
    stages = tuple(d.StageRun(name, "run", 1, "score" if name.startswith("score") else "training", name,
                              d.StageState.SUCCEEDED, d.StageSpec(
        "run", "training", inputs={"data": source},
    )) for name, source in [("fit-a", "sha256:" + data_ref), ("fit-b", {"sha256": data_ref}),
                           ("score-a", "sha256:" + score_input.sha256)])
    lab.authority.rows["ns"] = replace(snapshot, attempts=tuple(attempts.values()), stages=stages)
    for study in ("ranking", "similarity"):
        client.finish(study_id=study, intent="complete", summary="Done", fact_refs=[])

    with TestClient(create_app(lab.service, auth=_auth(lab))) as http:
        tree = http.get("/api/overview", headers=_OWNER).json()["graph"]
        group, = tree["bands"][0]["groups"]
        assert group["collapsed"] and group["columns"] == 3 and group["artifact_refs"] == [data_ref]
        assert group["study_ids"] == ["ranking", "similarity"]
        assert {item["id"] for item in group["attempts"]} == set(attempts)
        assert tree["edges"] == [{"from": "fit-a", "to": "score-a"}]


def test_durable_publish_approval_and_live_knowledge_explorer(tmp_path):
    from looplab.bootstrap import build_local_runtime

    owner = d.AccessContext("owner", "ns", "web-session", "owner")
    auth = http_server.HeaderAuth(owners={"owner-key": owner})
    with build_local_runtime(tmp_path / "runtime", namespace_id="ns", volatile_demo=True) as runtime:
        client = LoopLabClient(runtime.service, owner)
        client.start(_START)
        job = _publication(runtime.publications, PublicationPhase.PRE_RUN, "design")
        source = [
            {"acl_grant": {"acl_policy_id": "default", "principal_pattern": "owner", "permission": "read"}},
            {"entity": {"type_id": "Concept", "entity_id": "shared", "canonical_title": "Shared retrieval method",
                        "domain_ids": ["search", "embeddings"]}},
            {"entity": {"type_id": "Problem", "entity_id": "leak", "canonical_title": "Leakage risk",
                        "domain_ids": ["search"], "payload": {"state": "SUSPECTED", "resolution_criteria": "Replay"}}},
            {"entity": {"type_id": "Problem", "entity_id": "leak",
                        "payload": {"state": "PROVEN", "resolution_criteria": "Replay"}},
             "evidence_ref": "independent replay"},
        ]
        events = tuple(d.AuthorityEvent(str(seq), "ns", "project", "owner", row, seq=seq)
                       for seq, row in enumerate(source, 1))
        runtime.knowledge.apply(d.ProjectionBatch("ns", events, d.ProjectionWatermark("ns", len(events))),
                                d.ProjectionWatermark("ns"))
        guard = d.Guard("kill", "ns", "search", "ranking", "KILL_LIST_BAN", "seen", strikes=3)
        runtime.authority.transact(d.LockScope("ns", ("namespace",)), lambda view, now: d.CommitPlan(
            events=(d.AuthorityEvent("guard-recorded", "ns", "guard.recorded", "owner", {"guard": guard}),),
            changes=d.AuthorityChanges(guards=(guard,)),
        ))
        with TestClient(runtime.create_web_app(auth=auth)) as http:
            for domain in ("search", "embeddings"):
                concepts = http.get("/api/knowledge", headers=_OWNER, params={"kind": "Concept", "domain": domain})
                items = concepts.json()["items"]
                assert [row["entity_id"] for row in items] == ["shared"]
            problems = http.get("/api/knowledge?kind=Problem&proven=true&domain=search", headers=_OWNER).json()["items"]
            assert [(row["entity_id"], row["payload"]["state"]) for row in problems] == [("leak", "PROVEN")]
            assert http.get("/api/knowledge?kind=Problem&domain=embeddings", headers=_OWNER).json()["items"] == []
            guards = http.get("/api/knowledge?kind=Kill-List&scope=ranking&domain=search", headers=_OWNER).json()
            assert [(row["scope_key"], row["strikes"]) for row in guards["items"]] == [("ranking", 3)]
            assert http.get("/api/knowledge?kind=Kill-List&scope=other", headers=_OWNER).json()["items"] == []

            row, = http.get("/api/approvals", headers=_OWNER).json()["publications"]
            route = "/api/approvals/" + row["obligation_id"] + "/decision"
            args = {"decision": "approve", "preview_digest": row["decision_digest"], "publication": {
                "action_id": job.key.action_id, "revision": job.revision, "preview_digest": row["preview_digest"],
            }}
            reply = http.post(route, json=args, headers=_OWNER)
            assert reply.status_code == 200, reply.text
        with TestClient(runtime.create_web_app(auth=auth)) as http:
            assert http.post(route, json=args, headers=_OWNER).json() == reply.json()
            assert http.get("/api/approvals", headers=_OWNER).json()["publications"] == []
        assert runtime.publications.get("ns", job.key).status == PublicationStatus.APPROVED


def test_publication_worker_resumes_readback_without_rewriting_and_rejects_title_drift(lab, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from looplab.adapters.delivery import mlflow_sink
    from looplab.adapters.delivery.confluence_plugin import ConfluenceSchedule

    remote = _Confluence()
    outbox = PublicationOutbox(tmp_path / "outbox.sqlite")
    job = _publication(outbox, PublicationPhase.POST_RUN, "report")
    outbox.approve(_selection(job), lab.owner)
    publisher = ConfluencePublisher(outbox, remote, lambda ref, ns: _CONTENT, namespace_id="ns")
    schedule = ConfluenceSchedule(outbox, schedule_id="test", namespace_id="ns", render=lambda phase, event: ())

    class Feed:
        def request(self, method, path):
            return Reply(200, {"items": [], "next_cursor": None})

    factory = SimpleNamespace(create=lambda: (schedule, publisher))
    monkeypatch.setitem(sys.modules, "publication_test_factory", factory)
    monkeypatch.setattr(mlflow_sink, "HTTPTransport", lambda *_args, **_kwargs: Feed())
    args = [str(tmp_path / "events.sqlite"), "--files", str(tmp_path / "tracking"),
            "--source", "authority", "--event-url", "http://localhost", "--once",
            "--confluence-factory", "publication_test_factory:create"]
    remote.fail_reads = True
    assert mlflow_sink.main(args) == 0
    assert outbox.get("ns", job.key).status == PublicationStatus.VERIFYING
    assert len(remote.writes) == 1

    remote.fail_reads = False
    remote.pages["new-id"] = replace(remote.pages["new-id"], title="Moved by a concurrent editor")
    assert mlflow_sink.main(args) == 0
    assert outbox.get("ns", job.key).status == PublicationStatus.PARTIAL
    assert len(remote.writes) == 1


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize(("marker", "expected"), [
    (None, PublicationStatus.UNKNOWN), ("other", PublicationStatus.CONFLICT), ("valid", PublicationStatus.PUBLISHED),
])
def test_causal_readback_on_create_and_update(lab, tmp_path, existing, lost, marker, expected):
    class Remote(_Confluence):
        def write(self, preview, storage, base_version, key):
            page = super().write(preview, storage, base_version, key)
            if marker != "valid":
                self.pages[page.page_id] = replace(page, action_marker=marker)
            if lost:
                raise OSError("reply lost")
            return page

    box = PublicationOutbox(tmp_path / "jobs")
    remote = Remote()
    job = _publication(box, PublicationPhase.POST_RUN, "result",
                       page_id="page" if existing else None, base="2" if existing else None)
    if existing:
        remote.pages["page"] = Page("page", "712", job.draft.preview.title, "2", "before")
    box.approve(_selection(job), lab.owner)
    publisher = ConfluencePublisher(box, remote, lambda *_: _CONTENT, namespace_id="ns")
    first = box.deliver("ns", job.key, publisher)
    if lost:
        assert first.status == PublicationStatus.UNKNOWN
    else:
        assert first.status == expected
    assert box.deliver("ns", job.key, publisher).status == expected
    assert len(remote.writes) == 1


def test_static_ui_polling_guards_closed_drawer_and_empty_telemetry():
    import re
    import shutil
    import subprocess
    from looplab.web.static_ui import HTML

    assert "if (!polling && !drawer.open) drawer.showModal();" in HTML
    assert "sections[i]?.querySelector('pre')" in HTML
    node_bin = shutil.which("node")
    if node_bin is not None:
        script_match = re.search(r"<script>(.*)</script>", HTML, re.DOTALL)
        assert script_match is not None
        checked = subprocess.run([node_bin, "--check"], input=script_match[1], text=True, capture_output=True)
        assert checked.returncode == 0, checked.stderr
