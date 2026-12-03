import json

import pytest
from fastapi import HTTPException

from looplab.events.eventstore import EventStore
from looplab.events.run_generation import run_generation_token
from looplab.maintenance.import_metrics import MetricsInputRefusal, read_metrics_file
from looplab.serve import agent_events
from looplab.serve.agent_handoff import publish
from looplab.tools.git_tools import GitTools


@pytest.fixture
def generation(tmp_path):
    run = tmp_path / "r"
    run.mkdir()
    store = EventStore(run / "events.jsonl")
    store.append("run_started", {"run_id": "r", "run_uid": "uid-r", "task_id": "t",
                                 "goal": "g", "direction": "max"})
    return run_generation_token(store.read_all())


@pytest.mark.parametrize("path", ["/api/runs/%2e%2e/state", "/api/%252e/state",
                                 "/api/runs/%5cstate", "/api/runs/%00state"])
def test_handoff_rejects_encoded_invalid_api_paths(tmp_path, generation, path):
    with pytest.raises(HTTPException) as error:
        publish(tmp_path, "r", generation, "action", "agent", "ready", path, "normal")
    assert error.value.status_code == 400


def test_handoff_receipt_replay_and_original_reason_identity(tmp_path, generation):
    def send(reason):
        return publish(tmp_path, "r", generation, "action", "agent", reason,
                       "/api/runs/campaign%2Fr/state", "normal")

    first = send("ready\nnow")
    assert send("ready\nnow") == {**first, "replayed": True}
    with pytest.raises(HTTPException) as error:
        send("ready now")
    assert error.value.status_code == 409


@pytest.mark.parametrize("damage", ["sequence", "receipt"])
def test_handoff_fails_closed_for_invalid_state(tmp_path, generation, damage):
    def send():
        return publish(tmp_path, "r", generation, "action", "agent", "ready",
                       "/api/runs/r/state", "normal")

    send()
    path = agent_events.events_dir(tmp_path) / agent_events.STATE
    state = json.loads(path.read_text())
    if damage == "sequence":
        state["next_id"] = []
    else:
        state["handoff_actions"]["uid-r:handoff:action"] = []
    path.write_text(json.dumps(state))
    with pytest.raises(HTTPException) as error:
        send()
    assert error.value.status_code == 503


def test_outbox_filtered_read_handles_damaged_rows(tmp_path):
    directory = agent_events.events_dir(tmp_path)
    directory.mkdir()
    (directory / agent_events.OUTBOX).write_bytes(
        b'{"id":true,"kind":"node_evaluated"}\n'
        b'{"id":1,"kind":[]}\n' + b'[' * 1200 + b'\n'
        b'{"id":2,"kind":"node_evaluated"}\n')
    page = agent_events.read_outbox(tmp_path, kinds=["node_evaluated"])
    assert [row["id"] for row in page["events"]] == [2]
    assert page["next_after"] == 2


@pytest.mark.parametrize("payload", [
    {"1": {"score": 10**400}},
    {"1": {"score": 1}, "01": {"score": 2}},
    {"1": {"score": 1, " score": 2}},
])
def test_bad_import_metrics_are_operator_refusals(tmp_path, payload):
    path = tmp_path / "metrics.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(MetricsInputRefusal):
        read_metrics_file(path)


def test_git_add_requires_actual_paths():
    # A rejected argument never reaches exec_argv.
    assert "non-empty list" in GitTools(shell=None).execute("git_add", {"paths": "file.txt"})


def test_hook_acknowledgement_retries_channel_errors(tmp_path):
    from looplab.agents.cli_hook import HookNotices

    class Channel:
        attempts = 0

        def offer(self):
            return [{"hint_id": "hint-1", "text": "ready"}]

        def acknowledge(self, hint_id, *, channel):
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("temporarily unavailable")

    channel = Channel()
    hook = HookNotices(channel, tmp_path / "hook")
    hook.pump()
    (hook.root / "delivered" / "hint-1").touch()
    hook.pump()
    hook.pump()
    hook.close()
    assert channel.attempts == 2


@pytest.mark.parametrize("body", [b'{"task": NaN}', b'{"task": 1e500}', b'[' * 1200 + b']' * 1200,
                                  b'{"run_id":"r","idempotency_key":"\\ud800"}'])
def test_launch_refuses_malformed_input(tmp_path, monkeypatch, body):
    from fastapi.testclient import TestClient
    from looplab.serve.server import make_app

    monkeypatch.delenv("LOOPLAB_UI_TOKEN", raising=False)
    monkeypatch.setenv("LOOPLAB_UI_ANONYMOUS", "1")
    with TestClient(make_app(tmp_path)) as client:
        response = client.post("/api/start", content=body,
                               headers={"content-type": "application/json"})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] in {"invalid_launch_request", "invalid_idempotency_key"}


def test_scope_report_refuses_nonfinite_json(monkeypatch, tmp_path):
    from looplab.serve import scope_report_store as store

    monkeypatch.setattr(store, "_read_bounded_report_bytes",
                        lambda *args, **kwargs: b'{"content":{"score":1e500}}')
    with pytest.raises(store._ScopeReportStorageConflict):
        store._read_json_record(tmp_path / "report.json")


def test_notify_spawn_failure_is_typed():
    result = agent_events.AgentEventPump._run_command(["invalid\0argument"], timeout=0.1)
    assert result["code"] == "notify_spawn_failed"
    assert result["exit_code"] is None


