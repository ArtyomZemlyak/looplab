import hashlib
import json
import sys

import pytest
from typer.testing import CliRunner

from looplab.cli import app
from looplab.core import external_telemetry
from looplab.harness import external_attempts
from looplab.runtime.sandbox import run_argv


_POISON = "private content must never enter the receipt"
_PRIVATE = {
    "prompt": _POISON + " prompt",
    "choices": [{"message": {"content": _POISON + " choice"}}],
    "api_key": _POISON + " credential",
    "reasoning": _POISON + " reasoning",
    "tool_arguments": {"command": _POISON + " tool"},
}


@pytest.fixture
def refuse_private_values(monkeypatch):
    decode = external_telemetry._JsonProjection._decode

    def checked(self, start, end):
        assert _POISON.encode() not in self.data[start:end]
        return decode(self, start, end)

    monkeypatch.setattr(external_telemetry._JsonProjection, "_decode", checked)


def _jsonl(*rows):
    return "\n".join(json.dumps(row) for row in rows)


@pytest.mark.parametrize(
    ("argv", "wire", "identity", "tokens", "cost"),
    [
        (
            ["codex.exe", "exec", "--json"],
            _jsonl(
                {"type": "thread.started", "thread_id": "session-codex"},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "reasoning", "text": _POISON}},
                {"type": "turn.completed", "usage": {"input_tokens": 76, "cached_input_tokens": 32,
                                                     "output_tokens": 9}, **_PRIVATE},
                {"type": "item.completed", "item": {"type": "agent_message", "text": _POISON * 3000}},
            ),
            ("openai", None, None), (76, 32, 9), None,
        ),
        (
            ["claude", "-p", "--output-format", "json"],
            json.dumps({
                "type": "result", "subtype": "success", "session_id": "session-claude",
                "result": _POISON + " answer",
                "usage": {"input_tokens": 13, "cache_read_input_tokens": 7, "output_tokens": 5},
                "total_cost_usd": 0.012, "model": "claude-sonnet-4-6", **_PRIVATE,
            }, indent=2),
            ("anthropic", "claude-sonnet-4-6", None), (13, 7, 5), 0.012,
        ),
        (
            ["claude", "-p", "--output-format=stream-json"],
            _jsonl(
                {"type": "system", "subtype": "init", "claude_code_version": "2.1.0", "tools": _PRIVATE},
                {"type": "assistant", "message": _PRIVATE},
                {"type": "result", "subtype": "success", "result": _POISON,
                 "modelUsage": {"claude-sonnet-4-6": {"inputTokens": 1, **_PRIVATE}},
                 "usage": {"input_tokens": 1, "output_tokens": 0}, "total_cost_usd": 0},
            ),
            ("anthropic", "claude-sonnet-4-6", "2.1.0"), (1, None, 0), 0,
        ),
    ],
    ids=("codex-jsonl", "claude-json", "claude-stream-json"),
)
def test_direct_cli_telemetry_uses_stdout_without_decoding_or_storing_private_values(
    tmp_path, monkeypatch, refuse_private_values, argv, wire, identity, tokens, cost,
):
    fixture = tmp_path / "stdout.jsonl"
    fixture.write_bytes(wire.encode())
    child = (
        "import pathlib, sys; "
        "sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes()); "
        "sys.stderr.write(sys.argv[2])"
    )

    def run_fixture(actual_argv, *args, **kwargs):
        assert actual_argv == [*argv, _POISON]
        return run_argv([sys.executable, "-c", child, str(fixture), _POISON], *args, **kwargs)

    monkeypatch.setattr(external_attempts, "run_argv", run_fixture)
    monkeypatch.setenv("WRAP_PROMPT_TEXT", _POISON + " environment")
    root = tmp_path / "runs"
    receipt = external_attempts.wrap_command(
        name="agent", argv=[*argv, _POISON], cwd=tmp_path, run_root=root,
    )
    saved = next(root.glob("*/attempts/*.json")).read_text(encoding="utf-8")
    assert _POISON not in saved and _POISON not in json.dumps(receipt)
    assert all(f'"{key}"' not in saved for key in _PRIVATE)
    assert receipt["argv"] == receipt["resolved_launch"]["argv"] == ["<withheld>"]
    assert receipt["stdout_tail"] == receipt["stderr_tail"] == ""
    assert receipt["exit_code"] == 0
    telemetry = receipt["harness_telemetry"]
    assert telemetry["state"] == "recorded"
    assert telemetry["observation_level"] == "agent_declared"
    assert telemetry["provider_attestation"] == "not_independently_attested"
    assert tuple(telemetry["revision"][k] for k in ("provider", "model", "cli_version")) == identity
    usage = telemetry["usage"]
    assert usage["source"] == "agent_summary" and usage["coverage"] == "delta"
    assert tuple(usage[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens")) == tokens
    assert usage["cost"] == cost and usage["total_tokens"] is None
    assert usage["currency"] == (None if cost is None else "USD")


@pytest.mark.parametrize("changed", ["prompt_sha256", "skills_sha256"])
def test_wrap_flags_bind_revision_independently_of_candidate_and_scorer(
    tmp_path, monkeypatch, refuse_private_values, changed,
):
    monkeypatch.chdir(tmp_path)
    candidate = tmp_path / "candidate.py"
    candidate.write_text("answer = 7\n")
    scorer = tmp_path / "scorer.py"
    scorer.write_text(
        "from candidate import answer\n"
        "import json\n"
        "from pathlib import Path\n"
        "Path('metrics.json').write_text(json.dumps({'score': answer == 7 and 1 or 0}))\n"
    )
    launch = tmp_path / "launch.json"
    launch.write_text(json.dumps({"config_files": [
        {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
         "size_bytes": path.stat().st_size} for path in (candidate, scorer)
    ]}))
    sidecar = tmp_path / "usage.jsonl"
    sidecar.write_text(_jsonl({"external_telemetry": {
        "revision": {"model": "fixture-model", **_PRIVATE},
        "usage": {"coverage": "delta", "source": "provider_response", "input_tokens": 10, **_PRIVATE},
        **_PRIVATE,
    }}))
    metadata = tmp_path / "harness.json"
    declarations = {"provider": "fixture-provider", "cli_version": "1.2.3", "language": "en",
                    **{key: "1" * 64 for key in ("config_sha256", "prompt_sha256", "skills_sha256",
                                                 "tools_sha256", "resource_budget_sha256")}}
    args = ["wrap", "--name", "agent", "--harness-meta", metadata.name, "--usage-jsonl", sidecar.name,
            "--run-root", "receipts", "--launch-inputs", launch.name, "--metrics-file", "metrics.json",
            "--", sys.executable, str(scorer), _POISON]

    def invoke(changed_value):
        metadata.write_text(json.dumps({**declarations, changed: changed_value, **_PRIVATE}))
        result = CliRunner().invoke(app, args, catch_exceptions=False)
        assert result.exit_code == 0, result.output
        assert _POISON not in result.output
        return json.loads(result.output)

    first, second = invoke("1" * 64), invoke("2" * 64)
    assert first["resolved_launch"] == second["resolved_launch"]
    assert first["metrics"] == second["metrics"] == {"score": 1}
    assert first["metrics_sha256"] == second["metrics_sha256"]
    assert first["request_digest"] != second["request_digest"]
    a, b = (attempt["harness_telemetry"] for attempt in (first, second))
    assert a["revision_id"] != b["revision_id"]
    assert {key for key, value in a["revision"].items() if value != b["revision"][key]} == {changed}
    assert b["revision"] == {**dict.fromkeys(external_telemetry.REVISION_FIELDS),
                             **declarations, changed: "2" * 64, "model": "fixture-model"}
    assert a["usage"]["source"] == b["usage"]["source"] == "agent_summary"
    assert a["usage"]["cost"] is b["usage"]["output_tokens"] is None
    assert "gpu_hours" not in second and "llm_usage" not in second
    receipts = [str(path) for path in (tmp_path / "receipts").glob("*/attempts/*.json")]
    compared = CliRunner().invoke(app, ["compare", *receipts], catch_exceptions=False)
    assert compared.exit_code == 0 and len(compared.output.encode()) <= 4096
    summaries = [row["harness_telemetry"] for row in json.loads(compared.output)["attempts"]]
    assert {row["revision_id"] for row in summaries} == {a["revision_id"], b["revision_id"]}
    assert all(row["usage"]["input_tokens"] == 10 and row["usage"]["cost"] is None for row in summaries)
    status = CliRunner().invoke(app, ["status", receipts[0]], catch_exceptions=False)
    assert json.loads(status.output)["attempts"][0]["harness_telemetry"] == summaries[0]
    sidecar.unlink()
    retry = invoke("1" * 64)
    assert retry["replayed"] is True and retry["spawned"] is False
    assert retry["harness_telemetry"] == a


@pytest.mark.parametrize(
    ("argv", "wire", "state"),
    [
        ([], '{"type":"turn.started"}', "not_recorded"),
        ([], '{"type":"turn.completed","usage":{}}', "recorded"),
        ([], '{"external_telemetry":{"usage":{"input_tokens":100}}}', "unavailable"),
        ([], '{"external_telemetry":{"usage":{"coverage":"cumulative","input_tokens":100}}}', "unavailable"),
        ([], _jsonl({"type": "turn.completed"}, {"type": "turn.completed"}), "unavailable"),
        (["codex", "exec", "resume", "--json", "--last"],
         '{"type":"turn.completed","usage":{"input_tokens":100}}', "unavailable"),
        ([], '{"type":"result","usage":', "unavailable"),
    ],
)
def test_missing_or_unusable_usage_is_unknown(argv, wire, state):
    capture = external_telemetry.CliTelemetryCapture(argv)
    for offset in range(0, len(wire), 7):
        capture.feed(wire[offset:offset + 7].encode())
    row = capture.finish({}, source_id="fixture")
    assert row["state"] == state
    assert all(row["usage"][key] is None for key in (
        "cost", "currency", "input_tokens", "cached_input_tokens", "output_tokens", "total_tokens"))


def test_wrap_telemetry_flags_stay_hidden(monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    result = CliRunner().invoke(app, ["wrap", "--help"], terminal_width=80)
    assert result.exit_code == 0
    assert len(result.output.rstrip().splitlines()) <= 60
    assert "--harness-meta" not in result.output and "--usage-jsonl" not in result.output
