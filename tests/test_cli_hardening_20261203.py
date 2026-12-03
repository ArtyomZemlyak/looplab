"""Regression coverage for operator input and machine-readable CLI output."""

import json

import pytest
from typer.testing import CliRunner

from looplab.cli import app


@pytest.mark.parametrize(
    ("args", "diagnostic"),
    [
        (["wrap"], "non-empty executable"),
        (["wrap", "--", ""], "non-empty executable"),
        (["wrap", "--credential-refs", "{", "--", "unused"], "--credential-refs"),
        (["wrap", "--credential-refs", '{"token":NaN}', "--", "unused"], "--credential-refs"),
        (["wrap", "--descendant-settle-timeout", "-1", "--", "unused"],
         "--descendant-settle-timeout"),
        (["wait", "unused", "--poll-interval", "nan"], "--poll-interval"),
        (["wait", "unused", "--timeout", "-1"], "--timeout"),
    ],
)
def test_invalid_arguments_are_refused_before_execution(args, diagnostic):
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert diagnostic in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("contents", [
    b"{", b"[]", b"\xff", None, b'{"value":NaN}', b'{"value":1e500}',
    b'{"value":"\\ud800"}',
])
@pytest.mark.parametrize("command", ["wrap", "run-stage-dag"])
def test_json_object_file_diagnostics(tmp_path, contents, command):
    source = tmp_path / "input.json"
    if contents is not None:
        source.write_bytes(contents)
    args = (
        ["wrap", "--launch-inputs", str(source), "--", "unused"]
        if command == "wrap"
        else [command, str(source), str(tmp_path), str(tmp_path / "journal")]
    )
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert ("--launch-inputs" if command == "wrap" else "MANIFEST") in result.stderr


def test_missing_config_ssot_root_is_a_refusal(tmp_path):
    result = CliRunner().invoke(app, ["config-ssot", str(tmp_path / "missing")])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "no such runs root" in result.stderr


def test_parser_stats_stdout_is_one_json_document(tmp_path):
    (tmp_path / "spans.jsonl").write_text(
        '{"name":"structured_parse","attributes":{"attempts":1}}\n{\n', encoding="utf-8"
    )
    result = CliRunner().invoke(app, ["parser-stats", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["damaged_lines"] == 1
    assert payload["phases"]["run"]["first_try"] == 1


def test_inspect_missing_runs_root(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOPLAB_RUN_ROOT", str(tmp_path / "missing"))
    result = CliRunner().invoke(app, ["inspect"])
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert "no such runs root" in result.stderr


@pytest.mark.parametrize(("command", "exit_code"), [("parser-stats", 2), ("reap-service-files", 1)])
def test_missing_input_preserves_json_error_document(tmp_path, command, exit_code):
    result = CliRunner().invoke(app, [command, str(tmp_path / "missing"), "--json"])
    assert result.exit_code == exit_code, result.output
    assert json.loads(result.stdout)["error"]
    assert result.stderr == ""
    human = CliRunner().invoke(app, [command, str(tmp_path / "missing")])
    assert human.exit_code == exit_code, human.output
    assert human.stdout == ""
    assert json.loads(result.stdout)["error"] in human.stderr


def test_events_path_must_be_readable_as_file(tmp_path):
    (tmp_path / "events.jsonl").mkdir()
    result = CliRunner().invoke(app, ["replay", str(tmp_path)])
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert "events.jsonl" in result.stderr


def test_reap_rejects_grace_that_would_make_invalid_json(tmp_path):
    result = CliRunner().invoke(
        app, ["reap-service-files", str(tmp_path), "--grace-hours", "1e308", "--json"]
    )
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert "--grace-hours" in result.stderr
