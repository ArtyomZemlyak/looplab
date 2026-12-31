"""LoopLab v2.4 evolution test suite (strictly CPU, 0% GPU, -O safe)."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import psutil
import pytest
import yaml

from looplab.adapters.compute.accelerators import SimulatedAcceleratorProvider
from looplab.adapters.delivery.confluence_plugin import (
    ConfluencePublisher, Page, publication_action_marker,
)
from looplab.adapters.delivery.outbox_publisher import (
    ApprovalSelection, FencedPublisher, PublicationDraft, PublicationPhase, PublicationPreview,
)
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli, http_server
from looplab.clients.sdk import LoopLabClient, OWNER_HEADER
from looplab.core.meter import build_meter
from looplab.packs.review.panel import PanelConfig, ReviewPanel, RoleProfile
from looplab.protocol import dto as d
from looplab.protocol.commands import AmendPayload, StatusCommand, SubmitAmend
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.multi_arm import RECIPE_SCHEMA_V23, submit_multi_arm
from looplab.runtime.project_config import compute_closure_digest, discover_project_config
from looplab.runtime.receipts import build_report_bundle


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_cli(argv: list[str], *, client: LoopLabClient | None = None) -> tuple[int, Any]:
    out = StringIO()
    code = cli.main(argv, client=client, stdout=out)
    text = out.getvalue().strip()
    try:
        return code, json.loads(text) if text else None
    except ValueError:
        return code, text


def _write_evaluators_yaml(
    workspace: Path,
    entries: list[dict[str, Any]],
) -> Path:
    cfg_dir = workspace / ".looplab"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    eval_path = cfg_dir / "evaluators.yaml"
    eval_path.write_text(
        yaml.safe_dump({"schema_version": "looplab.evaluators/v1", "evaluators": entries}, sort_keys=False),
        encoding="utf-8",
    )
    return eval_path


def _add_eval_script(
    workspace: Path,
    *,
    filename: str,
    contract_id: str,
    endpoint: str,
    direction: str = "max",
    script_body: str,
    extra_argv: tuple[str, ...] = (),
    inferential_tier: str = "EXPLORATORY",
    protected_release_digest: str | None = None,
) -> dict[str, Any]:
    script = workspace / filename
    script.write_text(script_body, encoding="utf-8")
    argv = [sys.executable, filename, *extra_argv]
    digest = compute_closure_digest(workspace, tuple(argv), (filename,))
    entry: dict[str, Any] = {
        "eval_contract_id": contract_id,
        "release_id": "v24-test",
        "endpoint": endpoint,
        "direction": direction,
        "inferential_tier": inferential_tier,
        "argv": argv,
        "closure_files": [filename],
        "closure_sha256": digest,
    }
    if protected_release_digest is not None:
        entry["protected_release_digest"] = protected_release_digest
    return entry


def _wait_for_http_healthz(port: int, timeout_s: float = 10.0) -> None:
    import urllib.request

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1.0) as resp:
                if resp.status == 200 and json.loads(resp.read().decode()) == {"ok": True}:
                    return
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    raise TimeoutError(f"Control plane on port {port} did not become healthy in {timeout_s}s")


def _read_authority_meta(state_dir: Path) -> tuple[str, int]:
    uri = f"file:{state_dir / 'authority.sqlite'}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = dict(conn.execute("SELECT key, value FROM schema_meta").fetchall())
        return str(rows["store_incarnation_id"]), int(rows.get("reconciliation_required", 0))
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. CRITICAL CUTOVER BLOCKER: Real SIGTERM hot-upgrade & reattach to live stage
# ---------------------------------------------------------------------------

def test_hot_upgrade_reattach_live_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real subprocess `ll ui` receives SIGTERM while `_supervise` fit is running; worker survives and v2.4 reattaches."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    state_dir.mkdir()
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    sock = state_dir / "control.sock"
    marker_file = tmp_path / "fit_finished.txt"

    (ws / "fit.py").write_text(
        "import hashlib, json, os, sys, time\n"
        "print('[2026-12-25T11:00:00Z step 5/10] loss=1.25 s/step=0.4', flush=True)\n"
        "time.sleep(4.0)\n"
        "out_dir = os.environ['LOOPLAB_OUT_DIR']\n"
        "pred = os.path.join(out_dir, 'pred.json')\n"
        "payload = json.dumps({'val': 0.875}).encode()\n"
        "with open(pred, 'wb') as f:\n"
        "    f.write(payload)\n"
        "rcpt = {\n"
        "    'schema': 'looplab.output-receipt/v1',\n"
        "    'output_name': 'checkpoint',\n"
        "    'local_uri': 'local://' + pred,\n"
        "    'bytes': len(payload),\n"
        "    'sha256': hashlib.sha256(payload).hexdigest(),\n"
        "    'step': 10,\n"
        "    'expected_steps': 10,\n"
        "}\n"
        "with open(os.path.join(out_dir, 'checkpoint.receipt.json'), 'w') as f:\n"
        "    json.dump(rcpt, f)\n"
        f"open({str(marker_file)!r}, 'w').write('done')\n",
        encoding="utf-8",
    )
    e1 = _add_eval_script(
        ws,
        filename="eval_main.py",
        contract_id="main_eval",
        endpoint="ndcg",
        direction="max",
        script_body=(
            "import json, os\n"
            "with open(os.environ['LOOPLAB_INPUT_PREDICTIONS']) as f:\n"
            "    data = json.load(f)\n"
            "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
            "    json.dump({'ndcg': data['val']}, f)\n"
        ),
    )
    _write_evaluators_yaml(ws, [e1])

    port1 = _free_port()
    env = {
        **os.environ,
        "CUDA_VISIBLE_DEVICES": "",
        "LOOPLAB_OWNER_TOKEN": "tok-hot-owner",
        "LOOPLAB_STATE_DIR": str(state_dir),
        "LOOPLAB_PROJECT_DIR": str(ws),
        "LOOPLAB_SHUTDOWN_TIMEOUT_S": "10",
    }
    ui_cmd_base = [
        sys.executable, "-m", "looplab.clients.cli", "ui",
        "--state-dir", str(state_dir),
        "--socket", str(sock),
        "--host", "127.0.0.1",
        "--allow-loopback-http",
        "--ui-readonly-loopback",
        "--volatile-demo",
        "--workspace", str(ws),
    ]
    proc1 = subprocess.Popen(
        [*ui_cmd_base, "--port", str(port1)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    proc2: subprocess.Popen[bytes] | None = None
    try:
        _wait_for_http_healthz(port1, timeout_s=12.0)
        client1 = LoopLabClient(unix_socket=str(sock), owner_token="tok-hot-owner", retries=1)
        code, _ = _run_cli(
            ["start", "hot-study", "--preset", "classic-ml-fast", "--contract", "main_eval",
             "--workspace", str(ws), "--json"],
            client=client1,
        )
        assert code == 0

        replies = submit_multi_arm(client1, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "hot-study",
            "eval_contract_id": "main_eval",
            "arms": [{
                "arm_id": "hot_arm",
                "stages": [
                    {
                        "id": "fit", "role": "fit",
                        "argv": [sys.executable, "fit.py"],
                        "outputs": {"pred": "pred.json", "ckpt": "checkpoint.receipt.json"},
                    },
                    {
                        "id": "score_main", "role": "score", "needs": ["fit"],
                        "inputs": {"predictions": "stage:fit/pred"},
                        "evaluator_ref": "contract:main_eval",
                    },
                ],
            }],
        }, workspace=ws)
        aid = replies["hot_arm"].body["response"]["attempt"]["attempt_id"]

        # Wait until fit is RUNNING and capture worker_pid.
        worker_pid: int | None = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snap = client1.status(study_id="hot-study", detail="full")
            fit_stage = next((s for s in snap["stages"] if s["attempt_id"] == aid and s["stage_id"] == "fit"), None)
            if fit_stage and fit_stage["state"] == "RUNNING" and fit_stage.get("native_handle"):
                native_id = str(fit_stage["native_handle"]["native_id"])
                worker_pid = int(native_id.split(":", 1)[0])
                break
            time.sleep(0.1)
        assert worker_pid is not None and psutil.pid_exists(worker_pid)

        # Mutate evaluators.yaml on disk (v2) while fit is running!
        e2 = _add_eval_script(
            ws,
            filename="eval_v2.py",
            contract_id="second_eval",
            endpoint="mrr",
            direction="max",
            script_body="import json, os\nopen(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({'mrr': 0.5}))\n",
        )
        e1_updated = _add_eval_script(
            ws,
            filename="eval_main.py",
            contract_id="main_eval",
            endpoint="ndcg",
            direction="max",
            script_body="import json, os\nopen(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({'ndcg': 0.99}))\n",
        )
        _write_evaluators_yaml(ws, [e1_updated, e2])

        incarnation_before, recon_before = _read_authority_meta(state_dir)
        assert recon_before == 0

        # Send REAL SIGTERM to control-plane PID only!
        os.kill(proc1.pid, signal.SIGTERM)
        rc1 = proc1.wait(timeout=5.0)
        assert rc1 is not None
        # Worker process MUST survive SIGTERM of control-plane!
        assert psutil.pid_exists(worker_pid)
        incarnation_after_stop, recon_after_stop = _read_authority_meta(state_dir)
        assert incarnation_after_stop == incarnation_before
        assert recon_after_stop == 0

        # Immediately launch NEW v2.4 control plane on the exact same state_dir!
        port2 = _free_port()
        proc2 = subprocess.Popen(
            [*ui_cmd_base, "--port", str(port2)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        _wait_for_http_healthz(port2, timeout_s=12.0)
        client2 = LoopLabClient(unix_socket=str(sock), owner_token="tok-hot-owner", retries=1)

        # Observe live progress populated from .log tail while fit is still running (or right as it finishes).
        saw_progress = False
        wait_deadline = time.monotonic() + 20.0
        final_att: dict[str, Any] | None = None
        while time.monotonic() < wait_deadline:
            snap2 = client2.status(study_id="hot-study", detail="full")
            att2 = next(a for a in snap2["attempts"] if a["attempt_id"] == aid)
            prog = att2.get("progress") or {}
            if prog.get("step") == 5 and prog.get("total_steps") == 10 and prog.get("loss") == pytest.approx(1.25):
                saw_progress = True
            if att2["state"] in {"SUCCEEDED", "FAILED", "CRASHED", "CANCELLED"}:
                final_att = att2
                break
            time.sleep(0.15)
        assert saw_progress, "Expected log-tail fallback progress to populate step=5/10, loss=1.25 after reattach"
        assert final_att is not None
        assert final_att["state"] == "SUCCEEDED"
        assert final_att["measurement_validity"] == "VALID_OBSERVED"
        # Frozen v1 evaluator scored 0.875 (not the later v2 0.99)!
        assert final_att["metrics"]["ndcg"] == pytest.approx(0.875)
        assert marker_file.read_text(encoding="utf-8") == "done"
    finally:
        for p in (proc1, proc2):
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    p.kill()


# ---------------------------------------------------------------------------
# 2. P0-1: Hot reload evaluators.yaml + frozen snapshot fallback + visible error
# ---------------------------------------------------------------------------

def test_hot_reload_evaluators_and_frozen_snapshot_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit.py").write_text(
        "import json, os, time\n"
        "time.sleep(float(os.environ.get('SLEEP_S', '0.0')))\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'pred.json'), 'w') as f:\n"
        "    json.dump({'v': 0.60}, f)\n",
        encoding="utf-8",
    )
    e_v1 = _add_eval_script(
        ws,
        filename="eval_script.py",
        contract_id="rec_eval",
        endpoint="score",
        script_body=(
            "import json, os\n"
            "with open(os.environ['LOOPLAB_INPUT_PRED']) as f:\n"
            "    d = json.load(f)\n"
            "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
            "    json.dump({'score': round(d['v'] + 0.1, 4)}, f)\n"
        ),
    )
    _write_evaluators_yaml(ws, [e_v1])

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(
            ["start", "reload-study", "--preset", "classic-ml-fast", "--contract", "rec_eval",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        assert rc == 0

        # Submit Attempt 1 (v1 evaluator, sleeps briefly so we update workspace evaluators.yaml mid-flight!).
        rep1 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "reload-study",
            "eval_contract_id": "rec_eval",
            "arms": [{
                "arm_id": "arm_v1",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py"],
                     "env": {"SLEEP_S": "0.8"}, "outputs": {"pred": "pred.json"}},
                    {"id": "score", "role": "score", "needs": ["fit"],
                     "inputs": {"pred": "stage:fit/pred"}, "evaluator_ref": "contract:rec_eval"},
                ],
            }],
        }, workspace=ws)
        aid1 = rep1["arm_v1"].body["response"]["attempt"]["attempt_id"]

        # WITHOUT restarting runtime, update evaluators.yaml to v2 with BOTH a new filename AND a new argv flag!
        time.sleep(0.05)
        e_v2 = _add_eval_script(
            ws,
            filename="eval_script_v2.py",
            contract_id="rec_eval",
            endpoint="score",
            extra_argv=("--mode=v2",),
            script_body=(
                "import json, os, sys\n"
                "if '--mode=v2' not in sys.argv:\n"
                "    raise SystemExit(2)\n"
                "with open(os.environ['LOOPLAB_INPUT_PRED']) as f:\n"
                "    d = json.load(f)\n"
                "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
                "    json.dump({'score': round(d['v'] + 0.25, 4)}, f)\n"
            ),
        )
        _write_evaluators_yaml(ws, [e_v2])
        rc_amend, _ = _run_cli(
            ["amend", "reload-study", "--add-contract", "rec_eval", "--workspace", str(ws), "--json"],
            client=client,
        )
        assert rc_amend == 0

        # Submit Attempt 2 under v2 contract without restarting runtime!
        rep2 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "reload-study",
            "eval_contract_id": "rec_eval",
            "arms": [{
                "arm_id": "arm_v2",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py"],
                     "outputs": {"pred": "pred.json"}},
                    {"id": "score", "role": "score", "needs": ["fit"],
                     "inputs": {"pred": "stage:fit/pred"}, "evaluator_ref": "contract:rec_eval"},
                ],
            }],
        }, workspace=ws)
        aid2 = rep2["arm_v2"].body["response"]["attempt"]["attempt_id"]

        client.wait(targets=[aid1, aid2], timeout_s=15.0)
        snap = client.status(study_id="reload-study", detail="full")
        att1 = next(a for a in snap["attempts"] if a["attempt_id"] == aid1)
        att2 = next(a for a in snap["attempts"] if a["attempt_id"] == aid2)
        assert att1["state"] == "SUCCEEDED" and att1["measurement_validity"] == "VALID_OBSERVED"
        assert att1["metrics"]["score"] == pytest.approx(0.70)
        assert att2["state"] == "SUCCEEDED" and att2["measurement_validity"] == "VALID_OBSERVED"
        assert att2["metrics"]["score"] == pytest.approx(0.85)

        # Verify true frozen snapshot fallback (work/.looplab/evaluators.yaml) even with empty _evaluator_history!
        snap_dto = runtime.service.status(StatusCommand("reload-study", "full"), runtime.owner)
        att1_dto = next(a for a in snap_dto.attempts if a.attempt_id == aid1)
        score1_dto = next(s for s in snap_dto.stages if s.attempt_id == aid1 and s.stage_id == "score")
        work1 = runtime.stage_files.root / score1_dto.invocation_key / "work"
        assert (work1 / ".looplab" / "evaluators.yaml").is_file()
        saved_hist = dict(runtime.stage_files._evaluator_history)
        try:
            runtime.stage_files._evaluator_history.clear()
            resolved_c, resolved_argv = runtime.stage_files.resolve_score_evaluator(
                snap_dto, att1_dto, score1_dto, work1,
            )
            assert resolved_c.closure_sha256 == e_v1["closure_sha256"]
            assert resolved_argv == tuple(e_v1["argv"])
        finally:
            runtime.stage_files._evaluator_history.update(saved_hist)

        # Now tamper eval_script_v2.py WITHOUT updating evaluators.yaml / protocol -> must fail visibly!
        (ws / "eval_script_v2.py").write_text("import json, os\nopen(os.environ['LOOPLAB_METRICS_PATH'],'w').write('{\"score\":9.9}')\n")
        rep3 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "reload-study",
            "eval_contract_id": "rec_eval",
            "arms": [{
                "arm_id": "arm_tampered",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py"],
                     "outputs": {"pred": "pred.json"}},
                    {"id": "score", "role": "score", "needs": ["fit"],
                     "inputs": {"pred": "stage:fit/pred"}, "evaluator_ref": "contract:rec_eval"},
                ],
            }],
        }, workspace=ws)
        aid3 = rep3["arm_tampered"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid3], timeout_s=15.0)
        snap3 = client.status(study_id="reload-study", detail="full")
        att3 = next(a for a in snap3["attempts"] if a["attempt_id"] == aid3)
        score3 = next(s for s in snap3["stages"] if s["attempt_id"] == aid3 and s["stage_id"] == "score")
        assert att3["state"] == "FAILED"
        assert att3["measurement_validity"] != "VALID_OBSERVED"
        assert "closure_sha256 mismatch" in str(score3["external_checkpoint"].get("preparation_error", ""))
        log_file = state_dir / "processes" / (d.content_digest(score3["invocation_key"]) + ".log")
        assert log_file.is_file()
        assert "preparation_error" in log_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 3. P0-2: inferential_tier normalization and protected_release_digest
# ---------------------------------------------------------------------------

def test_evaluators_inferential_tier_normalization_and_protected_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    entry = _add_eval_script(
        ws,
        filename="open_eval.py",
        contract_id="conf_open",
        endpoint="auc",
        inferential_tier="CONFIRMATORY_WAVE",
        script_body="import json, os\nopen(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({'auc': 0.91}))\n",
    )
    _write_evaluators_yaml(ws, [entry])
    cfg = discover_project_config(ws)
    assert len(cfg.evaluators) == 1
    assert cfg.evaluators[0].contract.inferential_tier == d.InferentialTier.EXPLORATORY
    assert cfg.warnings and "normalized to EXPLORATORY" in cfg.warnings[0]
    assert "contract:conf_open" in cfg.open_evaluators

    # 1-line `ll start --contract` succeeds cleanly and reaches VALID_OBSERVED!
    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, body = _run_cli(
            ["start", "tier-study", "--preset", "classic-ml-fast", "--contract", "conf_open",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        assert rc == 0
        assert body.get("warnings")
        rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "tier-study",
            "eval_contract_id": "conf_open",
            "arms": [{
                "arm_id": "a1",
                "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:conf_open"}],
            }],
        }, workspace=ws)
        aid = rep["a1"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)
        assert runtime.supervisor.stop(timeout_s=5.0)
        snap = client.status(study_id="tier-study", detail="full")
        att = next(a for a in snap["attempts"] if a["attempt_id"] == aid)
        assert att["state"] == "SUCCEEDED"
        assert att["measurement_validity"] == "VALID_OBSERVED"

    # Fail-closed checks for protected_release_digest:
    bad_ws = tmp_path / "bad_ws"
    bad_ws.mkdir()
    bad_hex = _add_eval_script(
        bad_ws, filename="e.py", contract_id="bad_hex", endpoint="auc",
        inferential_tier="CONFIRMATORY_WAVE", protected_release_digest="not-64-hex",
        script_body="pass\n",
    )
    _write_evaluators_yaml(bad_ws, [bad_hex])
    with pytest.raises(ProtocolError) as exc1:
        discover_project_config(bad_ws)
    assert exc1.value.code == ErrorCode.INVALID_REQUEST and "Hint:" in str(exc1.value)

    bad_tier = _add_eval_script(
        bad_ws, filename="e.py", contract_id="bad_tier", endpoint="auc",
        inferential_tier="EXPLORATORY", protected_release_digest="a" * 64,
        script_body="pass\n",
    )
    _write_evaluators_yaml(bad_ws, [bad_tier])
    with pytest.raises(ProtocolError) as exc2:
        discover_project_config(bad_ws)
    assert exc2.value.code == ErrorCode.INVALID_REQUEST and "Hint:" in str(exc2.value)

    good_prot = _add_eval_script(
        bad_ws, filename="e.py", contract_id="vault_eval", endpoint="auc",
        inferential_tier="CONFIRMATORY_WAVE", protected_release_digest="b" * 64,
        script_body="pass\n",
    )
    _write_evaluators_yaml(bad_ws, [good_prot])
    prot_cfg = discover_project_config(bad_ws)
    assert prot_cfg.contracts[0].protected_release_digest == "b" * 64
    assert "contract:vault_eval" not in prot_cfg.open_evaluators


# ---------------------------------------------------------------------------
# 4. P0-3: Multi-score contracts in a single DAG + amend-pipeline --add-stage
# ---------------------------------------------------------------------------

def test_multi_score_contracts_in_single_dag_and_amend_add_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit.py").write_text(
        "import json, os, time\n"
        "time.sleep(float(os.environ.get('SLEEP_S', '0.0')))\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'pred.json'), 'w') as f:\n"
        "    json.dump({'m1': 0.81, 'm2': 0.72, 'm3': 12.5}, f)\n",
        encoding="utf-8",
    )
    (ws / "tail_check.py").write_text(
        "import json, os\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'metrics.json'), 'w') as f:\n"
        "    json.dump({'tail_ok': 1.0}, f)\n",
        encoding="utf-8",
    )
    c1 = _add_eval_script(
        ws, filename="e1.py", contract_id="c_primary", endpoint="primary_m", direction="max",
        script_body="import json, os\nd=json.load(open(os.environ['LOOPLAB_INPUT_PRED']))\nopen(os.environ['LOOPLAB_METRICS_PATH'],'w').write(json.dumps({'primary_m': d['m1']}))\n",
    )
    c2 = _add_eval_script(
        ws, filename="e2.py", contract_id="c_secondary", endpoint="secondary_m", direction="max",
        script_body="import json, os\nd=json.load(open(os.environ['LOOPLAB_INPUT_PRED']))\nopen(os.environ['LOOPLAB_METRICS_PATH'],'w').write(json.dumps({'secondary_m': d['m2'], 'primary_m': 0.11}))\n",
    )
    c3 = _add_eval_script(
        ws, filename="e3.py", contract_id="c_latency", endpoint="latency_ms", direction="min",
        script_body="import json, os\nd=json.load(open(os.environ['LOOPLAB_INPUT_PRED']))\nopen(os.environ['LOOPLAB_METRICS_PATH'],'w').write(json.dumps({'latency_ms': d['m3']}))\n",
    )
    _write_evaluators_yaml(ws, [c1, c2, c3])

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(
            ["start", "multi-score", "--preset", "classic-ml-fast", "--workspace", str(ws), "--json"],
            client=client,
        )
        assert rc == 0

        # 3 parallel score stages bound to 3 different contracts in a single DAG:
        rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "multi-score",
            "eval_contract_id": "c_primary",
            "arms": [{
                "arm_id": "tri_arm",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py"],
                     "outputs": {"pred": "pred.json"}},
                    {"id": "s1", "role": "score", "needs": ["fit"],
                     "inputs": {"pred": "stage:fit/pred"}, "evaluator_ref": "contract:c_primary"},
                    {"id": "s2", "role": "score", "needs": ["fit"],
                     "inputs": {"pred": "stage:fit/pred"}, "evaluator_ref": "contract:c_secondary"},
                    {"id": "s3", "role": "score", "needs": ["fit"],
                     "inputs": {"pred": "stage:fit/pred"}, "evaluator_ref": "contract:c_latency"},
                ],
            }],
        }, workspace=ws)
        aid = rep["tri_arm"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)
        snap = client.status(study_id="multi-score", detail="full")
        att = next(a for a in snap["attempts"] if a["attempt_id"] == aid)
        assert att["state"] == "SUCCEEDED"
        assert att["measurement_validity"] == "VALID_OBSERVED"
        # Primary score metric wins (0.81, NOT secondary's 0.11) and no false ambiguity!
        assert att["metrics"]["primary_m"] == pytest.approx(0.81)
        assert att["metrics"]["secondary_m"] == pytest.approx(0.72)
        assert att["metrics"]["latency_ms"] == pytest.approx(12.5)
        assert "ambiguous_endpoint_stages" not in (att.get("plan") or {})

        # Bundle contracts_summary covers all 3 contracts!
        bundle = build_report_bundle(snap, aid)
        csum = bundle["contracts_summary"]
        assert set(csum) == {"c_primary", "c_secondary", "c_latency"}
        assert csum["c_primary"]["value"] == pytest.approx(0.81)
        assert csum["c_secondary"]["value"] == pytest.approx(0.72)
        assert csum["c_latency"]["value"] == pytest.approx(12.5)

        # Unregistered contract or non-empty argv on role="score" rejected with 422!
        bad_rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "multi-score",
            "eval_contract_id": "c_primary",
            "arms": [{
                "arm_id": "bad_unreg",
                "stages": [{"id": "s_bad", "role": "score", "evaluator_ref": "contract:does_not_exist"}],
            }],
        }, workspace=ws)
        assert bad_rep["bad_unreg"].status == 422

        # Hot amend-pipeline --add-stage onto a live RUNNING attempt:
        live_rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "multi-score",
            "eval_contract_id": "c_primary",
            "arms": [{
                "arm_id": "live_add",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py"],
                     "env": {"SLEEP_S": "1.2"}, "outputs": {"pred": "pred.json"}},
                    {"id": "s1", "role": "score", "needs": ["fit"],
                     "inputs": {"pred": "stage:fit/pred"}, "evaluator_ref": "contract:c_primary"},
                ],
            }],
        }, workspace=ws)
        live_aid = live_rep["live_add"].body["response"]["attempt"]["attempt_id"]
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            cur = client.status(study_id="multi-score", detail="full")
            fit_st = next(s for s in cur["stages"] if s["attempt_id"] == live_aid and s["stage_id"] == "fit")
            if fit_st["state"] == "RUNNING":
                break
            time.sleep(0.05)

        add_spec = json.dumps({
            "stage_id": "extra_tail",
            "role": "postprocess",
            "argv": [sys.executable, "tail_check.py"],
            "needs": ["s1"],
        })
        rc_add, _ = _run_cli(
            ["study", "amend-pipeline", "multi-score", "--attempt", live_aid, "--add-stage", add_spec, "--json"],
            client=client,
        )
        assert rc_add == 0
        client.wait(targets=[live_aid], timeout_s=15.0)
        final_snap = client.status(study_id="multi-score", detail="full")
        tail_st = next(s for s in final_snap["stages"] if s["attempt_id"] == live_aid and s["stage_id"] == "extra_tail")
        assert tail_st["state"] == "SUCCEEDED"
        assert tail_st["metrics"]["tail_ok"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 5. P0-4: reporting.yaml validator + timeout + Confluence 2-phase attachments
# ---------------------------------------------------------------------------

class _MockConfluenceRemote:
    def __init__(self) -> None:
        self.pages: dict[str, Page] = {}
        self.attachments: dict[tuple[str, str], bytes] = {}
        self.call_order: list[tuple[str, str]] = []
        self._next_id = 100

    def get(self, page_id: str) -> Page | None:
        return self.pages.get(page_id)

    def find(self, space: str, title: str) -> Page | None:
        for p in self.pages.values():
            if (p.space, p.title) == (space, title):
                return p
        return None

    def write(self, preview: PublicationPreview, storage: str, base_version: str | None, key: d.ActionKey) -> Page:
        marker = publication_action_marker(key)
        if preview.page_id is None:
            self._next_id += 1
            pid = str(self._next_id)
            version = "1"
        else:
            pid = preview.page_id
            version = str(int(base_version or "0") + 1)
        self.call_order.append(("write", pid))
        page = Page(pid, preview.space, preview.title, version, storage, preview.expected_parent_id, marker)
        self.pages[pid] = page
        return page

    def upload_attachment(self, page_id: str, filename: str, data: bytes) -> dict[str, Any]:
        self.call_order.append(("upload", f"{page_id}:{filename}"))
        self.attachments[(page_id, filename)] = data
        return {"filename": filename, "sha256": sha256(data).hexdigest(), "verified": True}

    def verify_attachment(self, page_id: str, filename: str, expected_sha256: str) -> bool:
        blob = self.attachments.get((page_id, filename))
        return blob is not None and sha256(blob).hexdigest() == expected_sha256


def test_reporting_yaml_validator_timeout_and_confluence_attachments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    ev = _add_eval_script(
        ws, filename="eval.py", contract_id="rep_eval", endpoint="f1",
        script_body="import json, os\nopen(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({'f1': 0.88}))\n",
    )
    _write_evaluators_yaml(ws, [ev])

    # Project report validator script controlled by card's domain_extensions.mode ("fail" | "sleep" | "ok").
    val_script = ws / "validate_report.py"
    val_script.write_text(
        "import json, os, sys, time\n"
        "card = json.load(open(os.environ['LOOPLAB_REPORT_CARD_JSON']))\n"
        "mode = (card.get('domain_extensions') or {}).get('mode', 'ok')\n"
        "if mode == 'sleep':\n"
        "    time.sleep(5.0)\n"
        "if mode == 'fail':\n"
        "    print(json.dumps({'errors': 2, 'reason': 'Missing section'}))\n"
        "    sys.exit(1)\n"
        "att_dir = os.environ['LOOPLAB_REPORT_ATTACHMENTS_DIR']\n"
        "files = sorted(os.listdir(att_dir))\n"
        "print(json.dumps({'errors': 0, 'overall_ok': True, 'checked_files': files}))\n",
        encoding="utf-8",
    )
    (ws / ".looplab" / "reporting.yaml").write_text(
        yaml.safe_dump({
            "schema_version": "looplab.reporting/v1",
            "validator_script": "validate_report.py",
            "validator_timeout_s": 0.4,
            "renderer_script": "render_card.py",
        }),
        encoding="utf-8",
    )

    remote = _MockConfluenceRemote()
    # Seed existing page 50 for Phase-1 update test.
    remote.pages["50"] = Page("50", "EXP", "Existing Card", "1", "<p>old</p>")

    def _pub_factory(publications, artifacts, owner):
        def _read_blob(ref: d.ArtifactRef, ns: str) -> bytes:
            with artifacts.open(ref, None, owner) as stream:
                return stream.read()

        inner = ConfluencePublisher(
            publications, remote, read_blob=_read_blob, connector_id="confluence", namespace_id=owner.namespace_id,
        )
        return FencedPublisher(publications, inner)

    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, publisher_factory=_pub_factory,
    ) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(
            ["start", "rep-study", "--preset", "classic-ml-fast", "--contract", "rep_eval",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        assert rc == 0
        # Enable auto_report_obligation on study strategy.
        client.call("submit", kind="amend", study_id="rep-study", protocol_rev=1, driver_term=1, payload={
            "reason": "Enable auto report card",
            "plan": {"strategy": {"mode": "freehand", "auto_report_obligation": True}},
        })
        rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "rep-study",
            "eval_contract_id": "rep_eval",
            "arms": [{"arm_id": "a1", "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:rep_eval"}]}],
        }, workspace=ws)
        aid = rep["a1"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)
        assert runtime.supervisor.stop(timeout_s=5.0)

        # CLI `ll report bundle` builds deterministic bundle!
        rc_b, bundle_reply = _run_cli(["report", "bundle", aid, "--study", "rep-study", "--json"], client=client)
        assert rc_b == 0
        bundle_ref = bundle_reply["bundle_ref"]
        assert bundle_reply["bundle"]["metrics_summary"]["f1"]["value"] == pytest.approx(0.88)

        # Check auto-created author_report_card obligation has bundle_ref + renderer_script!
        snap = client.status(study_id="rep-study", detail="full")
        ob = next(o for o in snap["obligations"] if o["kind"] == "author_report_card")
        assert ob["envelope"]["context"]["bundle_ref"] == bundle_ref
        assert ob["envelope"]["context"]["renderer_script"] == "render_card.py"

        # Put content + 2 PNG attachments into CAS.
        html_bytes = b"<p>Report body with two charts</p>"
        c_ref = runtime.artifacts.put(d.BlobPut(media_type="text/html"), (html_bytes,), runtime.owner).ref
        png1 = b"\x89PNG\r\n\x1a\nchart1"
        png2 = b"\x89PNG\r\n\x1a\nchart2"
        p1_ref = runtime.artifacts.put(d.BlobPut(media_type="image/png"), (png1,), runtime.owner).ref
        p2_ref = runtime.artifacts.put(d.BlobPut(media_type="image/png"), (png2,), runtime.owner).ref
        attachments = (
            {"filename": "arch.png", "artifact_ref": p1_ref.sha256, "sha256": p1_ref.sha256},
            {"filename": "curve.png", "artifact_ref": p2_ref.sha256, "sha256": p2_ref.sha256},
        )

        # (a) Timeout rejection -> RETRY_WAIT, attempt stays SUCCEEDED, PublicationOutbox empty!
        claimed1 = client.call(
            "next", study_id="rep-study", kinds=["author_report_card"], claim=True,
        )["response"]["obligation"]
        ack_to = client.call(
            "ack",
            obligation_id=claimed1["obligation_id"],
            claim_rev=claimed1["claim"]["claim_rev"],
            status="ok",
            envelope=claimed1["envelope"],
            payload={"bundle_ref": bundle_ref, "summary": "slow", "domain_extensions": {"mode": "sleep"}},
        )["response"]["obligation"]
        assert ack_to["state"] == "RETRY_WAIT"
        assert "timed out" in ack_to["receipt"]["reason"].lower()
        assert runtime.publications.jobs(runtime.namespace_id) == ()
        snap_after_to = client.status(study_id="rep-study", detail="full")
        assert next(a for a in snap_after_to["attempts"] if a["attempt_id"] == aid)["state"] == "SUCCEEDED"

        # (b) Validator error rejection (errors=2) -> FAILED obligation, attempt STILL SUCCEEDED!
        claimed2 = client.call(
            "next", study_id="rep-study", kinds=["author_report_card"],
            target_obligation_id=ob["obligation_id"], claim=True,
        )["response"]["obligation"]
        ack_bad = client.call(
            "ack",
            obligation_id=claimed2["obligation_id"],
            claim_rev=claimed2["claim"]["claim_rev"],
            status="ok",
            envelope=claimed2["envelope"],
            payload={"bundle_ref": bundle_ref, "summary": "broken", "domain_extensions": {"mode": "fail"}},
        )["response"]["obligation"]
        assert ack_bad["state"] == "FAILED"
        assert runtime.publications.jobs(runtime.namespace_id) == ()
        snap_after_err = client.status(study_id="rep-study", detail="full")
        assert next(a for a in snap_after_err["attempts"] if a["attempt_id"] == aid)["state"] == "SUCCEEDED"

        # (c) Valid draft with 2 PNGs -> Existing page (page_id="50": upload BEFORE write) + New child page (page_id=None: upload AFTER write)!
        draft_existing = PublicationDraft(
            d.PublicationTarget("confluence", "50", runtime.namespace_id),
            PublicationPreview("EXP", "Existing Card", page_id="50"),
            c_ref, PublicationPhase.POST_RUN, base_version="1", study_id="rep-study",
            attachments=attachments,
        )
        key_ex = d.ActionKey("pub-existing-1")
        job_ex = runtime.publications.enqueue(draft_existing, key_ex)
        runtime.publications.approve(ApprovalSelection(key_ex, job_ex.revision, draft_existing.digest), runtime.owner)
        runtime.publications.drain(runtime.namespace_id, runtime.service.publisher.inner)
        done_ex = runtime.publications.get(runtime.namespace_id, key_ex)
        assert done_ex.status.value == "PUBLISHED"
        ex_ops = [op for op in remote.call_order if op[1].startswith("50")]
        assert ex_ops == [("upload", "50:arch.png"), ("upload", "50:curve.png"), ("write", "50")]

        # Phase 2: New child page (page_id=None) -> write first, then upload attachments on created page_id!
        remote.call_order.clear()
        draft_new = PublicationDraft(
            d.PublicationTarget("confluence", "new-child", runtime.namespace_id),
            PublicationPreview("EXP", "New Child Card", page_id=None, expected_parent_id="50"),
            c_ref, PublicationPhase.POST_RUN, base_version=None, study_id="rep-study",
            attachments=attachments,
        )
        key_new = d.ActionKey("pub-new-1")
        job_new = runtime.publications.enqueue(draft_new, key_new)
        runtime.publications.approve(ApprovalSelection(key_new, job_new.revision, draft_new.digest), runtime.owner)
        runtime.publications.drain(runtime.namespace_id, runtime.service.publisher.inner)
        done_new = runtime.publications.get(runtime.namespace_id, key_new)
        assert done_new.status.value == "PUBLISHED"
        created_pid = done_new.receipt.target.remote_id
        assert remote.call_order == [
            ("write", created_pid),
            ("upload", f"{created_pid}:arch.png"),
            ("upload", f"{created_pid}:curve.png"),
        ]
        # Repeat drain produces 0 duplicate writes!
        remote.call_order.clear()
        runtime.publications.drain(runtime.namespace_id, runtime.service.publisher.inner)
        assert remote.call_order == []


# ---------------------------------------------------------------------------
# 6. P0-5a: Live progress aliases, log-tail fallback, NO settlement from PROGRESS.json
# ---------------------------------------------------------------------------

def test_live_progress_aliases_log_fallback_and_no_settlement_from_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    custom_prog = tmp_path / "custom_prog.json"
    env_dump = tmp_path / "env_dump.json"
    (ws / "fit_only_progress.py").write_text(
        "import json, os, time\n"
        f"open({str(env_dump)!r}, 'w').write(json.dumps({{'LOOPLAB_PROGRESS_PATH': os.environ.get('LOOPLAB_PROGRESS_PATH')}}))\n"
        f"open({str(custom_prog)!r}, 'w').write(json.dumps({{'step': 40, 'total_steps': 100, 'step_seconds': 2.5, 'loss_total_ce': 1.42, 'gpu_hours_cum': 3.5}}))\n"
        "time.sleep(0.5)\n",
        encoding="utf-8",
    )

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(["start", "prog-study", "--preset", "classic-ml-fast", "--contract", "c1", "--json"], client=client)
        assert rc == 0

        rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "prog-study",
            "eval_contract_id": "c1",
            "arms": [{
                "arm_id": "p1",
                "stages": [{
                    "id": "fit", "role": "fit",
                    "argv": [sys.executable, "fit_only_progress.py"],
                    "checkpoint": {"progress_file": str(custom_prog)},
                }],
            }],
        }, workspace=ws)
        aid = rep["p1"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)
        snap = client.status(study_id="prog-study", detail="full")
        att = next(a for a in snap["attempts"] if a["attempt_id"] == aid)
        assert att["state"] == "SUCCEEDED"
        # LOOPLAB_PROGRESS_PATH was exported!
        dumped = json.loads(env_dump.read_text(encoding="utf-8"))
        assert dumped["LOOPLAB_PROGRESS_PATH"] and dumped["LOOPLAB_PROGRESS_PATH"].endswith("PROGRESS.json")
        # Live progress normalized universal aliases (step_seconds, loss_*, gpu_hours_cum, eta_s)!
        prog = att["progress"]
        assert prog["step"] == 40 and prog["total_steps"] == 100
        assert prog["sec_per_step"] == pytest.approx(2.5)
        assert prog["loss"] == pytest.approx(1.42)
        assert prog["device_hours"] == pytest.approx(3.5)
        assert prog["eta_s"] == pytest.approx(150.0)
        # PROGRESS.json MUST NEVER populate final attempt metrics!
        assert att["metrics"] == {}
        assert att["measurement_validity"] == "NOT_MEASURED"

        # Log-tail fallback unit check:
        log_file = tmp_path / "sample.log"
        log_file.write_text(
            "init ok\n[2026-12-25 step 16500/32455] loss=10.3150 lr=1e-4 s/step=2.815 mem=93.7G\n",
            encoding="utf-8",
        )
        fake_stage = d.StageRun(
            "a", "fit", 1, "fit", "inv-log-test", d.StageState.RUNNING,
            d.StageSpec("fit", "fit", ("echo",)),
        )
        parsed_log = runtime.stage_files.read_live_progress(fake_stage, log_path=log_file)
        assert parsed_log is not None
        assert parsed_log["step"] == 16500
        assert parsed_log["total_steps"] == 32455
        assert parsed_log["loss"] == pytest.approx(10.315)
        assert parsed_log["sec_per_step"] == pytest.approx(2.815)
        assert parsed_log["eta_s"] == pytest.approx(round((32455 - 16500) * 2.815, 2))


# ---------------------------------------------------------------------------
# 7. P0-5b: Fail-closed role="score" on empty or missing endpoint
# ---------------------------------------------------------------------------

def test_score_stage_fail_closed_on_empty_or_missing_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    e_empty = _add_eval_script(
        ws, filename="eval_empty.py", contract_id="empty_eval", endpoint="ndcg",
        script_body="print('exit 0 without writing score.json')\n",
    )
    e_wrong = _add_eval_script(
        ws, filename="eval_wrong.py", contract_id="wrong_key_eval", endpoint="ndcg",
        script_body="import json, os\nopen(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({'other_metric': 0.5}))\n",
    )
    _write_evaluators_yaml(ws, [e_empty, e_wrong])

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(["start", "fc-study", "--preset", "classic-ml-fast", "--workspace", str(ws), "--json"], client=client)
        assert rc == 0

        rep1 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "fc-study",
            "eval_contract_id": "empty_eval",
            "arms": [{"arm_id": "a_empty", "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:empty_eval"}]}],
        }, workspace=ws)
        rep2 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "fc-study",
            "eval_contract_id": "wrong_key_eval",
            "arms": [{"arm_id": "a_wrong", "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:wrong_key_eval"}]}],
        }, workspace=ws)
        a1 = rep1["a_empty"].body["response"]["attempt"]["attempt_id"]
        a2 = rep2["a_wrong"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[a1, a2], timeout_s=15.0)
        snap = client.status(study_id="fc-study", detail="full")
        for aid in (a1, a2):
            att = next(a for a in snap["attempts"] if a["attempt_id"] == aid)
            st = next(s for s in snap["stages"] if s["attempt_id"] == aid and s["stage_id"] == "score")
            assert st["state"] == "FAILED"
            assert att["state"] == "FAILED"
            assert att["measurement_validity"] != "VALID_OBSERVED"
            assert st["external_checkpoint"].get("settlement_error")

        # Verify P1-C: supervisor._expected_score_endpoint resolves 'ndcg' even with cleared in-memory cache!
        snap_dto = runtime.service.status(StatusCommand("fc-study", "full"), runtime.owner)
        score2_dto = next(s for s in snap_dto.stages if s.attempt_id == a2 and s.stage_id == "score")
        runtime.stage_files._prepared_score_endpoints.clear()
        expected_ep = runtime.supervisor._expected_score_endpoint(score2_dto)
        assert expected_ep == "ndcg"
        failed_obs, _ = runtime.stage_files.settle(
            score2_dto,
            d.ExecutionObservation(score2_dto.invocation_key, score2_dto.execution_fence, d.StageState.SUCCEEDED),
            runtime.owner,
            expected_endpoint=expected_ep,
        )
        assert failed_obs.state == d.StageState.FAILED


# ---------------------------------------------------------------------------
# 8. P0-6: Active study selection, topological DAG, PSS, Bearer/healthz/readonly, global --socket
# ---------------------------------------------------------------------------

def test_ui_active_study_topological_dag_pss_and_auth_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "step.py").write_text("import time; time.sleep(0.05)\n", encoding="utf-8")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        # Create alphabetically FIRST idle study "aaa-idle", and SECOND active study "zzz-active".
        _run_cli(["start", "aaa-idle", "--preset", "classic-ml-fast", "--contract", "c1", "--json"], client=client)
        _run_cli(["start", "zzz-active", "--preset", "classic-ml-fast", "--contract", "c1", "--json"], client=client)

        rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "zzz-active",
            "eval_contract_id": "c1",
            "arms": [{
                "arm_id": "dag_arm",
                "stages": [
                    {"id": "z_prep", "role": "prep", "argv": [sys.executable, "step.py"]},
                    {"id": "a_fit", "role": "fit", "needs": ["z_prep"], "argv": [sys.executable, "step.py"]},
                    {"id": "m_post", "role": "postprocess", "needs": ["a_fit"], "argv": [sys.executable, "step.py"]},
                ],
            }],
        }, workspace=ws)
        aid = rep["dag_arm"].body["response"]["attempt"]["attempt_id"]

        # Before waiting, build_meter(snapshot, None) picks zzz-active because it has active stages!
        snap_now = runtime.service.status(StatusCommand(None, "full"), runtime.owner)
        meter = build_meter(snap_now, None)
        assert meter["study"] == "zzz-active"

        client.wait(targets=[aid], timeout_s=15.0)

        readonly_ctx = d.AccessContext("loopback-viewer", runtime.namespace_id, "loopback-ro", "worker", capabilities=("read",))
        auth = http_server.HeaderAuth(
            owners={"tok-owner": runtime.owner},
            readonly_loopback_access=readonly_ctx,
        )
        app = runtime.create_web_app(auth=auth)
        with TestClient(app) as http:
            # Public /healthz without auth:
            hz = http.get("/healthz")
            assert hz.status_code == 200 and hz.json() == {"ok": True}

            # Authorization: Bearer works on protected /api/health:
            h_bearer = http.get("/api/health", headers={"Authorization": "Bearer tok-owner"})
            assert h_bearer.status_code == 200
            assert h_bearer.json()["version"] in {"2.4.0", "2.5.0", "2.5.1", "2.6.0", "2.7.0", "2.7.1", "2.7.2", "2.7.3", "2.8.0"}
            assert "publisher_configured" in h_bearer.json()

            # Conflicting X-LoopLab-Owner + Bearer -> 401!
            h_conflict = http.get(
                "/api/health",
                headers={OWNER_HEADER: "tok-owner", "Authorization": "Bearer tok-owner"},
            )
            assert h_conflict.status_code == 401

            # Opt-in --ui-readonly-loopback: GET /api/overview -> 200, POST /v1/submit -> 401!
            ov = http.get("/api/overview")
            assert ov.status_code == 200
            ov_body = ov.json()
            assert "cluster_active_slots" in ov_body
            assert ov_body["meter"]["study"] == "zzz-active"
            post_anon = http.post("/v1/submit", json={})
            assert post_anon.status_code in {401, 403}

            # /api/attempts/{aid} returns topologically sorted stages & stage_views (z_prep -> a_fit -> m_post):
            det = http.get(f"/api/attempts/{aid}")
            assert det.status_code == 200
            det_body = det.json()
            assert [s["stage_id"] for s in det_body["stages"]] == ["z_prep", "a_fit", "m_post"]
            assert [v["stage_id"] for v in det_body["stage_views"]] == ["z_prep", "a_fit", "m_post"]
            assert [v["level"] for v in det_body["stage_views"]] == [0, 1, 2]
            assert all("CPU" in v["resource_summary"] for v in det_body["stage_views"])

    # Global `--socket` before subcommand works cleanly:
    parsed = cli._parser().parse_args(["--socket", "/tmp/example.sock", "status", "--json"])
    assert parsed.global_socket == "/tmp/example.sock" and parsed.verb == "status" and parsed.as_json is True


# ---------------------------------------------------------------------------
# 9. P1-1: Batch 0-GPU CPU eval of anchors + Anchor & Contract Leaderboard
# ---------------------------------------------------------------------------

def test_batch_cpu_eval_anchors_and_leaderboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "predict.py").write_text(
        "import json, os\n"
        "v = float(os.environ['PRED_VAL'])\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'predictions.json'), 'w') as f:\n"
        "    json.dump({'v': v}, f)\n",
        encoding="utf-8",
    )
    e1 = _add_eval_script(
        ws, filename="eval_v1.py", contract_id="eval_v1", endpoint="acc", direction="max",
        script_body="import json, os\nd=json.load(open(os.environ['LOOPLAB_INPUT_PREDICTIONS']))\nopen(os.environ['LOOPLAB_METRICS_PATH'],'w').write(json.dumps({'acc': d['v']}))\n",
    )
    e2 = _add_eval_script(
        ws, filename="eval_v2.py", contract_id="eval_v2", endpoint="acc_v2", direction="max",
        script_body="import json, os\nd=json.load(open(os.environ['LOOPLAB_INPUT_PREDICTIONS']))\nopen(os.environ['LOOPLAB_METRICS_PATH'],'w').write(json.dumps({'acc_v2': round(d['v'] + 0.05, 4)}))\n",
    )
    _write_evaluators_yaml(ws, [e1, e2])

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        # Start with only eval_v1 initially.
        rc, _ = _run_cli(
            ["start", "anchor-study", "--preset", "classic-ml-fast", "--contract", "eval_v1",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        assert rc == 0

        # Submit ctrl_anchor first (using role="postprocess" for predictions, matching multi-stage prod DAGs!).
        rep_ctrl = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "anchor-study",
            "eval_contract_id": "eval_v1",
            "arms": [{
                "arm_id": "ctrl_anchor",
                "stages": [
                    {"id": "predict_lc", "role": "postprocess", "argv": [sys.executable, "predict.py"],
                     "env": {"PRED_VAL": "0.70"}, "outputs": {"predictions": "predictions.json"}},
                    {"id": "score", "role": "score", "needs": ["predict_lc"],
                     "inputs": {"predictions": "stage:predict_lc/predictions"}, "evaluator_ref": "contract:eval_v1"},
                ],
            }],
        }, workspace=ws)
        a_ctrl = rep_ctrl["ctrl_anchor"].body["response"]["attempt"]["attempt_id"]
        ctrl_exp_id = rep_ctrl["ctrl_anchor"].body["response"]["attempt"]["experiment_id"]
        rep_cands = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "anchor-study",
            "eval_contract_id": "eval_v1",
            "arms": [
                {
                    "arm_id": "cand_b",
                    "control_exp_id": ctrl_exp_id,
                    "stages": [
                        {"id": "predict", "role": "predict", "argv": [sys.executable, "predict.py"],
                         "env": {"PRED_VAL": "0.75"}, "outputs": {"predictions": "predictions.json"}},
                        {"id": "score", "role": "score", "needs": ["predict"],
                         "inputs": {"predictions": "stage:predict/predictions"}, "evaluator_ref": "contract:eval_v1"},
                    ],
                },
                {
                    "arm_id": "cand_c",
                    "control_exp_id": ctrl_exp_id,
                    "stages": [
                        {"id": "predict", "role": "predict", "argv": [sys.executable, "predict.py"],
                         "env": {"PRED_VAL": "0.80"}, "outputs": {"predictions": "predictions.json"}},
                        {"id": "score", "role": "score", "needs": ["predict"],
                         "inputs": {"predictions": "stage:predict/predictions"}, "evaluator_ref": "contract:eval_v1"},
                    ],
                },
            ],
        }, workspace=ws)
        a_b = rep_cands["cand_b"].body["response"]["attempt"]["attempt_id"]
        a_c = rep_cands["cand_c"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[a_ctrl, a_b, a_c], timeout_s=15.0)

        # Calling `ll eval` for eval_v2 before amending returns helpful hint!
        rc_miss, miss_body = _run_cli(
            ["eval", "--study", "anchor-study", "--contract", "eval_v2",
             "--attempts", f"{a_ctrl},{a_b},{a_c}", "--workspace", str(ws), "--json"],
            client=client,
        )
        assert rc_miss != 0
        assert "ll amend anchor-study --add-contract eval_v2" in miss_body.get("hint", "")

        # Amend study to add eval_v2, preview, then execute batch 0-GPU eval!
        rc_am, _ = _run_cli(
            ["amend", "anchor-study", "--add-contract", "eval_v2", "--workspace", str(ws), "--json"],
            client=client,
        )
        assert rc_am == 0

        rc_prev, prev_body = _run_cli(
            ["eval", "--study", "anchor-study", "--contract", "eval_v2",
             "--attempts", f"{a_ctrl},{a_b},{a_c}", "--preview", "--json"],
            client=client,
        )
        assert rc_prev == 0 and prev_body["preview"] is True and prev_body["count"] == 3
        assert all(p["accelerator_count"] == 0 for p in prev_body["plans"])

        rc_ev, ev_body = _run_cli(
            ["eval", "--study", "anchor-study", "--contract", "eval_v2",
             "--attempts", f"{a_ctrl},{a_b},{a_c}", "--json"],
            client=client,
        )
        assert rc_ev == 0 and len(ev_body["eval_attempt_ids"]) == 3
        client.wait(targets=ev_body["eval_attempt_ids"], timeout_s=15.0)

        snap = client.status(study_id="anchor-study", detail="full")
        for eaid in ev_body["eval_attempt_ids"]:
            eatt = next(a for a in snap["attempts"] if a["attempt_id"] == eaid)
            assert eatt["state"] == "SUCCEEDED"
            assert eatt["measurement_validity"] == "VALID_OBSERVED"

        # Verify /api/overview leaderboard contains all contracts & delta_vs_ctrl & anchors!
        app = runtime.create_web_app(auth=http_server.HeaderAuth(owners={"tok": runtime.owner}))
        with TestClient(app) as http:
            ov = http.get("/api/overview?study_id=anchor-study", headers={OWNER_HEADER: "tok"}).json()
            lb = ov["leaderboard"]
            v2_rows = {r["attempt_id"]: r for r in lb if r["eval_contract_id"] == "eval_v2"}
            assert set(v2_rows) == {a_ctrl, a_b, a_c}
            assert v2_rows[a_ctrl]["is_anchor"] is True
            assert v2_rows[a_c]["value"] == pytest.approx(0.85)
            assert v2_rows[a_c]["delta_vs_ctrl"] == pytest.approx(0.10)

        # P1-B: update eval_v2 via `ll amend --add-contract eval_v2` and re-run `ll eval` -> 0 409 collisions!
        e2_updated = _add_eval_script(
            ws, filename="eval_v2.py", contract_id="eval_v2", endpoint="acc_v2", direction="max",
            script_body="import json, os\nd=json.load(open(os.environ['LOOPLAB_INPUT_PREDICTIONS']))\nopen(os.environ['LOOPLAB_METRICS_PATH'],'w').write(json.dumps({'acc_v2': round(d['v'] + 0.08, 4)}))\n",
        )
        _write_evaluators_yaml(ws, [e1, e2_updated])
        rc_am2, _ = _run_cli(
            ["amend", "anchor-study", "--add-contract", "eval_v2", "--workspace", str(ws), "--json"],
            client=client,
        )
        assert rc_am2 == 0
        rc_ev2, ev_body2 = _run_cli(
            ["eval", "--study", "anchor-study", "--contract", "eval_v2",
             "--attempts", f"{a_ctrl},{a_c}", "--json"],
            client=client,
        )
        assert rc_ev2 == 0 and len(ev_body2["eval_attempt_ids"]) == 2
        client.wait(targets=ev_body2["eval_attempt_ids"], timeout_s=15.0)
        snap2 = client.status(study_id="anchor-study", detail="full")
        updated_vals = {}
        for eaid in ev_body2["eval_attempt_ids"]:
            eatt = next(a for a in snap2["attempts"] if a["attempt_id"] == eaid)
            assert eatt["state"] == "SUCCEEDED"
            assert eatt["measurement_validity"] == "VALID_OBSERVED"
            updated_vals[eatt["parent_attempt_id"]] = eatt["metrics"]["acc_v2"]
        assert updated_vals[a_ctrl] == pytest.approx(0.78)
        assert updated_vals[a_c] == pytest.approx(0.88)


# ---------------------------------------------------------------------------
# 10. P1-2: External swarm review obligation, secret-leak gate, KG projection
# ---------------------------------------------------------------------------

def test_external_swarm_review_obligation_secret_gate_and_kg_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    ev = _add_eval_script(
        ws, filename="e.py", contract_id="rev_eval", endpoint="f1",
        script_body="import json, os\nopen(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({'f1': 0.77}))\n",
    )
    _write_evaluators_yaml(ws, [ev])

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(["start", "rev-study", "--preset", "classic-ml-fast", "--contract", "rev_eval", "--workspace", str(ws), "--json"], client=client)
        rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "rev-study",
            "eval_contract_id": "rev_eval",
            "arms": [{"arm_id": "r1", "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:rev_eval"}]}],
        }, workspace=ws)
        aid = rep["r1"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)

        rc_open, opened = _run_cli(
            ["review", "open", "--study", "rev-study", "--attempts", aid, "--role", "arbiter",
             "--cycle-id", "cycle-001", "--json"],
            client=client,
        )
        assert rc_open == 0
        ob_id = opened["obligation_id"]
        input_digest = opened["input_digest"]
        allowed_ref = opened["allowed_evidence_refs"][0]

        rc_st, status_rows = _run_cli(["review", "status", "--study", "rev-study", "--json"], client=client)
        assert rc_st == 0 and status_rows["count"] == 1

        # (a) Secret leak in review JSON -> rejected fail-closed!
        leak_file = tmp_path / "leak.json"
        leak_file.write_text(json.dumps({
            "schema_version": "looplab-review/v1",
            "role": "arbiter",
            "cycle_id": "cycle-001",
            "round": 1,
            "input_digest": input_digest,
            "session": "swarm-1",
            "findings": [{
                "claim": "Leaked Authorization: Bearer sk-secret-token-12345",
                "evidence_refs": [allowed_ref],
                "scope": "rev-study",
                "falsifier": "none",
                "uncertainty": "low",
            }],
            "verification_gaps": [],
        }), encoding="utf-8")
        rc_leak, leak_res = _run_cli(["review", "ack", ob_id, "--file", str(leak_file), "--json"], client=client)
        assert rc_leak != 0
        assert "credential" in str(leak_res.get("reason", "")).lower() or "bearer" in str(leak_res.get("reason", "")).lower()

        # Open fresh cycle for valid review with registry_deltas -> projects Problem & Lesson!
        rc_open2, opened2 = _run_cli(
            ["review", "open", "--study", "rev-study", "--attempts", aid, "--role", "arbiter",
             "--cycle-id", "cycle-002", "--json"],
            client=client,
        )
        assert rc_open2 == 0
        ob2 = opened2["obligation_id"]
        valid_file = tmp_path / "valid_review.json"
        valid_file.write_text(json.dumps({
            "schema_version": "looplab-review/v1",
            "role": "arbiter",
            "cycle_id": "cycle-002",
            "round": 1,
            "input_digest": opened2["input_digest"],
            "session": "swarm-2",
            "findings": [{
                "claim": "Score verified cleanly",
                "evidence_refs": [opened2["allowed_evidence_refs"][0]],
                "scope": "rev-study",
                "falsifier": "re-run with seed 2",
                "uncertainty": "low",
            }],
            "verification_gaps": [],
            "registry_deltas": {
                "problems": [{
                    "problem_id": "prob-eval-drift",
                    "state": "SUSPECTED",
                    "severity": "medium",
                    "resolution_criteria": "Sync evaluator checksum",
                }],
                "lessons": [{
                    "lesson_id": "lesson-hot-reload",
                    "direction_assessment": "SUPPORTED",
                    "implementation_status": "VALID_IMPL",
                    "applicability_scope": {"study_id": "rev-study"},
                }],
            },
        }), encoding="utf-8")
        rc_ok, ack_res = _run_cli(["review", "ack", ob2, "--file", str(valid_file), "--json"], client=client)
        assert rc_ok == 0 and ack_res["accepted"] is True
        assert ack_res["recorded_problems"] == ["prob-eval-drift"]
        assert ack_res["recorded_lessons"] == ["lesson-hot-reload"]

        # Verify knowledge graph projection has both Problem and Lesson!
        runtime.sync_knowledge(runtime.owner)
        snap = client.status(study_id="rev-study", detail="full")
        assert any(p["problem_id"] == "prob-eval-drift" for p in snap["problems"])
        kg_lessons = runtime.knowledge.query(d.GraphQuery(runtime.namespace_id, type_ids=("Lesson",)), runtime.owner)
        assert any(
            item.get("entity_id") == "lesson-hot-reload" or item.get("lesson_id") == "lesson-hot-reload"
            for item in kg_lessons.items
        )

    # PanelConfig.require_diverse_models allows same provider with distinct models & distinct arbiter:
    cfg_same_provider = PanelConfig(
        reviewers={
            "rev_a": RoleProfile("google", "model-alpha"),
            "rev_b": RoleProfile("google", "model-beta"),
        },
        arbiter_role="arbiter",
        arbiter=RoleProfile("google", "model-gamma"),
        require_diverse_providers=False,
        require_diverse_models=True,
    )
    panel = ReviewPanel(
        waves=None,  # type: ignore[arg-type]
        config=cfg_same_provider,
        wait=lambda *_: None,  # type: ignore[arg-type,return-value]
        verify=lambda *_: {},
        archive=lambda *_: d.ArtifactRef("a" * 64),
    )
    assert len(panel.reviewer_names) == 2


# ---------------------------------------------------------------------------
# 11. P1-3a: Doctor subprocess FUSE timeout + evaluator drift detection
# ---------------------------------------------------------------------------

def test_doctor_subprocess_fuse_timeout_and_evaluator_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    e1 = _add_eval_script(
        ws, filename="ev.py", contract_id="drift_eval", endpoint="m",
        script_body="print('v1')\n",
    )
    _write_evaluators_yaml(ws, [e1])
    (ws / ".looplab" / "doctor.yaml").write_text(
        yaml.safe_dump({
            "schema_version": "looplab.doctor/v1",
            "disk_paths": [{"path": str(tmp_path), "min_free_gib": 0.01, "severity": "error"}],
            "probe_paths": [{"path": str(tmp_path), "timeout_s": 0.3, "severity": "warning"}],
        }),
        encoding="utf-8",
    )

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(
            ["start", "drift-study", "--preset", "classic-ml-fast", "--contract", "drift_eval",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        assert rc == 0

        # Mutate evaluator on disk so it drifts from active OPEN study ProtocolRevision!
        e2 = _add_eval_script(
            ws, filename="ev.py", contract_id="drift_eval", endpoint="m",
            script_body="print('v2-changed')\n",
        )
        _write_evaluators_yaml(ws, [e2])

        # Simulate hung FUSE mount by running a real child Python subprocess that sleeps 30s!
        monkeypatch.setattr(cli, "_PATH_PROBE_CODE", "import time; time.sleep(30)")
        t0 = time.monotonic()
        rep = cli.run_doctor(state_dir=state_dir, workspace=ws, client=client)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"ll doctor took too long ({elapsed:.2f}s) on hung probe"
        body = rep.body
        probe_check = next(c for c in body["checks"] if c["check"] == "path_probe")
        assert probe_check["ok"] is False and probe_check["error"] == "timeout"
        sync_check = next(c for c in body["checks"] if c["check"] == "evaluators_sync")
        assert sync_check["ok"] is False and len(sync_check["drifts"]) == 1
        assert sync_check["drifts"][0]["eval_contract_id"] == "drift_eval"


# ---------------------------------------------------------------------------
# 12. P1-3b + Block B: wait --study --any ignores historical settled + 3 profiles + grep gate
# ---------------------------------------------------------------------------

def test_wait_study_any_ignores_historical_settled_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit.py").write_text(
        "import os, time\n"
        "time.sleep(float(os.environ.get('SLEEP_S', '0.0')))\n",
        encoding="utf-8",
    )

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(["start", "wait-study", "--preset", "classic-ml-fast", "--contract", "c1", "--json"], client=client)

        # Historical attempt_1 settles immediately.
        rep1 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "wait-study",
            "eval_contract_id": "c1",
            "arms": [{"arm_id": "old_arm", "stages": [{"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py"]}]}],
        }, workspace=ws)
        aid1 = rep1["old_arm"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid1], timeout_s=10.0)

        # Live attempt_2 takes ~0.9s.
        rep2 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "wait-study",
            "eval_contract_id": "c1",
            "arms": [{"arm_id": "new_arm", "stages": [
                {"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py"], "env": {"SLEEP_S": "0.9"}},
            ]}],
        }, workspace=ws)
        aid2 = rep2["new_arm"].body["response"]["attempt"]["attempt_id"]

        t0 = time.monotonic()
        rc, wbody = _run_cli(
            ["wait", "--study", "wait-study", "--any", "--on-stage", "fit", "--timeout-s", "10", "--json"],
            client=client,
        )
        elapsed = time.monotonic() - t0
        assert rc == 0
        assert wbody["timed_out"] is False
        assert elapsed >= 0.4, f"wait --study --any returned prematurely ({elapsed:.2f}s) on historical attempt!"
        settled_aids = {row["attempt_id"] for row in wbody["settled_stages"]}
        assert settled_aids == {aid2}


def test_three_diverse_ml_profiles_and_grep_purity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 3 unrelated ML profiles (GPU DAG, 0-GPU CPU DAG, REUSED/no-fit SubmitEval) + Block B grep gate."""
    # (A) Block B strict grep purity gate across entire looplab/ package (tokens split for repo hygiene):
    looplab_root = Path(__file__).resolve().parents[1] / "looplab"
    blocked_terms = (
        "u" + "t1", "sam" + "okat", "minione" + "rec", "qw" + "en", "fri" + "da",
        "rdl" + "ae", "combo" + "set", "ecom" + "client", "nos_" + "composite",
        "eval_" + "v2", "live_" + "cart", "pure_" + "rust",
    )
    forbidden = re.compile("|".join(map(re.escape, blocked_terms)), re.IGNORECASE)
    leaks: list[str] = []
    for py_file in sorted(looplab_root.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if forbidden.search(line):
                leaks.append(f"{py_file.relative_to(looplab_root)}:{lineno}: {line.strip()}")
    assert leaks == [], f"Domain leaks detected in looplab/: {leaks}"

    # (B) 3 diverse ML profiles on CPU without core modifications:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "run_step.py").write_text(
        "import json, os\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'predictions.json'), 'w') as f:\n"
        "    json.dump({'v': float(os.environ.get('VAL', '0.5'))}, f)\n",
        encoding="utf-8",
    )
    ev = _add_eval_script(
        ws, filename="ev.py", contract_id="univ_eval", endpoint="metric",
        script_body="import json, os\nd=json.load(open(os.environ['LOOPLAB_INPUT_PREDICTIONS']))\nopen(os.environ['LOOPLAB_METRICS_PATH'],'w').write(json.dumps({'metric': d['v']}))\n",
    )
    _write_evaluators_yaml(ws, [ev])

    inventory = SimulatedAcceleratorProvider(count=2, cpu_cores=8, ram_mib=16384, cpu_only_bindings=True)
    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=inventory,
    ) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        # Profile 1: Multi-GPU DAG (simulated via StaticInventoryProvider on CPU)
        _run_cli(["start", "prof-gpu", "--preset", "classic-ml-fast", "--contract", "univ_eval", "--workspace", str(ws), "--json"], client=client)
        r_gpu = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "prof-gpu",
            "eval_contract_id": "univ_eval",
            "arms": [{
                "arm_id": "gpu_arm",
                "stages": [
                    {"id": "predict", "role": "predict", "argv": [sys.executable, "run_step.py"],
                     "env": {"VAL": "0.91"}, "resources": {"gpus": 2, "cpus": 2},
                     "outputs": {"predictions": "predictions.json"}},
                    {"id": "score", "role": "score", "needs": ["predict"],
                     "inputs": {"predictions": "stage:predict/predictions"}, "evaluator_ref": "contract:univ_eval"},
                ],
            }],
        }, workspace=ws)
        a_gpu = r_gpu["gpu_arm"].body["response"]["attempt"]["attempt_id"]

        # Profile 2: Strictly 0-GPU CPU DAG
        _run_cli(["start", "prof-cpu", "--preset", "classic-ml-fast", "--contract", "univ_eval", "--workspace", str(ws), "--json"], client=client)
        r_cpu = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "prof-cpu",
            "eval_contract_id": "univ_eval",
            "arms": [{
                "arm_id": "cpu_arm",
                "stages": [
                    {"id": "predict", "role": "predict", "argv": [sys.executable, "run_step.py"],
                     "env": {"VAL": "0.65"}, "resources": {"gpus": 0, "cpus": 2},
                     "outputs": {"predictions": "predictions.json"}},
                    {"id": "score", "role": "score", "needs": ["predict"],
                     "inputs": {"predictions": "stage:predict/predictions"}, "evaluator_ref": "contract:univ_eval"},
                ],
            }],
        }, workspace=ws)
        a_cpu = r_cpu["cpu_arm"].body["response"]["attempt"]["attempt_id"]

        client.wait(targets=[a_gpu, a_cpu], timeout_s=15.0)

        # Profile 3: No-fit batch 0-GPU SubmitEval over Profile 2's predictions
        rc_eval, ev_out = _run_cli(
            ["eval", "--study", "prof-cpu", "--contract", "univ_eval", "--attempts", a_cpu, "--json"],
            client=client,
        )
        assert rc_eval == 0 and len(ev_out["eval_attempt_ids"]) == 1
        a_eval = ev_out["eval_attempt_ids"][0]
        client.wait(targets=[a_eval], timeout_s=15.0)

        full = client.status(detail="full")
        for aid, expected in ((a_gpu, 0.91), (a_cpu, 0.65), (a_eval, 0.65)):
            att = next(a for a in full["attempts"] if a["attempt_id"] == aid)
            assert att["state"] == "SUCCEEDED"
            assert att["measurement_validity"] == "VALID_OBSERVED"
            assert att["metrics"]["metric"] == pytest.approx(expected)


