"""Regression and acceptance tests for universal LoopLab upgrades (doc 87)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from looplab.adapters.repo_task import RepoTask
from looplab.cli import app
from looplab.engine.workspace_seed import candidate_ignore, seed_candidate_workspace, seed_repo_tree
from looplab.events.eventstore import EventStore
from looplab.harness import composite
from looplab.harness.external_attempts import wait_for_target, wrap_command
from looplab.harness.mcp_server import HarnessAPI
from looplab.harness.stdlib_mcp import StdlibMcpServer, StdlibToolAnnotations

GEN = "a" * 64


def _mock_api(tmp_path: Path, handler) -> HarnessAPI:
    api = HarnessAPI(
        "http://testserver/",
        "scoped-harness-secret-token-1234",
        request_dir=tmp_path / "req",
        transport=httpx.MockTransport(handler),
    )
    return api


def test_action_400_rejection_retires_local_lock_while_200_and_409_stay_locked(tmp_path: Path):
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        calls.append({"path": request.url.path, "body": body})
        if len(calls) == 1:
            return httpx.Response(400, json={"detail": {"code": "invalid_amendment", "message": "bad field"}})
        if len(calls) == 2:
            return httpx.Response(200, json={"ok": True, "amendment": {"amendment_id": "am_1", "version": 2}})
        return httpx.Response(200, json={"ok": True})

    api = _mock_api(tmp_path, handler)
    try:
        path = "/api/runs/demo/protocol/amendments"
        bad_body = {"expected_generation": GEN, "action_id": "exp1:experiment", "kind": "experiment", "reason": "bad"}
        r1 = api.request("POST", path, bad_body)
        assert r1["status"] == 400
        assert r1["client_request"]["server_effects"] == "rejected_retired"

        fixed_body = {**bad_body, "reason": "corrected reason", "experiment": {"experiment_id": "e1"}}
        r2 = api.request("POST", path, fixed_body)
        assert r2["status"] == 200
        assert len(calls) == 2

        # Once accepted (200), mutating the body under the same action_id MUST still fail closed locally!
        r3 = api.request("POST", path, {**fixed_body, "reason": "tampered after 200"})
        assert r3["outcome"] == "not_sent"
        assert r3["code"] == "client_request_conflict"
        assert len(calls) == 2
    finally:
        api.client.close()


def test_stdlib_mcp_server_works_over_stdio_when_mcp_package_is_absent(tmp_path: Path):
    srv = StdlibMcpServer("looplab-test", instructions="test instructions")

    @srv.tool(annotations=StdlibToolAnnotations(readOnlyHint=True, idempotentHint=True))
    def echo_pair(label: str, count: int = 2) -> dict:
        """Return a repeated label."""
        return {"label": label, "items": [label] * count}

    in_buf = io.BytesIO(
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}\n'
        b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
        b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"echo_pair","arguments":{"label":"ok","count":3}}}\n'
    )
    out_buf = io.BytesIO()
    srv.run(transport="stdio", stdin=in_buf, stdout=out_buf)
    replies = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
    assert [r["id"] for r in replies] == [1, 2, 3]
    assert replies[0]["result"]["serverInfo"]["name"] == "looplab-test"
    tool_entry = replies[1]["result"]["tools"][0]
    assert tool_entry["name"] == "echo_pair"
    assert tool_entry["annotations"]["readOnlyHint"] is True
    assert tool_entry["inputSchema"]["required"] == ["label"]
    assert json.loads(replies[2]["result"]["content"][0]["text"]) == {"label": "ok", "items": ["ok", "ok", "ok"]}

    # Subprocess verification blocking `mcp` import completely: `build_server(api)` must fall back cleanly.
    code = """
import builtins, io, json
orig_import = builtins.__import__
def block_mcp(name, *args, **kwargs):
    if name == "mcp" or name.startswith("mcp."):
        raise ModuleNotFoundError("No module named 'mcp'")
    return orig_import(name, *args, **kwargs)
builtins.__import__ = block_mcp

from looplab.harness.mcp_server import HarnessAPI, build_server
api = HarnessAPI("http://127.0.0.1:8765")
server = build_server(api)
inp = io.BytesIO(
    b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\\n'
    b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"capabilities","arguments":{}}}\\n'
)
out = io.BytesIO()
server.run(transport="stdio", stdin=inp, stdout=out)
lines = [json.loads(l) for l in out.getvalue().decode("utf-8").splitlines() if l.strip()]
names = {t["name"] for t in lines[0]["result"]["tools"]}
assert {"capabilities", "submit_experiment", "upload_per_query_slices", "submit_eval_arms"} <= names
cap = json.loads(lines[1]["result"]["content"][0]["text"])
assert "phases" in cap or "limits" in cap or isinstance(cap, dict)
api.client.close()
print("STDLIB_MCP_OK")
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "STDLIB_MCP_OK" in proc.stdout


