"""Acceptance tests for end-to-end stdio MCP doctor and generation-bound ACK (OPEN-86-15)."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import uvicorn

from looplab.core.config import Settings
from looplab.events.eventstore import EventStore
from looplab.harness.client_doctor import DOCTOR_LEDGER, run_client_doctor
from looplab.harness.external_attempts import wrap_command
from looplab.serve.server import make_app
from tests._host_fixture import process_is_alive


def _prepare_external_run(root: Path, name: str = "ext-demo") -> Path:
    rd = root / name
    rd.mkdir(parents=True)
    settings = Settings(
        backend="toy",
        external_harness=True,
        max_nodes=3,
        deep_research_every=-1,
        concept_pivot=False,
        concept_run_base=False,
        cross_run_concepts=False,
        track_hypotheses=False,
        report_every=0,
        novelty_mode="llm",
        memory_dir=str(root.parent / "memory"),
    )
    (rd / "config.snapshot.json").write_text(
        json.dumps(settings.model_dump(mode="json")),
        encoding="utf-8",
    )
    (rd / "task.snapshot.json").write_bytes(
        (Path(__file__).resolve().parents[1] / "examples" / "toy_task.json").read_bytes()
    )
    store = EventStore(rd / "events.jsonl")
    store.append("run_started", {
        "run_id": name,
        "run_uid": "uid-doctor-01",
        "task_id": "toy-task",
        "goal": "minimize loss",
        "direction": "min",
    })
    return rd


@contextmanager
def _live_server(run_root: Path):
    app = make_app(run_root)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()


def test_live_stdio_handshake_verifies_event_delivery_and_generation_bound_ack(tmp_path):
    run_root = tmp_path / "runs"
    _prepare_external_run(run_root, "antigravity-run")

    with _live_server(run_root) as base_url:
        # 1. Delivery WITHOUT client ACK must NOT be marked ready.
        unacked = run_client_doctor(
            client="antigravity",
            run_id="antigravity-run",
            server_url=base_url,
            run_root=run_root,
            ack_behavior="await_external_ack",
        )
        assert unacked["ready"] is False
        assert unacked["code"] == "ack_missing"
        assert unacked["agent_connection"] == "delivery_unacknowledged"

        # 2. ACK carrying a stale run generation is rejected by the server and never marked ready.
        stale = run_client_doctor(
            client="antigravity",
            run_id="antigravity-run",
            server_url=base_url,
            run_root=run_root,
            ack_behavior="send_ack",
            stale_generation="f" * 64,
        )
        assert stale["ready"] is False
        assert stale["code"] == "generation_mismatch"
        assert stale["agent_connection"] == "stale_generation_ack"

        # 3. Full live stdio MCP round-trip with exact generation-bound ACK succeeds.
        verified = run_client_doctor(
            client="antigravity",
            run_id="antigravity-run",
            server_url=base_url,
            run_root=run_root,
            ack_behavior="send_ack",
        )
        assert verified["ready"] is True
        assert verified["code"] == "ready"
        assert verified["agent_connection"] == "verified_generation_ack"
        assert verified["wrap_requires_mcp"] is False
        assert verified["discovered_tool_count"] >= 3

    # Audit ledger preserves all three handshake attempts, and wrap works with zero MCP server.
    ledger_path = run_root / ".agent-events" / DOCTOR_LEDGER
    rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    assert [row["code"] for row in rows] == ["ack_missing", "generation_mismatch", "ready"]

    standalone = wrap_command(
        name="no-mcp-wrap",
        argv=[sys.executable, "-c", "print('wrap independent of mcp')"],
        run_root=tmp_path / "wrap-only",
        cwd=tmp_path,
    )
    assert standalone["status"] == "succeeded"


def test_refused_credential_or_notify_timeout_returns_actionable_code_and_cleans_process_group(
        tmp_path, monkeypatch):
    run_root = tmp_path / "protected-runs"
    _prepare_external_run(run_root, "protected-run")

    # Configure a protected server requiring both UI owner token and distinct harness token.
    monkeypatch.setenv("LOOPLAB_UI_TOKEN", "owner-master-secret-token")
    monkeypatch.setenv("LOOPLAB_HARNESS_TOKEN", "valid-scoped-harness-token")

    with _live_server(run_root) as base_url:
        # 1. Supplying a wrong credential fails immediately with actionable code and zero blind retry.
        refused = run_client_doctor(
            client="codex",
            run_id="protected-run",
            server_url=base_url,
            token="wrong-scoped-harness-token",
            run_root=run_root,
        )
        assert refused["ready"] is False
        assert refused["code"] in ("credential_refused", "access_refused")
        assert refused["agent_connection"] == "refused"

        # 2. A notify hook that spawns a child and hangs is cleaned up at timeout without orphans.
        child_pid_file = tmp_path / "hook_child.pid"
        hang_script = tmp_path / "hang_hook.py"
        hang_script.write_text(
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(child_pid_file)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        timed_out = run_client_doctor(
            client="codex",
            run_id="protected-run",
            server_url=base_url,
            token="valid-scoped-harness-token",
            run_root=run_root,
            notify_command=[sys.executable, str(hang_script)],
            notify_timeout_s=0.4,
        )
        assert timed_out["ready"] is False
        assert timed_out["code"] == "notify_timeout"
        assert timed_out["agent_connection"] == "notify_failed"

        assert child_pid_file.is_file()
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            if not process_is_alive(child_pid):
                alive = False
                break
            time.sleep(0.05)
        assert alive is False, f"notify hook child process {child_pid} leaked after timeout"


def test_hanging_mcp_stdio_server_times_out_cleanly_and_detached_hook_boundary_is_marked(tmp_path):
    from looplab.serve.agent_events import AgentEventPump

    run_root = tmp_path / "timeout-runs"
    _prepare_external_run(run_root, "timeout-run")

    # 1. P2-02: Hanging stdio MCP server is bounded by per-call/total timeout, writes `mcp_timeout`
    #    audit receipt, and terminates the hung MCP child process cleanly.
    mcp_pid_file = tmp_path / "hung_mcp.pid"
    hung_mcp = tmp_path / "hung_mcp_server.py"
    hung_mcp.write_text(
        "import os, time\n"
        f"open({str(mcp_pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    t0 = time.monotonic()
    res = run_client_doctor(
        client="antigravity",
        run_id="timeout-run",
        server_url="http://127.0.0.1:9",
        run_root=run_root,
        call_timeout_s=0.35,
        total_timeout_s=1.2,
        mcp_server_command=(sys.executable, [str(hung_mcp)]),
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0
    assert res["ready"] is False
    assert res["code"] == "mcp_timeout"
    assert res["phase"] == "initialize"
    assert res["agent_connection"] == "mcp_timeout"

    ledger_rows = [
        json.loads(line)
        for line in (run_root / ".agent-events" / DOCTOR_LEDGER).read_text(encoding="utf-8").splitlines()
    ]
    assert ledger_rows[-1]["code"] == "mcp_timeout"

    assert mcp_pid_file.is_file()
    hung_pid = int(mcp_pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 3.0
    mcp_alive = True
    while time.monotonic() < deadline:
        if not process_is_alive(hung_pid):
            mcp_alive = False
            break
        time.sleep(0.05)
    assert mcp_alive is False, f"hung MCP stdio process {hung_pid} leaked after mcp_timeout"

    # 2. P2-03: A hook child that detaches into its own session (`start_new_session=True` / setsid)
    #    escapes PGID killpg; `_run_command` accurately marks `cleanup_complete=False` and reports it!
    detached_pid_file = tmp_path / "detached.pid"
    detach_hook = tmp_path / "detach_hook.py"
    detach_hook.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "    start_new_session=True,\n"
        ")\n"
        f"open({str(detached_pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    detached_pid = None
    try:
        hook_started = time.monotonic()
        hook_res = AgentEventPump._run_command([sys.executable, str(detach_hook)], 0.35)
        assert time.monotonic() - hook_started < 5.0
        assert hook_res["ok"] is False
        assert hook_res["code"] == "notify_timeout"
        expected_scope = ("process_tree" if os.name == "nt" else
                          "process_group" if callable(getattr(os, "killpg", None)) else "leader_only")
        assert hook_res["cleanup_scope"] == expected_scope
        assert hook_res["detached_descendants_possible"] is True
        detached_pid = int(detached_pid_file.read_text(encoding="utf-8").strip())
        if sys.platform.startswith("linux"):
            assert hook_res["cleanup_complete"] is False
            assert detached_pid in hook_res["detached_descendant_pids"]
    finally:
        if detached_pid is not None:
            try:
                os.kill(detached_pid, 9)
            except OSError:
                pass
