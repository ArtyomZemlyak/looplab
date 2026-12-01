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

        # 2. A notify hook that spawns a detached child in its session and hangs is killed as a
        #    whole process group on timeout, leaving zero orphan descendants behind.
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
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        assert alive is False, f"notify hook child process {child_pid} leaked after timeout"