def test_finish_run_projects_flat_report_into_campaign_overview_and_slices_upload(tmp_path: Path):
    posted_commands: list[dict] = []
    uploaded_labels: list[str] = []

    valid_progress = {
        "generation": GEN,
        "run_uid": "u1",
        "event_seq": 5,
        "at_node": 2,
        "evidence_revision": "b" * 64,
        "complete": True,
        "source_health": {
            k: {"read_complete": True} for k in ("events", "decisions", "reviews", "checkpoints")
        },
        "next_step": {
            "owner": "external_agent",
            "code": "ready",
            "title": "Ready",
            "detail": "Submit or finish",
            "reads": ["state"],
            "action": None,
            "phase_id": None,
        },
        "recorded_lifecycle": {"paused": False, "finished": False, "stop_requested": False},
        "execution": {
            "engine_running": False,
            "agent_connection": "not_measured",
            "recorded_node_counts": {
                "building": 0, "queued": 0, "evaluating": 0, "pending": 0,
                "total": 2, "running": 0, "evaluated": 2, "failed": 0,
            },
        },
        "candidate_requirements": {"effective_concepts": False, "hypothesis_statement": False},
        "candidate_blockers_if_expanding": [],
        "candidate_decisions_per_idea": {},
        "finish_reviews_due": [],
        "finish_report_due": True,
        "finish_pending_nodes": [],
        "finish_pending_nodes_truncated": False,
        "finish_pending_node_count": 0,
        "pending_checkpoints": [],
        "pending_checkpoints_truncated": False,
        "pending_checkpoint_count": 0,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p.endswith("/harness-progress"):
            return httpx.Response(200, json=valid_progress, headers={"X-LoopLab-Generation": GEN})
        if p.endswith("/commands") and request.method == "POST":
            body = json.loads(request.content)
            posted_commands.append(body)
            return httpx.Response(200, json={"id": "cmd_" + "1" * 32, "status": "succeeded",
                                             "event_type": body["type"], "event_seq": 6})
        if p.endswith("/per-query/preflight"):
            meta = json.loads(request.content)
            return httpx.Response(200, json={
                "v": 1, "ok": True, "metadata_only": True, "run_uid": "u1",
                "generation": GEN, "payload_validation": "not_checked",
                "mode": "new_upload", "metadata_validation": "checked",
                "expected_attempt": 0, "node_id": meta["node_id"], "node_terminal_seq": 4,
            })
        if p.endswith("/per-query") and request.method == "POST":
            body = json.loads(request.content)
            uploaded_labels.append(body["test_label"])
            return httpx.Response(200, json={"ok": True, "upload": {
                "upload_id": "up_1", "test_id": body["test_label"], "n_queries": 2,
                "consistency": "checked", "metrics": list(body["metrics"]),
            }})
        return httpx.Response(404, json={"detail": p})

    api = _mock_api(tmp_path, handler)
    try:
        flat_report = {
            "summary": "Hybrid v18 beats Rules",
            "objective": "Win symmetric arenas",
            "recommendation": "Promote Hybrid v18",
            "key_findings": ["+8.9 pp overall"],
        }
        fin = composite.finalize_campaign(api, "demo", GEN, key="fin1", report=flat_report)
        assert fin["ok"] is True
        report_cmd = next(c for c in posted_commands if c["type"] == "report_generated")
        content = report_cmd["data"]["content"]
        assert content["campaign_overview"]["summary"] == "Hybrid v18 beats Rules"
        assert content["campaign_overview"]["recommendation"] == "Promote Hybrid v18"

        csv_path = tmp_path / "scores.csv"
        csv_path.write_text(
            "id,family,points,utility\n"
            "m1,ridge,1.0,120.0\n"
            "m2,ridge,0.5,10.0\n"
            "m3,shield,1.0,95.0\n",
            encoding="utf-8",
        )
        up = composite.upload_per_query_slices(
            api,
            "demo",
            GEN,
            node_id=1,
            action_id="pq1",
            metrics={"points": "max", "utility": "max"},
            path=str(csv_path),
            slice_key="family",
        )
        assert up["ok"] is True
        assert up["uploaded_slices"] == ["all", "ridge", "shield"]
        assert uploaded_labels == ["all", "ridge", "shield"]
    finally:
        api.client.close()


def test_wrap_captures_cpu_ram_metrics_per_query_and_wait_settles(tmp_path: Path):
    script = tmp_path / "job.py"
    script.write_text(
        "import json, pathlib\n"
        "total = sum(i * i for i in range(50000))\n"
        "pathlib.Path('metrics.json').write_text(json.dumps({'points': 0.625, 'work': total}), encoding='utf-8')\n"
        "pathlib.Path('rows.csv').write_text('id,family,points\\na1,open,0.5\\na2,ridge,0.75\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    run_root = tmp_path / "runs"
    receipt = wrap_command(
        name="cpu-bench",
        argv=[sys.executable, str(script)],
        run_root=run_root,
        cwd=tmp_path,
        gpus="auto:0",
        metrics_file="metrics.json",
        per_query_file="rows.csv",
        slice_key="family",
    )
    assert receipt["status"] == "succeeded"
    assert receipt["metrics"]["points"] == 0.625
    assert receipt["per_query_summary"]["n_queries"] == 2
    assert receipt["per_query_summary"]["slices"]["ridge"]["points"] == 0.75
    usage = receipt.get("resource_usage")
    assert isinstance(usage, dict)
    assert usage["cpu_total_seconds"] >= 0.0

    # `looplab wait` over the attempt directory returns immediately once settled.
    cli_res = CliRunner().invoke(app, ["wait", str(run_root / "cpu-bench"), "--timeout", "5"])
    assert cli_res.exit_code == 0, cli_res.output
    waited = json.loads(cli_res.output)
    assert waited["settled"] is True and waited["timed_out"] is False
    assert waited["metrics"]["points"] == 0.625

    # `wait_for_target` over a native `events.jsonl` run produces a `commentary_draft` delta.
    native_dir = tmp_path / "native-run"
    native_dir.mkdir()
    store = EventStore(native_dir / "events.jsonl")
    store.append("run_started", {"task": "demo", "direction": "max"})
    store.append("node_created", {
        "node_id": 0, "parent_ids": [], "operator": "draft",
        "idea": {"operator": "draft"}, "code": "", "files": {},
    })
    store.append("node_evaluated", {"node_id": 0, "generation": 0, "metric": 0.50})
    store.append("node_created", {
        "node_id": 1, "parent_ids": [0], "operator": "improve",
        "idea": {"operator": "improve"}, "code": "", "files": {},
    })
    store.append("node_evaluated", {"node_id": 1, "generation": 0, "metric": 0.625})
    native_wait = wait_for_target(native_dir, node_id=1, timeout_s=2.0)
    assert native_wait["settled"] is True
    assert native_wait["metric"] == 0.625
    assert "+0.125" in native_wait["commentary_draft"]


def test_selective_seed_include_exclude_and_hardlink_avoid_monorepo_bloat(tmp_path: Path):
    repo = tmp_path / "monorepo"
    (repo / "crates" / "sim").mkdir(parents=True)
    (repo / "experiments" / "ai").mkdir(parents=True)
    (repo / "assets").mkdir(parents=True)
    (repo / "crates" / "sim" / "big.rs").write_text("fn big() {}\n" * 500, encoding="utf-8")
    (repo / "assets" / "font.bin").write_bytes(b"X" * 8192)
    (repo / "experiments" / "ai" / "candidate.py").write_text("VALUE = 42\n", encoding="utf-8")
    (repo / "experiments" / "ai" / "notes.tmp").write_text("skip\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)

    dst = tmp_path / "node_0"
    count = seed_repo_tree(
        repo,
        dst,
        candidate_ignore(),
        "tracked",
        include=("experiments/**",),
        exclude=("**/*.tmp",),
        hardlink_readonly=True,
    )
    assert int(count) == 1
    assert (dst / "experiments" / "ai" / "candidate.py").is_file()
    assert not (dst / "crates").exists()
    assert not (dst / "assets").exists()
    assert not (dst / "experiments" / "ai" / "notes.tmp").exists()

    # Also verify `RepoTask` carries `seed_include` / `seed_exclude` through `seed_candidate_workspace`.
    task = RepoTask(
        id="selective",
        goal="Selective monorepo seed",
        editable_path=str(repo),
        edit_surface=["experiments/**/*.py"],
        seed_mode="tracked",
        seed_include=["experiments/**"],
        seed_exclude=["**/*.tmp"],
        eval={"command": [sys.executable, "-c", "print('{\"score\": 1.0}')"],
              "metric": {"kind": "stdout_json", "key": "score"}},
    )
    wd2 = tmp_path / "node_1"
    rows = seed_candidate_workspace(task.repo_spec(), wd2, seed_mode="tracked")
    assert rows[0]["count"] == 1
    assert (wd2 / "experiments" / "ai" / "candidate.py").is_file()
    assert not (wd2 / "crates").exists()