def test_finish_notification_distinguishes_guarded_abort_and_stale_cas():
    from types import SimpleNamespace
    from looplab.events.finalize_scope import adjacent_claim

    events = [SimpleNamespace(seq=7, type="run_finished", data={"after_seq": 5}),
              SimpleNamespace(seq=8, type="run_finished", data={"reason": "error"}),
              SimpleNamespace(seq=9, type="run_finished", data={"reason": "finalized"})]
    assert [adjacent_claim(event) for event in events] == [False, True, True]
    rows = agent_events.derive_log_events("r", "uid-r", events)
    assert [row["seq"] for row in rows] == [8, 9]
    assert [row["details"]["guarded_abort"] for row in rows] == [True, False]


def test_typed_router_returns_422_with_nonserializable_error_input(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from looplab.serve.server import make_app

    monkeypatch.delenv("LOOPLAB_UI_TOKEN", raising=False)
    monkeypatch.setenv("LOOPLAB_UI_ANONYMOUS", "1")
    with TestClient(make_app(tmp_path)) as client:
        response = client.post("/api/runs/r/agent-event-ack", content=b'{"event_id":NaN}',
                               headers={"content-type": "application/json"})
    assert response.status_code == 422
    assert any(err["loc"] == ["body", "event_id"] for err in response.json()["detail"])


def test_background_append_preserves_corrupt_handoff_ledger(tmp_path):
    directory = agent_events.events_dir(tmp_path)
    directory.mkdir()
    path = directory / agent_events.STATE
    path.write_bytes(b'{"handoff_actions":')
    with pytest.raises(HTTPException) as error:
        agent_events.append_events(tmp_path, [{"key": "event", "kind": "node_evaluated"}])
    assert error.value.status_code == 503
    assert path.read_bytes() == b'{"handoff_actions":'
    assert not (directory / agent_events.OUTBOX).exists()


def test_outbox_recovers_idempotency_after_state_write_crash(tmp_path, monkeypatch):
    candidate = {"key": "run:seq:1", "kind": "node_evaluated", "run_id": "run"}
    original = agent_events._write_json

    def crash_after_outbox(path, data):
        if path.name == agent_events.STATE:
            raise RuntimeError("simulated crash after outbox append")
        original(path, data)

    monkeypatch.setattr(agent_events, "_write_json", crash_after_outbox)
    with pytest.raises(RuntimeError, match="simulated crash"):
        agent_events.append_events(tmp_path, [candidate], run_state={"run": {"seq": 1}})
    monkeypatch.setattr(agent_events, "_write_json", original)

    assert agent_events.append_events(
        tmp_path, [candidate], run_state={"run": {"seq": 1}}
    ) == []
    page = agent_events.read_outbox(tmp_path)
    assert [(row["id"], row["key"]) for row in page["events"]] == [(0, "run:seq:1")]
    state = json.loads((agent_events.events_dir(tmp_path) / agent_events.STATE).read_text())
    assert state["next_id"] == 1
    assert state["keys"]["run"] == ["run:seq:1"]
    assert state["runs"]["run"]["seq"] == 1


@pytest.mark.parametrize("damaged", [
    {"keys": []}, {"keys": {"run": {}}}, {"keys": {"run": [1]}}, {"runs": []},
    {"runs": {"run": []}},
])
def test_outbox_refuses_malformed_state_before_appending(tmp_path, damaged):
    directory = agent_events.events_dir(tmp_path)
    directory.mkdir()
    (directory / agent_events.STATE).write_text(json.dumps(damaged))
    with pytest.raises(HTTPException) as error:
        agent_events.append_events(
            tmp_path, [{"key": "event", "kind": "node_evaluated", "run_id": "run"}],
            run_state={"run": {"seq": 1}},
        )
    assert error.value.status_code == 503
    assert not (directory / agent_events.OUTBOX).exists()
    assert json.loads((directory / agent_events.STATE).read_text()) == damaged


def test_cli_timeout_reuses_cumulative_drain_with_invalid_utf8(tmp_path):
    import sys

    from looplab.agents.cli_agent import PRESETS, CliAgentDeveloper
    from looplab.core.models import Idea

    child = tmp_path / "hang.py"
    child.write_text("import sys, time\n"
                     "sys.stdout.buffer.write(b'prefix\\xff\\n'); sys.stdout.flush()\n"
                     "time.sleep(60)\n")
    dev = CliAgentDeveloper(model="ollama/x", spec=PRESETS["opencode"],
                            cmd_override=[sys.executable, str(child)], timeout=1.5)
    dev.implement(Idea(operator="draft", params={}))
    assert dev.last_run.timed_out
    assert dev.last_run.stdout_tail.count("prefix\N{REPLACEMENT CHARACTER}") == 1


def test_research_map_rejects_deep_cursor(tmp_path, monkeypatch, generation):
    from fastapi.testclient import TestClient
    from looplab.serve.server import make_app

    monkeypatch.delenv("LOOPLAB_UI_TOKEN", raising=False)
    monkeypatch.setenv("LOOPLAB_UI_ANONYMOUS", "1")
    with TestClient(make_app(tmp_path)) as client:
        response = client.get("/api/runs/r/research-map", params={
            "expected_generation": generation, "cursors": "[" * 1024 + "]" * 1024})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_research_map_cursor"


@pytest.mark.parametrize(("reason", "guarded"), [("error", True), ("finalized", False)])
def test_run_api_marks_guarded_abort(tmp_path, monkeypatch, generation, reason, guarded):
    from fastapi.testclient import TestClient
    from looplab.serve.server import make_app

    monkeypatch.delenv("LOOPLAB_UI_TOKEN", raising=False)
    monkeypatch.setenv("LOOPLAB_UI_ANONYMOUS", "1")
    EventStore(tmp_path / "r" / "events.jsonl").append("run_finished", {"reason": reason})
    with TestClient(make_app(tmp_path)) as client:
        detail = client.get("/api/runs/r/state").json()["state"]
        summary = client.get("/api/runs").json()[0]
    assert detail["guarded_abort"] is guarded
    assert summary["guarded_abort"] is guarded
