"""Driven checks for explicit and generated external start identities."""

import json

import pytest

from looplab.harness import composite
from tests.test_harness_start_run import TASK, _api, _Server


@pytest.mark.parametrize("requested", ["Upper_CASE", "a" * 41, "", "!!!"])
def test_explicit_id_mismatch_is_refused_before_any_io(tmp_path, requested):
    server = _Server()
    api = _api(server, tmp_path)
    result = composite.start_run(api, task=TASK, key="identity", run_id=requested)

    assert result["ok"] is False
    assert result["code"] == "requested_run_id_mismatch"
    assert result["requested_run_id"] == requested
    assert server.seen == []
    assert api.starts.saved("identity:start") is None


@pytest.mark.parametrize("name", ["canonical-id", "a" * 40, None])
def test_canonical_and_generated_ids_replay_exact_start_body(tmp_path, name):
    server = _Server()
    api = _api(server, tmp_path)
    args = {"task": TASK, "key": "exact-replay", "run_id": name}
    first = composite.start_run(api, **args)
    replay = composite.start_run(api, **args)

    assert first["ok"] and replay["ok"]
    expected = name or composite._start_run_id(TASK, args["key"])
    assert first["run_id"] == replay["run_id"] == expected
    assert len([r for r in server.seen if r.url.path == "/api/start/preflight"]) == 1
    sent = [r.content for r in server.seen if r.url.path == "/api/start"]
    assert len(sent) == 2 and sent[0] == sent[1]
    assert json.loads(sent[0])["run_id"] == expected


def test_normalization_opt_in_warns_on_preview_start_and_replay(tmp_path):
    server = _Server()
    api = _api(server, tmp_path)
    args = {"task": TASK, "key": "opt-in", "run_id": "Mixed_CASE",
            "allow_run_id_normalization": True}
    preview = composite.start_run(api, **args, dry_run=True)
    assert server.starts == 0
    assert api.starts.saved("opt-in:start") is None
    started = composite.start_run(api, **args)
    replay = composite.start_run(api, task=TASK, key=args["key"])
    for receipt in (preview, started, replay):
        assert receipt["ok"], receipt
        assert receipt["requested_run_id"] == "Mixed_CASE"
        assert receipt["run_id"] == "mixed-case"
        assert any("normalized" in warning for warning in receipt["warnings"])


@pytest.mark.parametrize("second_key", ["first", "second"])
@pytest.mark.parametrize("suffix", ["", "-other"])
def test_truncation_collision_is_refused_before_preflight_or_save(tmp_path, second_key, suffix):
    server = _Server()
    prefix = "s" * 40
    args = {"task": TASK, "allow_run_id_normalization": True}
    first = composite.start_run(_api(server, tmp_path), **args,
                                key="first", run_id=prefix + "-initial")
    assert first["ok"]
    api = _api(server, tmp_path)
    prior = api.starts.saved(second_key + ":start")
    second = composite.start_run(api, **args, key=second_key, run_id=prefix + suffix)
    assert second["code"] == "requested_run_id_conflict"
    assert second["outcome"] == "not_sent"
    assert api.starts.saved(second_key + ":start") == prior
    assert server.starts == 1
    assert len([r for r in server.seen if r.url.path == "/api/start/preflight"]) == 1


def test_same_key_cannot_replay_into_a_different_canonical_run(tmp_path):
    server = _Server()
    api = _api(server, tmp_path)
    args = {"task": TASK, "key": "bound"}
    assert composite.start_run(api, **args, run_id="first")["ok"]
    result = composite.start_run(api, **args, run_id="second")
    assert result["code"] == "requested_run_id_conflict"
    assert server.starts == 1


def test_truncation_at_separator_uses_the_same_canonical_id_everywhere(tmp_path):
    server = _Server()
    api = _api(server, tmp_path)
    canonical = "a" * 39
    args = {"task": TASK, "allow_run_id_normalization": True}
    first = composite.start_run(api, **args, key="first", run_id=canonical + "-one")
    assert first["ok"] and first["run_id"] == canonical
    second = composite.start_run(api, **args, key="second", run_id=canonical + "-two")
    assert second["code"] == "requested_run_id_conflict"
    assert server.starts == 1


@pytest.mark.parametrize("bad_id", [123, ["run"], {"run": "x"}])
def test_non_string_run_id_is_refused_before_any_io(tmp_path, bad_id):
    server = _Server()
    api = _api(server, tmp_path)
    with pytest.raises(ValueError, match="run_id must be a string"):
        composite.start_run(api, task=TASK, key="bad", run_id=bad_id,
                            allow_run_id_normalization=True)
    assert server.seen == []


def test_interrupted_body_save_after_identity_claim_resumes_cleanly(tmp_path, monkeypatch):
    from looplab.events.eventstore import InterprocessLockContended

    server = _Server()
    api = _api(server, tmp_path)
    real_save = api.starts.save
    calls = 0

    def fail_on_launch_body(key, body):
        nonlocal calls
        calls += 1
        if key.endswith(":start") and calls == 2:
            raise InterprocessLockContended("simulated lock contention after identity claim")
        return real_save(key, body)

    monkeypatch.setattr(api.starts, "save", fail_on_launch_body)
    args = {"task": TASK, "key": "interrupted", "run_id": "Mixed_ID",
            "allow_run_id_normalization": True}
    contended = composite.start_run(api, **args)
    assert not contended["ok"] and contended["code"] == "start_request_lock_contended"
    assert server.starts == 0
    assert api.starts.saved("run-id:mixed-id") == {"requested_run_id": "Mixed_ID"}
    assert api.starts.saved("interrupted:start") is None

    monkeypatch.setattr(api.starts, "save", real_save)
    resumed = composite.start_run(api, **args)
    assert resumed["ok"] and resumed["run_id"] == "mixed-id"
    assert resumed["requested_run_id"] == "Mixed_ID"
    assert server.starts == 1


def test_mcp_start_run_tool_exposes_normalization_opt_in(tmp_path):
    pytest.importorskip("mcp")
    import anyio
    from looplab.harness.mcp_server import build_server

    server = _Server()
    mcp = build_server(_api(server, tmp_path))
    refused = anyio.run(mcp.call_tool, "start_run",
                        {"task": TASK, "key": "mcp-norm", "run_id": "Mixed_MCP"})
    refused_payload = json.loads(
        refused.content[0].text if hasattr(refused, "content") else refused[0].text)
    assert not refused_payload["ok"]
    assert refused_payload["code"] == "requested_run_id_mismatch"
    assert server.starts == 0

    accepted = anyio.run(mcp.call_tool, "start_run",
                         {"task": TASK, "key": "mcp-norm", "run_id": "Mixed_MCP",
                          "allow_run_id_normalization": True})
    accepted_payload = json.loads(
        accepted.content[0].text if hasattr(accepted, "content") else accepted[0].text)
    assert accepted_payload["ok"]
    assert accepted_payload["run_id"] == "mixed-mcp"
    assert accepted_payload["requested_run_id"] == "Mixed_MCP"
    assert server.starts == 1