def test_v241_smaps_rollup_pss_and_5s_telemetry_cache(tmp_path: Path, monkeypatch) -> None:
    """LoopLab v2.4.1 (P1-2): fast /proc/<pid>/smaps_rollup PSS (~0.2ms, fallback rss) + 5s TTL telemetry cache."""
    import looplab.adapters.compute.local_process as lp_mod
    from looplab.adapters.compute.local_process import (
        ExecutionFence,
        ExecutionLookup,
        ExecutionRef,
        LocalProcessBackend,
    )

    def _chk(cond: bool, msg: str) -> None:
        if not cond:
            raise AssertionError(msg)

    # 1. Verify local_process.py no longer calls slow memory_full_info()
    lp_src = Path(lp_mod.__file__).read_text(encoding="utf-8")
    _chk("memory_full_info" not in lp_src, "Slow memory_full_info() must be removed in v2.4.1")
    _chk("smaps_rollup" in lp_src, "Expected /proc/<pid>/smaps_rollup reader in local_process.py")

    # 2. Direct /proc/self/smaps_rollup readback & latency check
    t0 = time.monotonic()
    self_pss = LocalProcessBackend._read_proc_pss_bytes(os.getpid())
    dt_ms = (time.monotonic() - t0) * 1000.0
    if Path(f"/proc/{os.getpid()}/smaps_rollup").is_file():
        _chk(self_pss is not None and self_pss > 0, f"Expected positive PSS bytes from smaps_rollup, got {self_pss}")
        _chk(dt_ms < 200.0, f"smaps_rollup unexpectedly slow: {dt_ms:.2f} ms")
    # Missing PID must cleanly return None (triggers rss fallback)
    _chk(LocalProcessBackend._read_proc_pss_bytes(999999999) is None, "Nonexistent PID must return None")

    # 3. Verify 5s TTL cache avoids repeated /proc scans and respects expiry + fallback to rss
    runner = LocalProcessBackend(tmp_path / "custody", telemetry_cache_ttl_s=5.0)
    _chk(runner._telemetry_cache_ttl_s == 5.0, "Default TTL must be 5.0s")

    scan_calls = {"n": 0}
    inv_key = "inv-v241-test"
    fence = ExecutionFence("inc-1", 1)
    lookup = ExecutionLookup(inv_key, fence, ExecutionRef(inv_key, "local", runner._boot))

    # Create minimal custody files pointing to current process
    import psutil
    me = psutil.Process(os.getpid())
    started = me.create_time()
    with runner._custody.locked(inv_key) as rec_path:
        lp_mod._write(rec_path, {"pid": os.getpid(), "started": started, "boot_id": runner._boot, "fence": {"store_incarnation_id": "inc-1", "execution_fence": 1}})
        lp_mod._write(rec_path.with_suffix(".running"), {"monotonic": time.monotonic() - 2.0})

    orig_members = LocalProcessBackend._members

    def _counting_members(path, record, *, scan_env=False):
        scan_calls["n"] += 1
        return {os.getpid(): started}

    monkeypatch.setattr(LocalProcessBackend, "_members", staticmethod(_counting_members))
    monkeypatch.setattr(runner, "_checked", lambda path, lk: lp_mod._read(rec_path))

    # First call scans once; second call within 5s hits cache!
    s1 = runner.telemetry(lookup)
    s2 = runner.telemetry(lookup)
    _chk(s1 is not None and s1.process_count == 1 and s1.rss_bytes > 0, f"Bad telemetry sample: {s1}")
    _chk(s2 == s1, f"Expected cached sample equality: {s2} vs {s1}")
    _chk(scan_calls["n"] == 1, f"Expected 1 scan due to 5s TTL cache, got {scan_calls['n']}")

    # Expire cache + force smaps_rollup -> None to prove clean fallback to memory_info().rss
    cache_key = (inv_key, fence, lookup.native_ref)
    _chk(cache_key in runner._telemetry_cache, "Expected tuple cache key (invocation_key, fence, native_ref)")
    runner._telemetry_cache[cache_key] = (time.monotonic() - 10.0, s1)
    monkeypatch.setattr(LocalProcessBackend, "_read_proc_pss_bytes", staticmethod(lambda pid: None))
    s3 = runner.telemetry(lookup)
    _chk(s3 is not None and s3.rss_bytes > 0, f"Fallback to rss failed: {s3}")
    _chk(scan_calls["n"] == 2, f"Expected fresh scan after TTL expiry, got {scan_calls['n']}")
    runner._evict_telemetry_cache(inv_key)
    _chk(cache_key not in runner._telemetry_cache, "Expected _evict_telemetry_cache to remove key")
    monkeypatch.setattr(LocalProcessBackend, "_members", orig_members)
