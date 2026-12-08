"""Lane 9 contract, delivery, and web tests against the frozen kernel."""

from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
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

from looplab_v2.adapters.delivery.confluence_plugin import ConfluencePublisher, Page
from looplab_v2.adapters.delivery.mlflow_sink import FileTracker, MLflowSink, MLflowRESTTracker
from looplab_v2.adapters.delivery.outbox_publisher import (
    ApprovalSelection, PublicationDraft, PublicationOutbox, PublicationPhase, PublicationPreview, PublicationStatus,
)
from looplab_v2.clients import cli, guide, http_server
from looplab_v2.clients.sdk import OWNER_HEADER, WORKER_HEADER, LoopLabClient, Reply, dispatch
from looplab_v2.clients.stdlib_mcp import MCPServer
from looplab_v2.protocol import dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError
from looplab_v2.protocol.schema_gen import mcp_tools, openapi_schema
from looplab_v2.web.app import create_app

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
    assert driver.start(study_id="ranking", takeover=True, idempotency_key="takeover")["response"]["driver"]["driver_term"] == 2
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


def test_stdlib_mcp_starts_without_site_packages():
    request = '{"jsonrpc":"2.0","id":9,"method":"tools/list"}\n'
    process = subprocess.run(
        [sys.executable, "-S", "-m", "looplab_v2.clients.stdlib_mcp"], input=request, text=True,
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

            return SimpleNamespace(status=self.result.status_code, read=lambda: self.result.content)

        def close(self):
            return None

    monkeypatch.setattr("looplab_v2.clients.sdk.http_client.HTTPConnection", Connection)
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
        self.writes.append((preview, base_version, key))
        page = Page(preview.page_id or "new-id", preview.space, preview.title, str(int(base_version or 0) + 1), storage)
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
        assert not http.get("/api/overview?collapse=false", headers=_OWNER).json()["graph"]["bands"][0]["groups"][0]["collapsed"]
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
        assert http.post("/api/approvals/publications", headers=_OWNER, json={"selections": [selection]}).status_code == 200
        assert outbox.get("ns", job.key).status == PublicationStatus.APPROVED
        row = inbox["obligations"][0]
        assert http.post("/api/approvals/obligations/lockbox", headers=_OWNER, json={
            "preview_digest": row["preview_digest"],
        }).json() == {"recorded": "lockbox"}
        for kind in ("Problem", "Concept", "Kill-List"):
            items = http.get("/api/knowledge", headers=_OWNER, params={"kind": kind, "domain": ""}).json()["items"]
            assert len(items) == int(kind == "Kill-List")
