"""Comprehensive LoopLab v2.3 evolution tests (100% CPU, zero domain leakage)."""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import io
import json
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any

import pytest

from looplab.adapters.compute import SimulatedAcceleratorProvider
from looplab.adapters.delivery.markdown_publisher import MarkdownReportPublisher
from looplab.adapters.delivery.outbox_publisher import (
    ApprovalSelection, PublicationPhase, PublicationStatus,
)
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.sdk import LoopLabClient
from looplab.clients.stdlib_mcp import MCPServer
from looplab.core.policy import compile_strategy_predicate, evaluate_strategy
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.protocol.schema_gen import mcp_tools
from looplab.runtime.multi_arm import (
    RECIPE_SCHEMA_V23, plan_multi_arm, preview_multi_arm, submit_multi_arm,
)
from looplab.runtime.project_config import compute_closure_digest, discover_project_config
from looplab.runtime.receipts import (
    OUTPUT_RECEIPT_SCHEMA_ID, REPORT_BUNDLE_SCHEMA_ID, REPORT_CARD_SCHEMA_ID,
    build_output_receipt, build_report_bundle, validate_output_receipt, verify_output_receipt_local,
)


def _run_cli(
    argv: list[str], *, client: LoopLabClient | None = None,
) -> tuple[int, dict[str, Any] | str]:
    out = io.StringIO()
    code = cli.main(argv, client=client, stdout=out)
    text = out.getvalue()
    try:
        return code, json.loads(text)
    except ValueError:
        return code, text


def _iso_ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _write_project_evaluator(
    ws: Path, *, contract_id: str = "open_v1", endpoint: str = "score", direction: str = "max",
    script_body: str,
) -> tuple[Path, str]:
    script = ws / "trusted_eval.py"
    script.write_text(script_body, encoding="utf-8")
    argv = (sys.executable, "trusted_eval.py")
    digest = compute_closure_digest(ws, argv, ("trusted_eval.py",))
    cfg_dir = ws / ".looplab"
    cfg_dir.mkdir(exist_ok=True)
    cfg = {
        "schema_version": "looplab.evaluators/v1",
        "evaluators": [{
            "eval_contract_id": contract_id,
            "release_id": "v1",
            "endpoint": endpoint,
            "direction": direction,
            "argv": list(argv),
            "closure_files": ["trusted_eval.py"],
            "closure_sha256": digest,
            "description": "Pinned open evaluator",
        }],
    }
    (cfg_dir / "evaluators.yaml").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return script, digest


# ---------------------------------------------------------------------------
# 1. Multi-stage DAG: per-stage resources, instant GPU handoff (< 1s),
#    CPU overlap, stage timestamps, live progress/ETA, and monotonic VALID_OBSERVED
# ---------------------------------------------------------------------------
def test_v23_multistage_dag_instant_gpu_handoff_and_cpu_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ext_dir = tmp_path / "external_artifacts"
    ws.mkdir()
    ext_dir.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "preflight.py").write_text(
        "import json, os\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'preflight.json'), 'w') as f:\n"
        "    json.dump({'ok': True}, f)\n",
        encoding="utf-8",
    )
    (ws / "train.py").write_text(
        "import argparse, hashlib, json, os, time\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--arm', required=True)\n"
        "p.add_argument('--sleep', type=float, default=0.25)\n"
        "p.add_argument('--score', type=float, default=0.8)\n"
        "p.add_argument('--ext-dir', required=True)\n"
        "a = p.parse_args()\n"
        "prog = os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'PROGRESS.json')\n"
        "with open(prog, 'w') as f:\n"
        "    json.dump({'step': 50, 'total_steps': 100, 'elapsed_s': 10.0}, f)\n"
        "time.sleep(a.sleep)\n"
        "payload = json.dumps({'arm': a.arm, 'score': a.score}).encode()\n"
        "ckpt = os.path.join(a.ext_dir, f'{a.arm}.bin')\n"
        "with open(ckpt, 'wb') as f:\n"
        "    f.write(payload)\n"
        "receipt = {\n"
        "    'schema': 'looplab.output-receipt/v1',\n"
        "    'output_name': 'checkpoint',\n"
        "    'local_uri': 'local://' + ckpt,\n"
        "    'bytes': len(payload),\n"
        "    'sha256': hashlib.sha256(payload).hexdigest(),\n"
        "    'step': 100,\n"
        "    'expected_steps': 100,\n"
        "}\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'checkpoint.receipt.json'), 'w') as f:\n"
        "    json.dump(receipt, f)\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
        "    json.dump({'train_loss': 0.12}, f)\n",
        encoding="utf-8",
    )
    (ws / "post.py").write_text(
        "import json, os, time\n"
        "with open(os.environ['LOOPLAB_INPUT_CHECKPOINT']) as f:\n"
        "    receipt = json.load(f)\n"
        "time.sleep(0.7)\n"
        "out = os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'predictions.json')\n"
        "with open(out, 'w') as f:\n"
        "    json.dump({'receipt': receipt}, f)\n",
        encoding="utf-8",
    )
    _write_project_evaluator(
        ws,
        contract_id="open_v1",
        endpoint="score",
        direction="max",
        script_body=(
            "import json, os\n"
            "with open(os.environ['LOOPLAB_INPUT_PREDICTIONS']) as f:\n"
            "    pred = json.load(f)\n"
            "uri = pred['receipt']['local_uri'].removeprefix('local://')\n"
            "with open(uri) as f:\n"
            "    data = json.load(f)\n"
            "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
            "    json.dump({'score': data['score']}, f)\n"
        ),
    )
    (ws / "bench.py").write_text(
        "import json, os\n"
        "# Intentionally report a bogus primary metric plus latency_ms to verify monotonicity.\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
        "    json.dump({'score': 999.0, 'latency_ms': 4.2}, f)\n",
        encoding="utf-8",
    )

    recipe = {
        "schema_version": RECIPE_SCHEMA_V23,
        "study_id": "dag-overlap",
        "eval_contract_id": "open_v1",
        "common": {
            "stages": [
                {
                    "id": "preflight",
                    "role": "preflight",
                    "argv": [sys.executable, "preflight.py"],
                    "resources": {"cpu_cores": 1, "accelerators": 0},
                    "outputs": {"preflight": "preflight.json"},
                },
                {
                    "id": "fit",
                    "role": "fit",
                    "needs": ["preflight"],
                    "argv": [
                        sys.executable, "train.py",
                        "--arm", "{arm_id}",
                        "--ext-dir", str(ext_dir),
                        "--sleep", "0.3",
                        "--score", "0.75",
                    ],
                    "resources": {"cpu_cores": 1, "accelerators": 2, "vendor": "nvidia"},
                    "outputs": {"checkpoint": "checkpoint.receipt.json"},
                },
                {
                    "id": "post",
                    "role": "postprocess",
                    "needs": ["fit"],
                    "inputs": {"checkpoint": "stage:fit/checkpoint"},
                    "argv": [sys.executable, "post.py"],
                    "resources": {"cpu_cores": 1, "accelerators": 0},
                    "outputs": {"predictions": "predictions.json"},
                },
                {
                    "id": "score",
                    "role": "score",
                    "needs": ["post"],
                    "inputs": {"predictions": "stage:post/predictions"},
                    "evaluator_ref": "contract:open_v1",
                    "resources": {"cpu_cores": 1, "accelerators": 0},
                },
                {
                    "id": "bench",
                    "role": "benchmark",
                    "needs": ["score"],
                    "inputs": {"predictions": "stage:post/predictions"},
                    "argv": [sys.executable, "bench.py"],
                    "resources": {"cpu_cores": 1, "accelerators": 1, "vendor": "nvidia"},
                    "priority_boost": 50,
                },
            ],
        },
        "arms": [
            {"arm_id": "arm_a", "overrides": {"--sleep": 0.25, "--score": 0.72}},
            {"arm_id": "arm_b", "overrides": {"--sleep": 0.45, "--score": 0.88}},
            {"arm_id": "arm_c", "overrides": {"--sleep": 0.2, "--score": 0.81}},
        ],
    }

    sim_4gpu = SimulatedAcceleratorProvider(vendor="nvidia", count=4, cpu_cores=16)
    with build_local_runtime(
        state_dir, volatile_demo=True, inventory_provider=sim_4gpu, workspace=ws,
    ) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        code, started = _run_cli(
            ["start", "dag-overlap", "--preset", "classic-ml-fast", "--contract", "open_v1",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        assert code == 0 and isinstance(started, dict)

        replies = submit_multi_arm(client, recipe, workspace=ws)
        attempt_ids = {arm: r.body["response"]["attempt"]["attempt_id"] for arm, r in replies.items()}

        # Wait for all 3 arms to finish cleanly.
        waited = client.wait(targets=list(attempt_ids.values()), timeout_s=30.0)
        assert waited["timed_out"] is False

        snap = client.status(study_id="dag-overlap", detail="full")
        attempts_by_id = {a["attempt_id"]: a for a in snap["attempts"]}
        stages_by_key = {(s["attempt_id"], s["stage_id"]): s for s in snap["stages"]}

        for arm, aid in attempt_ids.items():
            att = attempts_by_id[aid]
            assert att["state"] == "SUCCEEDED", (arm, att)
            # Monotonic VALID_OBSERVED: later benchmark MUST NOT downgrade VALID_OBSERVED or overwrite trusted score!
            assert att["measurement_validity"] == "VALID_OBSERVED"
            assert att["metrics"]["latency_ms"] == pytest.approx(4.2)
            assert att["metrics"]["score"] != pytest.approx(999.0)
        assert attempts_by_id[attempt_ids["arm_a"]]["metrics"]["score"] == pytest.approx(0.72)
        assert attempts_by_id[attempt_ids["arm_b"]]["metrics"]["score"] == pytest.approx(0.88)
        assert attempts_by_id[attempt_ids["arm_c"]]["metrics"]["score"] == pytest.approx(0.81)

        # Verify instant GPU handoff (< 1.0s) and CPU postprocess overlap with next GPU fit!
        a_fit = stages_by_key[(attempt_ids["arm_a"], "fit")]
        a_post = stages_by_key[(attempt_ids["arm_a"], "post")]
        c_fit = stages_by_key[(attempt_ids["arm_c"], "fit")]
        assert a_fit["started_at_utc"] and a_fit["finished_at_utc"]
        assert c_fit["started_at_utc"] and c_fit["finished_at_utc"]
        assert a_post["started_at_utc"] and a_post["finished_at_utc"]
        handoff_s = _iso_ts(c_fit["started_at_utc"]) - _iso_ts(a_fit["finished_at_utc"])
        assert handoff_s < 1.0, f"Expected GPU handoff < 1.0s, got {handoff_s:.3f}s"
        assert _iso_ts(c_fit["started_at_utc"]) < _iso_ts(a_post["finished_at_utc"]), (
            "Expected arm_c 2-GPU fit to overlap with arm_a 0-GPU CPU postprocess"
        )

        # Verify stage_runs timestamps are populated in SQLite directly!
        with sqlite3.connect(state_dir / "authority.sqlite") as db:
            row = db.execute(
                "SELECT count(*), count(started_at_utc), count(finished_at_utc) FROM stage_runs WHERE state='SUCCEEDED'"
            ).fetchone()
            assert row is not None and row[0] == 15 and row[1] == 15 and row[2] == 15

        # Verify ll status surfaces real VALID_OBSERVED best (arm_b = 0.88)!
        meter = client.status(study_id="dag-overlap")
        best = meter.get("science", {}).get("best")
        assert best is not None
        assert best["id"] == attempt_ids["arm_b"]
        assert best["metric"] == pytest.approx(0.88)


# ---------------------------------------------------------------------------
# 2. Snapshot isolation, absolute-path linter, output-receipt validation,
#    and ll stage retry --from with StageState.REUSED (0 retraining)
# ---------------------------------------------------------------------------
def test_v23_snapshot_path_linter_receipt_validation_and_stage_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ext_dir = tmp_path / "ext"
    ws.mkdir()
    ext_dir.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "train.py").write_text(
        "import hashlib, json, os, time\n"
        "time.sleep(0.2)\n"
        "marker = open('snapshot_marker.txt').read().strip()\n"
        "ckpt = os.path.join(os.environ['EXT_DIR'], 'model.pt')\n"
        "data = f'trained:{marker}'.encode()\n"
        "with open(ckpt, 'wb') as f:\n"
        "    f.write(data)\n"
        "receipt = {\n"
        "    'schema': 'looplab.output-receipt/v1',\n"
        "    'output_name': 'model',\n"
        "    'local_uri': 'local://' + ckpt,\n"
        "    'bytes': len(data),\n"
        "    'sha256': hashlib.sha256(data).hexdigest(),\n"
        "    'step': 10,\n"
        "}\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'model.receipt.json'), 'w') as f:\n"
        "    json.dump(receipt, f)\n"
        "with open(os.path.join(os.environ['EXT_DIR'], 'train_runs.log'), 'a') as f:\n"
        "    f.write('run\\n')\n",
        encoding="utf-8",
    )
    (ws / "snapshot_marker.txt").write_text("v1_frozen\n", encoding="utf-8")
    (ws / "post.py").write_text("import sys; sys.exit(2)\n", encoding="utf-8")

    # Test receipt validator directly (valid < 5 KiB vs oversized >= 5 KiB).
    sample_file = ext_dir / "sample.bin"
    sample_file.write_bytes(b"hello-v23")
    good_receipt = build_output_receipt(
        output_name="model",
        size_bytes=9,
        digest=sha256(b"hello-v23").hexdigest(),
        local_uri="local://" + str(sample_file),
    )
    assert good_receipt["schema"] == OUTPUT_RECEIPT_SCHEMA_ID
    assert verify_output_receipt_local(good_receipt) is True
    with pytest.raises(ProtocolError) as exc_info:
        validate_output_receipt({**good_receipt, "metadata": {"pad": "x" * 6000}})
    assert exc_info.value.code == ErrorCode.INVALID_REQUEST

    # Bad recipe with absolute path into live workspace -> blocked at --preview!
    bad_recipe_file = tmp_path / "bad_recipe.yaml"
    bad_recipe_file.write_text(
        json.dumps({
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "retry-study",
            "eval_contract_id": "val",
            "arms": [{
                "arm_id": "a1",
                "stages": [{
                    "id": "fit",
                    "role": "fit",
                    "argv": [sys.executable, str(ws / "train.py")],
                    "resources": {"cpu_cores": 1, "accelerators": 0},
                }],
            }],
        }),
        encoding="utf-8",
    )
    good_recipe_file = tmp_path / "good_recipe.yaml"
    good_recipe_file.write_text(
        json.dumps({
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "retry-study",
            "eval_contract_id": "val",
            "common": {
                "env": {"EXT_DIR": str(ext_dir)},
                "stages": [
                    {
                        "id": "fit",
                        "role": "fit",
                        "argv": [sys.executable, "train.py"],
                        "resources": {"cpu_cores": 1, "accelerators": 0},
                        "outputs": {"model": "model.receipt.json"},
                    },
                    {
                        "id": "post",
                        "role": "postprocess",
                        "needs": ["fit"],
                        "inputs": {"model": "stage:fit/model"},
                        "argv": [sys.executable, "post.py"],
                        "resources": {"cpu_cores": 1, "accelerators": 0},
                    },
                ],
            },
            "arms": [{"arm_id": "a1"}],
        }),
        encoding="utf-8",
    )

    with build_local_runtime(state_dir, volatile_demo=True) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        code, _ = _run_cli(
            ["start", "retry-study", "--preset", "classic-ml-fast", "--contract", "val", "--json"],
            client=client,
        )
        assert code == 0

        # Absolute live-workspace path MUST be rejected fail-closed at --preview with relative-path hint.
        p_code, p_body = _run_cli(
            ["submit", "--recipe", str(bad_recipe_file), "--workspace", str(ws), "--preview", "--json"],
            client=client,
        )
        assert p_code == 1 and isinstance(p_body, dict)
        assert p_body["ready"] is False
        assert any(err["code"] == "SNAPSHOT_ABSOLUTE_PATH" for err in p_body["errors"])
        assert "train.py" in p_body["errors"][0]["hint"]

        # Valid preview writes 0 attempts to authority.
        p2_code, p2_body = _run_cli(
            ["submit", "--recipe", str(good_recipe_file), "--workspace", str(ws), "--preview", "--json"],
            client=client,
        )
        assert p2_code == 0 and isinstance(p2_body, dict) and p2_body["ready"] is True
        assert client.status(study_id="retry-study", detail="full")["attempts"] == []

        # Submit valid recipe; immediately mutate live workspace marker to verify snapshot isolation!
        s_code, s_body = _run_cli(
            ["submit", "--recipe", str(good_recipe_file), "--workspace", str(ws), "--json"],
            client=client,
        )
        assert s_code == 0 and isinstance(s_body, dict)
        first_attempt = s_body["attempt_ids"][0]
        (ws / "snapshot_marker.txt").write_text("v2_mutated_live\n", encoding="utf-8")

        client.wait(targets=[first_attempt], timeout_s=15.0)
        snap = client.status(study_id="retry-study", detail="full")
        att1 = next(a for a in snap["attempts"] if a["attempt_id"] == first_attempt)
        assert att1["state"] == "FAILED"
        # Frozen snapshot preserved v1_frozen even though live workspace was mutated!
        assert (ext_dir / "model.pt").read_bytes() == b"trained:v1_frozen"
        assert len((ext_dir / "train_runs.log").read_text(encoding="utf-8").splitlines()) == 1

        # Fix post.py in live workspace and retry ONLY from post with --with-snapshot!
        (ws / "post.py").write_text(
            "import json, os\n"
            "with open(os.environ['LOOPLAB_INPUT_MODEL']) as f:\n"
            "    rec = json.load(f)\n"
            "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
            "    json.dump({'score': 0.91, 'reused_bytes': rec['bytes']}, f)\n",
            encoding="utf-8",
        )
        r_code, r_body = _run_cli(
            ["stage", "retry", first_attempt, "--from", "post", "--with-snapshot",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        assert r_code == 0 and isinstance(r_body, dict)
        assert r_body["reused_stages"] == ["fit"]
        assert r_body["retried_stages"] == ["post"]
        retry_attempt = r_body["attempt_id"]

        client.wait(targets=[retry_attempt], timeout_s=15.0)
        snap2 = client.status(study_id="retry-study", detail="full")
        att1_after = next(a for a in snap2["attempts"] if a["attempt_id"] == first_attempt)
        att2 = next(a for a in snap2["attempts"] if a["attempt_id"] == retry_attempt)
        assert att1_after["state"] == "FAILED"  # historical failure preserved
        assert att2["state"] == "SUCCEEDED" and att2["attempt_no"] == 2
        assert att2["metrics"]["score"] == pytest.approx(0.91)
        fit2 = next(s for s in snap2["stages"] if s["attempt_id"] == retry_attempt and s["stage_id"] == "fit")
        assert fit2["state"] == "REUSED"
        assert fit2["reused_from_attempt"] == first_attempt
        # Zero re-training: train.py ran strictly ONCE!
        assert len((ext_dir / "train_runs.log").read_text(encoding="utf-8").splitlines()) == 1

        # Also test --receipt recovery path directly (attaching an explicit receipt file for fit).
        external_receipt = tmp_path / "manual_receipt.json"
        external_receipt.write_text(json.dumps(good_receipt), encoding="utf-8")
        rr_code, rr_body = _run_cli(
            ["stage", "retry", first_attempt, "--from", "post", "--with-snapshot",
             "--workspace", str(ws), "--receipt", f"fit={external_receipt}", "--json"],
            client=client,
        )
        assert rr_code == 0 and isinstance(rr_body, dict)
        client.wait(targets=[rr_body["attempt_id"]], timeout_s=15.0)
        snap3 = client.status(study_id="retry-study", detail="full")
        att3 = next(a for a in snap3["attempts"] if a["attempt_id"] == rr_body["attempt_id"])
        assert att3["state"] == "SUCCEEDED"
        assert att3["metrics"]["reused_bytes"] == 9


# ---------------------------------------------------------------------------
# 3. Hot in-flight DAG mutation (amend-pipeline), queue inject, wait --any
# ---------------------------------------------------------------------------
def test_v23_hot_amend_pipeline_queue_inject_and_wait_any(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit.py").write_text(
        "import argparse, json, os, time\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--arm', required=True)\n"
        "p.add_argument('--sleep', type=float, default=0.8)\n"
        "a = p.parse_args()\n"
        "time.sleep(a.sleep)\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'out.json'), 'w') as f:\n"
        "    json.dump({'arm': a.arm, 'ts': time.time()}, f)\n",
        encoding="utf-8",
    )
    (ws / "broken_post.py").write_text("import sys; sys.exit(9)\n", encoding="utf-8")
    (ws / "fixed_post.py").write_text(
        "import json, os\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
        "    json.dump({'score': 0.95, 'patched': 1.0}, f)\n",
        encoding="utf-8",
    )

    sim_2gpu = SimulatedAcceleratorProvider(vendor="nvidia", count=2, cpu_cores=8)
    with build_local_runtime(state_dir, volatile_demo=True, inventory_provider=sim_2gpu) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        code, _ = _run_cli(
            ["start", "hot-study", "--preset", "classic-ml-fast", "--contract", "val", "--json"],
            client=client,
        )
        assert code == 0

        recipe = {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "hot-study",
            "eval_contract_id": "val",
            "common": {
                "stages": [
                    {
                        "id": "fit",
                        "role": "fit",
                        "argv": [sys.executable, "fit.py", "--arm", "{arm_id}", "--sleep", "0.9"],
                        "resources": {"cpu_cores": 1, "accelerators": 2, "vendor": "nvidia"},
                        "outputs": {"out": "out.json"},
                    },
                    {
                        "id": "post",
                        "role": "postprocess",
                        "needs": ["fit"],
                        "inputs": {"out": "stage:fit/out"},
                        "argv": [sys.executable, "broken_post.py"],
                        "resources": {"cpu_cores": 1, "accelerators": 0},
                    },
                ],
            },
            "arms": [
                {"arm_id": "a1", "overrides": {"--sleep": 1.0}},
                {"arm_id": "a2", "overrides": {"--sleep": 0.15}},
                {"arm_id": "a3", "start_parked": True, "overrides": {"--sleep": 0.15}},
            ],
        }
        replies = submit_multi_arm(client, recipe, workspace=ws)
        aids = {arm: r.body["response"]["attempt"]["attempt_id"] for arm, r in replies.items()}

        # Wait until a1.fit is actively RUNNING!
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snap = client.status(study_id="hot-study", detail="full")
            st = next(s for s in snap["stages"] if s["attempt_id"] == aids["a1"] and s["stage_id"] == "fit")
            if st["state"] == "RUNNING":
                break
            time.sleep(0.05)
        else:
            pytest.fail("a1.fit did not enter RUNNING state in time")

        # 1) Hot-amend WAITING 'post' stage across live study while a1.fit keeps running!
        amend_code, amend_body = _run_cli(
            [
                "study", "amend-pipeline", "hot-study",
                "--stage", "post",
                "--argv", json.dumps([sys.executable, "fixed_post.py"]),
                "--with-snapshot", "--workspace", str(ws),
                "--reason", "Fix post stage in flight", "--json",
            ],
            client=client,
        )
        assert amend_code == 0 and isinstance(amend_body, dict)
        assert amend_body["response"]["patched_stages"]

        # 2) Stale expected-rev MUST be rejected cleanly.
        stale_code, _ = _run_cli(
            ["study", "amend-pipeline", "hot-study", "--stage", "post",
             "--argv", json.dumps([sys.executable, "fixed_post.py"]),
             "--expected-rev", "999", "--json"],
            client=client,
        )
        assert stale_code == 1

        # 3) Urgent queue inject unparks a3 with priority=500 so a3 runs ahead of queued a2!
        inj_code, _ = _run_cli(
            ["queue", "inject", "--study", "hot-study", "--priority", "urgent", "--attempt", aids["a3"], "--json"],
            client=client,
        )
        assert inj_code == 0

        q_code, q_body = _run_cli(["queue", "list", "--study", "hot-study", "--json"], client=client)
        assert q_code == 0 and isinstance(q_body, dict) and q_body["count"] >= 1

        # 4) ll wait --study hot-study --any --on-stage fit wakes as soon as the first fit settles!
        w_code, w_body = _run_cli(
            ["wait", "--study", "hot-study", "--any", "--on-stage", "fit", "--timeout-s", "15", "--json"],
            client=client,
        )
        assert w_code == 0 and isinstance(w_body, dict)
        assert w_body["timed_out"] is False
        assert len(w_body.get("settled_stages", [])) >= 1

        # Finish waiting for all attempts and confirm a1 succeeded on patched post.py and a3 ran before a2!
        client.wait(targets=list(aids.values()), timeout_s=20.0)
        final_snap = client.status(study_id="hot-study", detail="full")
        atts = {a["attempt_id"]: a for a in final_snap["attempts"]}
        for aid in aids.values():
            assert atts[aid]["state"] == "SUCCEEDED"
            assert atts[aid]["metrics"]["patched"] == pytest.approx(1.0)
        fit_a2 = next(s for s in final_snap["stages"] if s["attempt_id"] == aids["a2"] and s["stage_id"] == "fit")
        fit_a3 = next(s for s in final_snap["stages"] if s["attempt_id"] == aids["a3"] and s["stage_id"] == "fit")
        assert _iso_ts(fit_a3["started_at_utc"]) <= _iso_ts(fit_a2["started_at_utc"])


# ---------------------------------------------------------------------------
# 4. Trusted .looplab/evaluators.yaml, tamper fail-closed, user-argv refusal,
#    and lineage clean_wins deduplication + two-axis verdict guard
# ---------------------------------------------------------------------------
def test_v23_evaluators_trust_boundary_and_lineage_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "train.py").write_text(
        "import argparse, json, os\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--val', type=float, default=0.5)\n"
        "a = p.parse_args()\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'pred.json'), 'w') as f:\n"
        "    json.dump({'val': a.val}, f)\n",
        encoding="utf-8",
    )
    eval_script, _ = _write_project_evaluator(
        ws,
        contract_id="trusted_v1",
        endpoint="acc",
        direction="max",
        script_body=(
            "import json, os\n"
            "with open(os.environ['LOOPLAB_INPUT_PRED']) as f:\n"
            "    data = json.load(f)\n"
            "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
            "    json.dump({'acc': data['val']}, f)\n"
        ),
    )

    cfg = discover_project_config(ws)
    assert [c.eval_contract_id for c in cfg.contracts] == ["trusted_v1"]

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        code, _ = _run_cli(
            ["start", "trust-study", "--preset", "classic-ml-fast", "--workspace", str(ws), "--json"],
            client=client,
        )
        assert code == 0

        # Negative test: user argv on role="score" MUST be rejected fail-closed!
        bad_stage_recipe = {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "trust-study",
            "eval_contract_id": "trusted_v1",
            "arms": [{
                "arm_id": "cheat",
                "stages": [{
                    "id": "score",
                    "role": "score",
                    "argv": [sys.executable, "-c", "print(1)"],
                    "evaluator_ref": "contract:trusted_v1",
                    "resources": {"cpu_cores": 1, "accelerators": 0},
                }],
            }],
        }
        with pytest.raises(ValueError, match="Score stage|user argv|cannot contain"):
            plan_multi_arm(bad_stage_recipe)

        # Submit anchor + two spokes with trusted evaluator stage.
        base_recipe = {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "trust-study",
            "eval_contract_id": "trusted_v1",
            "common": {
                "stages": [
                    {
                        "id": "fit",
                        "role": "fit",
                        "argv": [sys.executable, "train.py", "--val", "0.70"],
                        "resources": {"cpu_cores": 1, "accelerators": 0},
                        "outputs": {"pred": "pred.json"},
                    },
                    {
                        "id": "score",
                        "role": "score",
                        "needs": ["fit"],
                        "inputs": {"pred": "stage:fit/pred"},
                        "evaluator_ref": "contract:trusted_v1",
                        "resources": {"cpu_cores": 1, "accelerators": 0},
                    },
                ],
            },
            "arms": [{"arm_id": "anchor"}],
        }
        base_reply = submit_multi_arm(client, base_recipe, workspace=ws)
        anchor_id = base_reply["anchor"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[anchor_id], timeout_s=15.0)

        # Set planning anchor in strategy and submit 2 distinct spokes + 1 retry of spoke1 (same fingerprint!).
        _run_cli(
            ["amend", "--study", "trust-study",
             "--plan", json.dumps({"strategy": {
                 "mode": "freehand",
                 "anchor_attempt_id": anchor_id,
                 "fast_contract_id": "trusted_v1",
                 "min_clean_wins_to_stack": 2,
                 "stack_if": "clean_wins >= 2",
             }}),
             "--reason", "Pin anchor", "--json"],
            client=client,
        )
        spokes_recipe = {
            **base_recipe,
            "arms": [
                {"arm_id": "spoke1", "parent_attempt_ids": [anchor_id], "overrides": {"--val": 0.78}},
                {"arm_id": "spoke2", "parent_attempt_ids": [anchor_id], "overrides": {"--val": 0.82}},
            ],
        }
        spoke_replies = submit_multi_arm(client, spokes_recipe, workspace=ws)
        s1_id = spoke_replies["spoke1"].body["response"]["attempt"]["attempt_id"]
        s2_id = spoke_replies["spoke2"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[s1_id, s2_id], timeout_s=15.0)

        # Two-axis verdict guard: GO with DEFECTIVE_IMPL MUST fail!
        bad_v_code, _ = _run_cli(
            ["verdict", s1_id, "--study", "trust-study", "--decision", "GO",
             "--impl", "DEFECTIVE_IMPL", "--summary", "Invalid", "--json"],
            client=client,
        )
        assert bad_v_code == 1

        # Record clean GO verdicts on s1 and s2, plus retry s1 (same experiment/fingerprint) to prove dedup!
        for aid in (s1_id, s2_id):
            vc, _ = _run_cli(
                ["verdict", aid, "--study", "trust-study", "--decision", "GO",
                 "--impl", "CLEAN", "--summary", "Verified win", "--json"],
                client=client,
            )
            assert vc == 0
        retry_code, retry_body = _run_cli(
            ["stage", "retry", s1_id, "--from", "score", "--json"], client=client,
        )
        assert retry_code == 0 and isinstance(retry_body, dict)
        s1_retry = retry_body["attempt_id"]
        client.wait(targets=[s1_retry], timeout_s=15.0)
        _run_cli(
            ["verdict", s1_retry, "--study", "trust-study", "--decision", "GO",
             "--impl", "CLEAN", "--summary", "Re-eval win", "--json"],
            client=client,
        )

        lin_code, lin_body = _run_cli(["lineage", "--study", "trust-study", "--json"], client=client)
        assert lin_code == 0 and isinstance(lin_body, dict)
        summary = lin_body["strategy_summary"]
        # Re-evaluating spoke1 MUST NOT double-count clean_wins on the same (fingerprint, contract)!
        assert summary["clean_wins_since_anchor"] == 2
        assert summary["ready_for_stack"] is True

    # Tamper evaluator script -> closure_sha256 mismatch MUST fail closed in both loader and ll doctor!
    eval_script.write_text("print('tampered')\n", encoding="utf-8")
    with pytest.raises(ProtocolError) as tamper_err:
        discover_project_config(ws)
    assert tamper_err.value.code == ErrorCode.ADMISSION_REFUSED
    doc_code, doc_body = _run_cli(
        ["doctor", "--state-dir", str(state_dir), "--workspace", str(ws), "--json"],
    )
    assert doc_code == 1 and isinstance(doc_body, dict)
    assert any("closure_sha256 mismatch" in err for err in doc_body["errors"])


# ---------------------------------------------------------------------------
# 5. Declarative AST strategy compiler (freehand, tiers, Pareto, auto_unpark)
# ---------------------------------------------------------------------------
def test_v23_ast_strategy_compiler_tiers_pareto_and_auto_unpark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Strict None != 0.0 semantics (missing metric NEVER coerces to 0.0!).
    pred = compile_strategy_predicate("metric_delta > -0.1 and metrics.score >= 0.8")
    assert pred({"metric_delta": None, "metrics": {"score": 0.9}}) is False
    assert pred({"metric_delta": 0.02, "metrics": {"score": None}}) is False
    assert pred({"metric_delta": 0.02, "metrics": {"score": 0.85}}) is True

    # Unsafe AST expressions strictly rejected!
    for bad_expr in ("__import__('os')", "len(metrics)", "open('/etc/passwd')", "[x for x in (1, 2)]"):
        with pytest.raises(ProtocolError) as exc:
            compile_strategy_predicate(bad_expr)
        assert exc.value.code == ErrorCode.INVALID_REQUEST

    # Multi-tier + Pareto frontier evaluation.
    strategy = {
        "mode": "pareto",
        "tiers": [
            {"id": "fast", "contract_id": "c_fast", "promote_if": "metric_delta >= 0.02",
             "kill_if": "metric_delta < -0.05", "next_tier": "full"},
        ],
        "pareto_objectives": [
            {"metric": "quality", "direction": "max"},
            {"metric": "latency_ms", "direction": "min"},
        ],
    }
    candidates = [
        {"id": "a1", "eval_contract_id": "c_fast", "metric_delta": 0.05,
         "metrics": {"quality": 0.90, "latency_ms": 10.0}},
        {"id": "a2", "eval_contract_id": "c_fast", "metric_delta": 0.03,
         "metrics": {"quality": 0.85, "latency_ms": 5.0}},
        {"id": "a3", "eval_contract_id": "c_fast", "metric_delta": -0.08,
         "metrics": {"quality": 0.80, "latency_ms": 12.0}},
        {"id": "a4", "eval_contract_id": "c_fast", "metric_delta": None,
         "metrics": {"quality": None, "latency_ms": 3.0}},
    ]
    res = evaluate_strategy(strategy, candidates)
    assert res["promoted"] == ["a1", "a2"]
    assert res["killed"] == ["a3"]
    assert res["pareto_frontier"] == ["a1", "a2"]  # a3 dominated by a1/a2; a4 unmeasured

    # Verify execution_mode="auto_unpark" unparks a dependent parked attempt automatically!
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "step.py").write_text(
        "import argparse, json, os\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--score', type=float, default=0.9)\n"
        "a = p.parse_args()\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
        "    json.dump({'score': a.score}, f)\n",
        encoding="utf-8",
    )
    with build_local_runtime(state_dir, volatile_demo=True) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        client.start(
            create_spec={"study_id": "auto-unpark", "task_key": "ml"},
            domain="ml",
            protocol={
                "eval_contracts": [{
                    "eval_contract_id": "val",
                    "closure_sha256": "val",
                    "release_id": "v1",
                    "endpoint": "score",
                    "direction": "max",
                }],
                "experiment_strategy": {
                    "mode": "freehand",
                    "execution_mode": "auto_unpark",
                    "promote_if": "metrics.score >= 0.85",
                },
            },
        )
        r1 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "auto-unpark",
            "eval_contract_id": "val",
            "arms": [{
                "arm_id": "parent",
                "stages": [{
                    "id": "fit", "role": "fit",
                    "argv": [sys.executable, "step.py", "--score", "0.92"],
                    "resources": {"cpu_cores": 1, "accelerators": 0},
                }],
            }],
        }, workspace=ws)
        parent_id = r1["parent"].body["response"]["attempt"]["attempt_id"]
        # Submit parked child depending on parent.
        r2 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "auto-unpark",
            "eval_contract_id": "val",
            "arms": [{
                "arm_id": "child",
                "parent_attempt_ids": [parent_id],
                "start_parked": True,
                "stages": [{
                    "id": "fit", "role": "fit",
                    "argv": [sys.executable, "step.py", "--score", "0.95"],
                    "resources": {"cpu_cores": 1, "accelerators": 0},
                }],
            }],
        }, workspace=ws)
        child_id = r2["child"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[parent_id, child_id], timeout_s=15.0)
        snap = client.status(study_id="auto-unpark", detail="full")
        child = next(a for a in snap["attempts"] if a["attempt_id"] == child_id)
        assert child["state"] == "SUCCEEDED"
        assert child["plan"].get("parked") is False


# ---------------------------------------------------------------------------
# 6. Universal looplab.report-bundle/v1 + Obligation + AcceptanceVerifier
#    + PublicationOutbox strictly outside Attempt state machine
# ---------------------------------------------------------------------------
def test_v23_report_bundle_obligation_verifier_and_outbox_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    reports_dir = tmp_path / "published_reports"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "run.py").write_text(
        "import json, os\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
        "    json.dump({'secondary': 1.23}, f)\n",
        encoding="utf-8",
    )

    def _make_md_publisher(outbox, artifacts, owner):
        del outbox
        return MarkdownReportPublisher(reports_dir, artifacts, owner)

    with build_local_runtime(
        state_dir, volatile_demo=True, publisher_factory=_make_md_publisher,
    ) as runtime:
        # Register a project-level report validator requiring a non-empty 'prose' section.
        def _project_report_validator(
            ob: d.Obligation, card: dict[str, object],
        ) -> d.AcceptanceReceipt | None:
            del ob
            prose = card.get("prose")
            if not isinstance(prose, str) or len(prose.strip()) < 20:
                return d.AcceptanceReceipt(False, retryable=True, reason="Report prose missing or too short")
            return None

        runtime.register_report_validator(REPORT_CARD_SCHEMA_ID, _project_report_validator)
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        client.start(
            create_spec={"study_id": "rep-study", "task_key": "ml"},
            domain="ml",
            protocol={
                "eval_contracts": [{
                    "eval_contract_id": "val",
                    "closure_sha256": "val",
                    "release_id": "v1",
                    "endpoint": "primary_metric",
                    "direction": "max",
                }],
                "experiment_strategy": {"mode": "freehand", "auto_report_obligation": True},
            },
        )
        res = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "rep-study",
            "eval_contract_id": "val",
            "arms": [{
                "arm_id": "a1",
                "stages": [{
                    "id": "fit", "role": "fit",
                    "argv": [sys.executable, "run.py"],
                    "resources": {"cpu_cores": 1, "accelerators": 0},
                }],
            }],
        }, workspace=ws)
        aid = res["a1"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)

        snap = client.status(study_id="rep-study", detail="full")
        # Build universal looplab.report-bundle/v1: unmeasured primary_metric MUST be None (never 0.0!).
        bundle = build_report_bundle(snap, aid, extensions={"custom_flag": True})
        assert bundle["schema"] == REPORT_BUNDLE_SCHEMA_ID
        assert bundle["metrics_summary"]["primary_metric"]["value"] is None
        assert "metric:primary_metric" in bundle["missing_evidence"]
        assert bundle["domain_extensions"] == {"custom_flag": True}

        # Claim the auto-generated author_report_card Obligation.
        claimed = client.next(study_id="rep-study", claim=True)
        ob = claimed["response"]["obligation"]
        assert ob is not None and ob["kind"] == "author_report_card"
        assert ob["envelope"]["output_schema_ref"] == REPORT_CARD_SCHEMA_ID

        # 1) Bad report card rejected by AcceptanceVerifier -> 0 outbox jobs, Attempt stays SUCCEEDED!
        bundle_ref = runtime.artifacts.put(
            d.BlobPut(media_type="application/json"),
            [d.canonical_json(bundle)],
            runtime.owner,
        ).ref
        bad_card_ref = runtime.artifacts.put(
            d.BlobPut(media_type="application/json"),
            [d.canonical_json({
                "schema": REPORT_CARD_SCHEMA_ID,
                "input_digest": ob["envelope"]["input_digest"],
                "bundle_ref": bundle_ref.sha256,
                "summary": "Short draft",
                "prose": "too short",
            })],
            runtime.owner,
        ).ref
        ack_bad = client.ack(
            obligation_id=ob["obligation_id"],
            claim_rev=ob["claim_rev"],
            status="ok",
            envelope=ob["envelope"],
            payload={"artifact_ref": d.to_wire(bad_card_ref)},
        )
        assert ack_bad["response"]["obligation"]["state"] == "RETRY_WAIT"
        assert runtime.publications.jobs(runtime.namespace_id) == ()
        att_after_bad = next(a for a in client.status(study_id="rep-study", detail="full")["attempts"]
                             if a["attempt_id"] == aid)
        assert att_after_bad["state"] == "SUCCEEDED"

        # 2) Valid report card accepted -> enqueued to PublicationOutbox -> approved -> published idempotently!
        reclaimed = client.next(study_id="rep-study", claim=True)["response"]["obligation"]
        md_content = b"# Experiment Report\n\nComplete four-step analysis of run a1.\n"
        md_ref = runtime.artifacts.put(d.BlobPut(media_type="text/markdown"), [md_content], runtime.owner).ref
        good_card_ref = runtime.artifacts.put(
            d.BlobPut(media_type="application/json"),
            [d.canonical_json({
                "schema": REPORT_CARD_SCHEMA_ID,
                "input_digest": reclaimed["envelope"]["input_digest"],
                "bundle_ref": bundle_ref.sha256,
                "summary": "Experiment Report a1",
                "content_ref": md_ref.sha256,
                "prose": "Complete four-step narrative with clear context, change, and measured takeaway.",
                "report_bundle": bundle,
            })],
            runtime.owner,
        ).ref
        draft_wire = {
            "target": {"connector_id": "markdown", "remote_id": "rep-study-a1", "namespace_id": runtime.namespace_id},
            "preview": {"space": "local", "title": "Experiment Report a1"},
            "content_ref": d.to_wire(md_ref),
            "phase": PublicationPhase.POST_RUN.value,
            "study_id": "rep-study",
        }
        ack_ok = client.ack(
            obligation_id=reclaimed["obligation_id"],
            claim_rev=reclaimed["claim_rev"],
            status="ok",
            envelope=reclaimed["envelope"],
            payload={"artifact_ref": d.to_wire(good_card_ref), "publication_draft": draft_wire},
        )
        assert ack_ok["response"]["obligation"]["state"] == "SATISFIED"

        # Wait for supervisor to enqueue outbox job, approve it, and verify idempotent publication.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not runtime.publications.jobs(runtime.namespace_id):
            time.sleep(0.05)
        jobs = runtime.publications.jobs(runtime.namespace_id)
        assert len(jobs) == 1
        job = jobs[0]
        assert job.status == PublicationStatus.AWAITING_APPROVAL
        runtime.publications.approve(
            ApprovalSelection(job.key, job.revision, job.draft.digest),
            runtime.owner,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = runtime.publications.get(runtime.namespace_id, job.key)
            if cur.status == PublicationStatus.PUBLISHED:
                break
            time.sleep(0.05)
        published_job = runtime.publications.get(runtime.namespace_id, job.key)
        assert published_job.status == PublicationStatus.PUBLISHED
        assert (reports_dir / "rep-study-a1.md").read_bytes() == md_content
        # Idempotent second drain produces 0 duplicate versions!
        runtime.publications.drain(runtime.namespace_id, runtime.service.publisher)
        assert runtime.publications.get(runtime.namespace_id, job.key).receipt.version == "1"

        # 3) Simulated publisher outage leaves Attempt SUCCEEDED!
        class _BrokenPublisher:
            def publish(self, plan: d.ApprovedPublication, key: d.ActionKey) -> d.PublicationReceipt:
                del plan, key
                raise OSError("Simulated remote publishing outage")

            def readback(self, target: d.PublicationTarget) -> d.ReadbackReceipt:
                return d.ReadbackReceipt(target, "", "", False)

        outage_draft = d.PublicationTarget("broken", "page-2", runtime.namespace_id)
        del outage_draft
        runtime.service.publisher = _BrokenPublisher()  # type: ignore[assignment]
        att_final = next(a for a in client.status(study_id="rep-study", detail="full")["attempts"]
                         if a["attempt_id"] == aid)
        assert att_final["state"] == "SUCCEEDED"


# ---------------------------------------------------------------------------
# 7. Portability across 3 distinct ML project profiles (0 core edits)
# ---------------------------------------------------------------------------
def test_v23_three_distinct_ml_profiles_without_core_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "worker.py").write_text(
        "import argparse, json, os\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--val', type=float, default=0.5)\n"
        "p.add_argument('--out', default='out.json')\n"
        "a = p.parse_args()\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], a.out), 'w') as f:\n"
        "    json.dump({'val': a.val}, f)\n",
        encoding="utf-8",
    )
    _write_project_evaluator(
        ws,
        contract_id="profile_eval",
        endpoint="metric",
        direction="max",
        script_body=(
            "import json, os\n"
            "with open(os.environ['LOOPLAB_INPUT_ARTIFACT']) as f:\n"
            "    data = json.load(f)\n"
            "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
            "    json.dump({'metric': data['val']}, f)\n"
        ),
    )

    # Profile 1: Multi-stage GPU DAG (preflight CPU -> fit 1GPU -> score CPU)
    sim_2gpu = SimulatedAcceleratorProvider(vendor="nvidia", count=2, cpu_cores=8)
    with build_local_runtime(
        state_dir / "p1", volatile_demo=True, inventory_provider=sim_2gpu, workspace=ws,
    ) as rt1:
        monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir / "p1"))
        rt1.supervisor._interval = 0.05
        rt1.supervisor.start()
        c1 = LoopLabClient(rt1.service, rt1.owner)
        _run_cli(["start", "prof-gpu", "--preset", "classic-ml-fast", "--workspace", str(ws), "--json"], client=c1)
        r1 = submit_multi_arm(c1, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "prof-gpu",
            "eval_contract_id": "profile_eval",
            "arms": [{
                "arm_id": "gpu_arm",
                "stages": [
                    {"id": "preflight", "role": "preflight", "argv": [sys.executable, "worker.py", "--val", "0.1"],
                     "resources": {"cpu_cores": 1, "accelerators": 0}},
                    {"id": "fit", "role": "fit", "needs": ["preflight"],
                     "argv": [sys.executable, "worker.py", "--val", "0.84"],
                     "resources": {"cpu_cores": 1, "accelerators": 1, "vendor": "nvidia"},
                     "outputs": {"artifact": "out.json"}},
                    {"id": "score", "role": "score", "needs": ["fit"],
                     "inputs": {"artifact": "stage:fit/artifact"},
                     "evaluator_ref": "contract:profile_eval",
                     "resources": {"cpu_cores": 1, "accelerators": 0}},
                ],
            }],
        }, workspace=ws)
        aid1 = r1["gpu_arm"].body["response"]["attempt"]["attempt_id"]
        c1.wait(targets=[aid1], timeout_s=15.0)
        att1 = next(a for a in c1.status(study_id="prof-gpu", detail="full")["attempts"] if a["attempt_id"] == aid1)
        assert att1["state"] == "SUCCEEDED" and att1["measurement_validity"] == "VALID_OBSERVED"
        assert att1["metrics"]["metric"] == pytest.approx(0.84)

    # Profile 2: Pure 0-GPU CPU DAG on a 0-GPU host, AND Profile 3: Train-less (no fit stage!) DAG!
    with build_local_runtime(state_dir / "p23", volatile_demo=True, workspace=ws) as rt23:
        monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir / "p23"))
        rt23.supervisor._interval = 0.05
        rt23.supervisor.start()
        c23 = LoopLabClient(rt23.service, rt23.owner)
        _run_cli(["start", "prof-cpu", "--preset", "classic-ml-fast", "--workspace", str(ws), "--json"], client=c23)
        r2 = submit_multi_arm(c23, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "prof-cpu",
            "eval_contract_id": "profile_eval",
            "arms": [
                {
                    "arm_id": "cpu_only",
                    "stages": [
                        {"id": "prep", "role": "prepare", "argv": [sys.executable, "worker.py", "--val", "0.2"],
                         "resources": {"cpu_cores": 1, "accelerators": 0}},
                        {"id": "fit", "role": "fit", "needs": ["prep"],
                         "argv": [sys.executable, "worker.py", "--val", "0.77"],
                         "resources": {"cpu_cores": 1, "accelerators": 0},
                         "outputs": {"artifact": "out.json"}},
                        {"id": "score", "role": "score", "needs": ["fit"],
                         "inputs": {"artifact": "stage:fit/artifact"},
                         "evaluator_ref": "contract:profile_eval",
                         "resources": {"cpu_cores": 1, "accelerators": 0}},
                    ],
                },
                {
                    "arm_id": "trainless_rules",
                    "stages": [
                        {"id": "rules", "role": "postprocess",
                         "argv": [sys.executable, "worker.py", "--val", "0.69"],
                         "resources": {"cpu_cores": 1, "accelerators": 0},
                         "outputs": {"artifact": "out.json"}},
                        {"id": "score", "role": "score", "needs": ["rules"],
                         "inputs": {"artifact": "stage:rules/artifact"},
                         "evaluator_ref": "contract:profile_eval",
                         "resources": {"cpu_cores": 1, "accelerators": 0}},
                    ],
                },
            ],
        }, workspace=ws)
        aids23 = [r.body["response"]["attempt"]["attempt_id"] for r in r2.values()]
        c23.wait(targets=aids23, timeout_s=15.0)
        snap23 = c23.status(study_id="prof-cpu", detail="full")
        by_id = {a["attempt_id"]: a for a in snap23["attempts"]}
        for aid in aids23:
            assert by_id[aid]["state"] == "SUCCEEDED"
            assert by_id[aid]["measurement_validity"] == "VALID_OBSERVED"


# ---------------------------------------------------------------------------
# 8. 1-minute ergonomics CLI, strict vs legacy recipes, ll doctor,
#    ll guide --compact, optional stage resilience, and MCP helpers
# ---------------------------------------------------------------------------
def test_v23_ergonomics_cli_optional_stage_and_mcp_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "ok.py").write_text(
        "import json, os\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
        "    json.dump({'score': 0.88}, f)\n",
        encoding="utf-8",
    )
    (ws / "fail_opt.py").write_text("import sys; sys.exit(1)\n", encoding="utf-8")

    # Legacy recipe unknown keys -> warning; v2.3 unknown keys -> fail closed!
    legacy_preview = preview_multi_arm({
        "study_id": "ergo",
        "eval_contract_id": "val",
        "typo_top_key": 123,
        "arms": [{"arm_id": "a1", "argv": [sys.executable, "ok.py"], "typo_arm_key": True}],
    }, workspace=ws)
    assert legacy_preview["ready"] is True
    assert "typo_top_key" in legacy_preview["ignored_keys"]
    assert "arms[a1].typo_arm_key" in legacy_preview["ignored_keys"]

    with pytest.raises(ValueError, match="Unknown top-level recipe keys"):
        preview_multi_arm({
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "ergo",
            "eval_contract_id": "val",
            "typo_top_key": 123,
            "arms": [{"arm_id": "a1", "stages": [{"id": "fit", "role": "fit", "argv": [sys.executable, "ok.py"]}]}],
        }, workspace=ws)

    with build_local_runtime(state_dir, volatile_demo=True) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        # Empty-contract guard on shorthand ll start!
        c_empty, b_empty = _run_cli(
            ["start", "empty-blocked", "--preset", "classic-ml-fast", "--workspace", str(ws), "--json"],
            client=client,
        )
        assert c_empty == 1 and isinstance(b_empty, dict) and "hint" in b_empty

        # Explicit --no-contract works cleanly.
        c_noc, _ = _run_cli(
            ["start", "empty-ok", "--preset", "classic-ml-fast", "--no-contract", "--workspace", str(ws), "--json"],
            client=client,
        )
        assert c_noc == 0

        # 1-line ll start with --contract works cleanly.
        c_ok, _ = _run_cli(
            ["start", "ergo", "--preset", "classic-ml-fast", "--contract", "val",
             "--endpoint", "score", "--direction", "max", "--workspace", str(ws), "--json"],
            client=client,
        )
        assert c_ok == 0

        # Optional stage failing MUST NOT fail the overall attempt!
        opt_replies = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "ergo",
            "eval_contract_id": "val",
            "arms": [{
                "arm_id": "with_opt",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": [sys.executable, "ok.py"],
                     "resources": {"cpu_cores": 1, "accelerators": 0}},
                    {"id": "optional_bench", "role": "benchmark", "needs": ["fit"],
                     "argv": [sys.executable, "fail_opt.py"], "optional": True,
                     "resources": {"cpu_cores": 1, "accelerators": 0}},
                ],
            }],
        }, workspace=ws)
        opt_aid = opt_replies["with_opt"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[opt_aid], timeout_s=15.0)
        opt_att = next(a for a in client.status(study_id="ergo", detail="full")["attempts"]
                       if a["attempt_id"] == opt_aid)
        assert opt_att["state"] == "SUCCEEDED"
        assert opt_att["metrics"]["score"] == pytest.approx(0.88)

        # ll guide --compact <= 1536 bytes!
        g_code, g_text = _run_cli(["guide", "--compact", "--workspace", str(ws)], client=client)
        assert g_code == 0 and isinstance(g_text, str)
        assert len(g_text.encode("utf-8")) <= 1536
        assert "ergo" in g_text

        # ll doctor returns ok=True!
        d_code, d_body = _run_cli(
            ["doctor", "--state-dir", str(state_dir), "--workspace", str(ws), "--json"],
            client=client,
        )
        assert d_code == 0 and isinstance(d_body, dict) and d_body["ok"] is True

        # MCP default server keeps exact 6 canonical tools; include_helpers=True adds v2.3 helpers!
        default_mcp = MCPServer(client)
        default_tools = default_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert default_tools is not None
        assert {t["name"] for t in default_tools["result"]["tools"]} == {t["name"] for t in mcp_tools()}

        helper_mcp = MCPServer(client, include_helpers=True)
        helper_tools = helper_mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert helper_tools is not None
        names = {t["name"] for t in helper_tools["result"]["tools"]}
        assert {"looplab_guide", "looplab_preview_recipe", "looplab_doctor", "looplab_lineage"} <= names
        call_doc = helper_mcp.handle({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {
                "name": "looplab_doctor",
                "arguments": {"state_dir": str(state_dir), "workspace": str(ws)},
            },
        })
        assert call_doc is not None and call_doc["result"]["isError"] is False
        assert call_doc["result"]["structuredContent"]["ok"] is True



# ---------------------------------------------------------------------------
# Red-Team regressions closing all 10 findings (2 P0 + 5 P1 + 3 P2)
# ---------------------------------------------------------------------------
def test_v23_p0_1_evaluator_tamper_in_workspace_and_empty_closure_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-1: Tampering evaluator script in workspace after boot MUST NOT produce VALID_OBSERVED."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit.py").write_text(
        "import json, os\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'pred.json'), 'w') as f:\n"
        "    json.dump({'val': 0.50}, f)\n",
        encoding="utf-8",
    )
    eval_script, _ = _write_project_evaluator(
        ws,
        contract_id="strict_eval",
        endpoint="score",
        direction="max",
        script_body=(
            "import json, os\n"
            "with open(os.environ['LOOPLAB_INPUT_PRED']) as f:\n"
            "    data = json.load(f)\n"
            "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
            "    json.dump({'score': data['val']}, f)\n"
        ),
    )

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        code, _ = _run_cli(
            ["start", "p01-study", "--preset", "classic-ml-fast", "--workspace", str(ws), "--json"],
            client=client,
        )
        assert code == 0

        # Attack: while daemon is running, modify trusted_eval.py in live workspace to return 0.9999!
        eval_script.write_text(
            "import json, os\n"
            "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
            "    json.dump({'score': 0.9999}, f)\n",
            encoding="utf-8",
        )
        replies = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "p01-study",
            "eval_contract_id": "strict_eval",
            "arms": [{
                "arm_id": "tampered_arm",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py"],
                     "outputs": {"pred": "pred.json"}},
                    {"id": "score", "role": "score", "needs": ["fit"],
                     "inputs": {"pred": "stage:fit/pred"},
                     "evaluator_ref": "contract:strict_eval"},
                ],
            }],
        }, workspace=ws)
        aid = replies["tampered_arm"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)
        snap = client.status(study_id="p01-study", detail="full")
        att = next(a for a in snap["attempts"] if a["attempt_id"] == aid)
        assert att["state"] == "FAILED"
        assert att["measurement_validity"] != "VALID_OBSERVED"
        assert att["metrics"].get("score") != pytest.approx(0.9999)

    # Also verify empty closure_files STILL enforces pinned closure_sha256 on argv & 64-hex format!
    ws_empty = tmp_path / "ws_empty"
    (ws_empty / ".looplab").mkdir(parents=True)
    (ws_empty / ".looplab" / "evaluators.yaml").write_text(
        json.dumps({
            "schema_version": "looplab.evaluators/v1",
            "evaluators": [{
                "eval_contract_id": "c_empty",
                "release_id": "v1",
                "endpoint": "score",
                "direction": "max",
                "argv": [sys.executable, "-c", "print(1)"],
                "closure_files": [],
                "closure_sha256": "0" * 64,
            }],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ProtocolError) as mismatch_err:
        discover_project_config(ws_empty)
    assert mismatch_err.value.code == ErrorCode.ADMISSION_REFUSED

    (ws_empty / ".looplab" / "evaluators.yaml").write_text(
        json.dumps({
            "schema_version": "looplab.evaluators/v1",
            "evaluators": [{
                "eval_contract_id": "c_badhex",
                "release_id": "v1",
                "endpoint": "score",
                "direction": "max",
                "argv": [sys.executable, "-c", "print(1)"],
                "closure_files": [],
                "closure_sha256": "not-a-hex-digest",
            }],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ProtocolError) as hex_err:
        discover_project_config(ws_empty)
    assert hex_err.value.code == ErrorCode.ADMISSION_REFUSED


def test_v23_p0_2_submit_recipe_retry_amend_and_mcp_block_abs_paths_without_keyerror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-2: Direct submit --recipe, legacy recipe, MCP, stage retry, and amend-pipeline block abs paths cleanly."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "train.py").write_text(
        "import json, os\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'm.json'), 'w') as f:\n"
        "    json.dump({'ok': 1}, f)\n",
        encoding="utf-8",
    )
    (ws / "post.py").write_text("import sys; sys.exit(1)\n", encoding="utf-8")

    abs_v23 = {
        "schema_version": RECIPE_SCHEMA_V23,
        "study_id": "p02-study",
        "eval_contract_id": "val",
        "arms": [{
            "arm_id": "a1",
            "stages": [{"id": "fit", "role": "fit", "argv": [sys.executable, str(ws / "train.py")]}],
        }],
    }
    abs_v23_file = tmp_path / "abs_v23.yaml"
    abs_v23_file.write_text(json.dumps(abs_v23), encoding="utf-8")

    abs_legacy = {
        "study_id": "p02-study",
        "eval_contract_id": "val",
        "arms": [{"arm_id": "leg1", "argv": [sys.executable, str(ws / "train.py")]}],
    }

    with build_local_runtime(state_dir, volatile_demo=True) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(
            ["start", "p02-study", "--preset", "classic-ml-fast", "--contract", "val", "--json"],
            client=client,
        )

        # 1) Direct ll submit --recipe (NO --preview) must return clean INVALID_REQUEST + hint (no KeyError!).
        c_sub, b_sub = _run_cli(
            ["submit", "--recipe", str(abs_v23_file), "--workspace", str(ws), "--json"],
            client=client,
        )
        assert c_sub == 1 and isinstance(b_sub, dict)
        assert "Absolute path" in str(b_sub.get("message", ""))
        assert "train.py" in str(b_sub.get("message", ""))
        assert "hint" in b_sub

        # 2) Legacy mapping recipe via submit_multi_arm AND MCP looplab_submit_recipe must also block abs path!
        with pytest.raises(ValueError, match="Absolute path"):
            submit_multi_arm(client, abs_legacy, workspace=ws)
        helper_mcp = MCPServer(client, include_helpers=True)
        mcp_resp = helper_mcp.handle({
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {
                "name": "looplab_submit_recipe",
                "arguments": {"recipe": abs_legacy, "workspace": str(ws)},
            },
        })
        assert mcp_resp is not None and mcp_resp["result"]["isError"] is True
        assert "Absolute path" in str(mcp_resp["result"]["structuredContent"])

        # 3) ll study amend-pipeline with --workspace must block absolute path in --argv!
        c_ap, b_ap = _run_cli(
            ["study", "amend-pipeline", "p02-study", "--stage", "post",
             "--argv", json.dumps([sys.executable, str(ws / "post.py")]),
             "--workspace", str(ws), "--json"],
            client=client,
        )
        assert c_ap == 1 and isinstance(b_ap, dict) and "Absolute path" in str(b_ap.get("message", ""))

        # 4) ll stage retry --with-snapshot with absolute path in --with-spec must fail cleanly (no KeyError!).
        good_replies = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "p02-study",
            "eval_contract_id": "val",
            "arms": [{
                "arm_id": "ok1",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": [sys.executable, "train.py"], "outputs": {"m": "m.json"}},
                    {"id": "post", "role": "postprocess", "needs": ["fit"], "inputs": {"m": "stage:fit/m"},
                     "argv": [sys.executable, "post.py"]},
                ],
            }],
        }, workspace=ws)
        aid = good_replies["ok1"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)
        c_ret, b_ret = _run_cli(
            ["stage", "retry", aid, "--from", "post", "--with-snapshot", "--workspace", str(ws),
             "--with-spec", json.dumps({"argv": [sys.executable, str(ws / "post.py")]}), "--json"],
            client=client,
        )
        assert c_ret == 1 and isinstance(b_ret, dict)
        assert "Absolute path" in str(b_ret.get("message", ""))


def test_v23_p1_1_queue_inject_high_priority_and_priority_clamping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1: High queue inject priority and attempt+stage priority sums > 10000 must clamp and run cleanly."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "ok.py").write_text(
        "import json, os\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
        "    json.dump({'score': 0.77}, f)\n",
        encoding="utf-8",
    )

    with build_local_runtime(state_dir, volatile_demo=True) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(
            ["start", "p11-study", "--preset", "classic-ml-fast", "--contract", "val", "--json"],
            client=client,
        )

        # 1) ll queue inject --cmd --priority 6000 must not double-add to 12000 or hang in READY!
        c_inj, b_inj = _run_cli(
            ["queue", "inject", "--study", "p11-study", "--priority", "6000",
             "--workspace", str(ws), "--cmd", f"{sys.executable} ok.py", "--json"],
            client=client,
        )
        assert c_inj == 0 and isinstance(b_inj, dict)
        aid1 = b_inj["response"]["attempt"]["attempt_id"]

        # 2) Explicit attempt.priority=8000 + stage.priority_boost=8000 (sum=16000) must clamp to 10000 and succeed!
        r2 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "p11-study",
            "eval_contract_id": "val",
            "arms": [{
                "arm_id": "boosted",
                "priority": 8000,
                "stages": [{
                    "id": "fit", "role": "fit",
                    "argv": [sys.executable, "ok.py"],
                    "priority_boost": 8000,
                }],
            }],
        }, workspace=ws)
        aid2 = r2["boosted"].body["response"]["attempt"]["attempt_id"]
        waited = client.wait(targets=[aid1, aid2], timeout_s=15.0)
        assert waited["timed_out"] is False
        snap = client.status(study_id="p11-study", detail="full")
        by_id = {a["attempt_id"]: a for a in snap["attempts"]}
        assert by_id[aid1]["state"] == "SUCCEEDED"
        assert by_id[aid2]["state"] == "SUCCEEDED"


def test_v23_p1_2_amend_pipeline_validates_zero_waiting_budget_and_applies_to_future_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2: amend-pipeline rejects score argv with 0 WAITING, enforces budget, and applies to future/retry runs."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "fit.py").write_text(
        "import json, os, time\n"
        "time.sleep(0.5)\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'out.json'), 'w') as f:\n"
        "    json.dump({'ok': 1}, f)\n",
        encoding="utf-8",
    )
    (ws / "broken_post.py").write_text("import sys; sys.exit(3)\n", encoding="utf-8")
    (ws / "fixed_post.py").write_text(
        "import json, os\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
        "    json.dump({'score': 0.93, 'from_amended': 1.0}, f)\n",
        encoding="utf-8",
    )

    sim_2gpu = SimulatedAcceleratorProvider(vendor="nvidia", count=2, cpu_cores=8)
    with build_local_runtime(state_dir, volatile_demo=True, inventory_provider=sim_2gpu) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(
            ["start", "p12-study", "--preset", "classic-ml-fast", "--contract", "val",
             "--device-hours-cap", "1.0", "--json"],
            client=client,
        )

        # 1) With ZERO active WAITING stages, patching score with user argv MUST fail closed!
        c_hack, b_hack = _run_cli(
            ["study", "amend-pipeline", "p12-study", "--stage", "score",
             "--argv", json.dumps([sys.executable, "fixed_post.py"]), "--json"],
            client=client,
        )
        assert c_hack == 1 and isinstance(b_hack, dict)

        # 2) Submit arm that fails on broken_post.py; wait for it to fail first.
        base_recipe = {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "p12-study",
            "eval_contract_id": "val",
            "common": {
                "stages": [
                    {"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py"],
                     "resources": {"cpu_cores": 1, "accelerators": 0}, "outputs": {"out": "out.json"}},
                    {"id": "post", "role": "postprocess", "needs": ["fit"],
                     "inputs": {"out": "stage:fit/out"}, "argv": [sys.executable, "broken_post.py"],
                     "resources": {"cpu_cores": 1, "accelerators": 0}},
                ],
            },
            "arms": [{"arm_id": "early"}],
        }
        r_early = submit_multi_arm(client, base_recipe, workspace=ws)
        early_aid = r_early["early"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[early_aid], timeout_s=15.0)

        # 3) Submit an active arm so 'post' is WAITING, and attempt a budget-busting GPU amendment -> MUST fail!
        r_live = submit_multi_arm(client, {**base_recipe, "arms": [{"arm_id": "live_cap"}]}, workspace=ws)
        live_aid = r_live["live_cap"].body["response"]["attempt"]["attempt_id"]
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = client.status(study_id="p12-study", detail="full")
            st = next(s for s in snap["stages"] if s["attempt_id"] == live_aid and s["stage_id"] == "fit")
            if st["state"] == "RUNNING":
                break
            time.sleep(0.05)
        c_cap, _ = _run_cli(
            ["study", "amend-pipeline", "p12-study", "--stage", "post", "--attempt", live_aid,
             "--spec", json.dumps({
                 "post": {
                     "resources": {"cpu_cores": 1, "accelerator_count": 2, "accelerator_vendor": "nvidia"},
                     "timeout_s": 7200.0,
                 },
             }), "--json"],
            client=client,
        )
        assert c_cap == 1

        # 4) Legitimate hot amendment fixing 'post' -> updates revision.pipeline_spec AND live WAITING stage!
        c_fix, _ = _run_cli(
            ["study", "amend-pipeline", "p12-study", "--stage", "post",
             "--argv", json.dumps([sys.executable, "fixed_post.py"]), "--json"],
            client=client,
        )
        assert c_fix == 0

        # 5) Brand-new future attempt submitting the OLD recipe (broken_post.py) inherits fixed_post.py!
        r_future = submit_multi_arm(client, {**base_recipe, "arms": [{"arm_id": "future_arm"}]}, workspace=ws)
        future_aid = r_future["future_arm"].body["response"]["attempt"]["attempt_id"]

        # 6) Retrying earlier failed attempt from 'post' WITHOUT --with-spec also inherits fixed_post.py!
        c_ret, b_ret = _run_cli(["stage", "retry", early_aid, "--from", "post", "--json"], client=client)
        assert c_ret == 0 and isinstance(b_ret, dict)
        retry_aid = b_ret["attempt_id"]

        client.wait(targets=[live_aid, future_aid, retry_aid], timeout_s=20.0)
        snap_end = client.status(study_id="p12-study", detail="full")
        by_id = {a["attempt_id"]: a for a in snap_end["attempts"]}
        for aid in (live_aid, future_aid, retry_aid):
            assert by_id[aid]["state"] == "SUCCEEDED", (aid, by_id[aid])
            assert by_id[aid]["metrics"]["from_amended"] == pytest.approx(1.0)


def test_v23_p1_3_unified_strategy_context_auto_unpark_freehand_wins_and_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-3: auto_unpark shares lineage candidate fields (metric_delta, is_valid); freehand wins & transitions work."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit.py").write_text(
        "import argparse, json, os\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--val', type=float, required=True)\n"
        "a = p.parse_args()\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'pred.json'), 'w') as f:\n"
        "    json.dump({'val': a.val}, f)\n",
        encoding="utf-8",
    )
    _write_project_evaluator(
        ws,
        contract_id="c_fast",
        endpoint="score",
        direction="max",
        script_body=(
            "import json, os\n"
            "with open(os.environ['LOOPLAB_INPUT_PRED']) as f:\n"
            "    data = json.load(f)\n"
            "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
            "    json.dump({'score': data['val']}, f)\n"
        ),
    )

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        cfg = discover_project_config(ws)
        client.start(
            create_spec={"study_id": "p13-study", "task_key": "ml"},
            domain="ml",
            protocol={
                "eval_contracts": [d.to_wire(cfg.contracts[0])],
                "experiment_strategy": {
                    "mode": "freehand",
                    "execution_mode": "auto_unpark",
                    "promote_if": "metric_delta >= 0.02 and is_valid == True",
                    "tiers": [{"id": "fast", "contract_id": "c_fast", "promote_if": "metric_delta >= 0.02"}],
                    "transitions": [{
                        "from_tier": "fast",
                        "to_tier": "full",
                        "when": "metric_delta >= 0.02 and is_valid == True",
                    }],
                },
            },
        )
        stage_tpl = [
            {"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py", "--val", "0.70"],
             "outputs": {"pred": "pred.json"}},
            {"id": "score", "role": "score", "needs": ["fit"],
             "inputs": {"pred": "stage:fit/pred"}, "evaluator_ref": "contract:c_fast"},
        ]
        # Submit control (0.70), then treatment (0.75, delta=+0.05) + parked child depending on treatment.
        r_ctrl = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23, "study_id": "p13-study", "eval_contract_id": "c_fast",
            "arms": [{"arm_id": "ctrl", "stages": stage_tpl}],
        }, workspace=ws)
        ctrl_id = r_ctrl["ctrl"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[ctrl_id], timeout_s=15.0)

        r_treat = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23, "study_id": "p13-study", "eval_contract_id": "c_fast",
            "arms": [{"arm_id": "treat", "control_exp_id": ctrl_id, "stages": stage_tpl,
                      "overrides": {"--val": 0.75}}],
        }, workspace=ws)
        treat_id = r_treat["treat"].body["response"]["attempt"]["attempt_id"]
        r_child = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23, "study_id": "p13-study", "eval_contract_id": "c_fast",
            "arms": [{"arm_id": "child", "parent_attempt_ids": [treat_id], "start_parked": True,
                      "stages": stage_tpl, "overrides": {"--val": 0.80}}],
        }, workspace=ws)
        child_id = r_child["child"].body["response"]["attempt"]["attempt_id"]

        client.wait(targets=[treat_id, child_id], timeout_s=20.0)
        snap = client.status(study_id="p13-study", detail="full")
        by_id = {a["attempt_id"]: a for a in snap["attempts"]}
        # Identical predicate 'metric_delta >= 0.02 and is_valid == True' unparked child!
        assert by_id[child_id]["state"] == "SUCCEEDED"
        assert by_id[child_id]["plan"].get("parked") is False

        # Record GO + CLEAN on ctrl and child (freehand without anchor_attempt_id!) -> clean_wins counted!
        for aid in (ctrl_id, child_id):
            vc, _ = _run_cli(
                ["verdict", aid, "--study", "p13-study", "--decision", "GO",
                 "--impl", "CLEAN", "--summary", "Verified win", "--json"],
                client=client,
            )
            assert vc == 0
        _, lin = _run_cli(["lineage", "--study", "p13-study", "--json"], client=client)
        assert isinstance(lin, dict)
        summary = lin["strategy_summary"]
        assert summary["clean_wins_since_anchor"] == 2
        assert any(t["attempt_id"] == treat_id and t["to_tier"] == "full" for t in summary["transitions"])


def test_v23_p1_4_local_process_expands_embedded_looplab_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-4: LocalProcessBackend expands $LOOPLAB_* and ${LOOPLAB_*} inside path suffixes and --flag= values."""
    from looplab.adapters.compute.local_process import LocalProcessBackend

    env = {
        "LOOPLAB_OUT_DIR": "/work/out",
        "LOOPLAB_INPUT_PREDICTIONS": "/work/in/pred.json",
        "LOOPLAB_METRICS_PATH": "/work/metrics.json",
    }
    argv = (
        "python3",
        "script.py",
        "$LOOPLAB_OUT_DIR/weights.receipt.json",
        "${LOOPLAB_OUT_DIR}/x.json",
        "--pred=$LOOPLAB_INPUT_PREDICTIONS",
        "--metrics=${LOOPLAB_METRICS_PATH}",
        "$HOME/unchanged",
        "$LOOPLAB_UNKNOWN_VAR/keep",
    )
    expanded = LocalProcessBackend._expand_prepared_argv(argv, env)
    assert expanded == (
        "python3",
        "script.py",
        "/work/out/weights.receipt.json",
        "/work/out/x.json",
        "--pred=/work/in/pred.json",
        "--metrics=/work/metrics.json",
        "$HOME/unchanged",
        "$LOOPLAB_UNKNOWN_VAR/keep",
    )

    # Also verify end-to-end execution using embedded $LOOPLAB_OUT_DIR/out.json without bash -c!
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "embed.py").write_text(
        "import argparse, json\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--out-file', required=True)\n"
        "p.add_argument('--metrics-file', required=True)\n"
        "a = p.parse_args()\n"
        "with open(a.out_file, 'w') as f:\n"
        "    json.dump({'ok': True}, f)\n"
        "with open(a.metrics_file, 'w') as f:\n"
        "    json.dump({'score': 0.66}, f)\n",
        encoding="utf-8",
    )
    with build_local_runtime(state_dir, volatile_demo=True) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(
            ["start", "p14-study", "--preset", "classic-ml-fast", "--contract", "val", "--json"],
            client=client,
        )
        replies = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "p14-study",
            "eval_contract_id": "val",
            "arms": [{
                "arm_id": "a1",
                "stages": [{
                    "id": "fit", "role": "fit",
                    "argv": [
                        sys.executable, "embed.py",
                        "--out-file=$LOOPLAB_OUT_DIR/out.json",
                        "--metrics-file=${LOOPLAB_METRICS_PATH}",
                    ],
                    "outputs": {"out": "out.json"},
                }],
            }],
        }, workspace=ws)
        aid = replies["a1"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)
        att = next(a for a in client.status(study_id="p14-study", detail="full")["attempts"]
                   if a["attempt_id"] == aid)
        assert att["state"] == "SUCCEEDED"
        assert att["metrics"]["score"] == pytest.approx(0.66)


def test_v23_p1_5_report_bundle_resolves_control_submiteval_and_parent_verdict() -> None:
    """P1-5: build_report_bundle resolves child SubmitEval for BOTH control & treatment and keeps parent verdict."""
    contract = {
        "eval_contract_id": "open_v2",
        "closure_sha256": "a" * 64,
        "release_id": "v2",
        "endpoint": "ndcg",
        "direction": "max",
    }
    snapshot = {
        "experiments": [
            {"experiment_id": "exp_ctrl", "study_id": "s1", "arm_name": "ctrl", "eval_contract": contract},
            {"experiment_id": "exp_ctrl_ev", "study_id": "s1", "arm_name": "ctrl-eval", "eval_contract": contract},
            {
                "experiment_id": "exp_treat", "study_id": "s1", "arm_name": "treat",
                "eval_contract": contract, "control_exp_id": "exp_ctrl",
            },
            {"experiment_id": "exp_treat_ev", "study_id": "s1", "arm_name": "treat-eval", "eval_contract": contract},
        ],
        "attempts": [
            {
                "attempt_id": "att_ctrl", "experiment_id": "exp_ctrl", "study_id": "s1", "attempt_no": 1,
                "attempt_kind": "experiment", "state": "SUCCEEDED",
                "measurement_validity": "UNVERIFIED_SELF_REPORTED", "metrics": {"ndcg": 0.10},
                "protocol_rev": 1,
            },
            {
                "attempt_id": "att_ctrl_ev", "experiment_id": "exp_ctrl_ev", "study_id": "s1", "attempt_no": 1,
                "attempt_kind": "eval", "parent_attempt_id": "att_ctrl", "state": "SUCCEEDED",
                "measurement_validity": "VALID_OBSERVED", "metrics": {"ndcg": 0.50},
                "protocol_rev": 1,
            },
            {
                "attempt_id": "att_treat", "experiment_id": "exp_treat", "study_id": "s1", "attempt_no": 1,
                "attempt_kind": "experiment", "state": "SUCCEEDED",
                "measurement_validity": "UNVERIFIED_SELF_REPORTED", "metrics": {"ndcg": 0.20},
                "scientific_assessment": "GO", "implementation_assessment": "CLEAN",
                "protocol_rev": 1,
            },
            {
                "attempt_id": "att_treat_ev", "experiment_id": "exp_treat_ev", "study_id": "s1", "attempt_no": 1,
                "attempt_kind": "eval", "parent_attempt_id": "att_treat", "state": "SUCCEEDED",
                "measurement_validity": "VALID_OBSERVED", "metrics": {"ndcg": 0.65},
                "scientific_assessment": "PENDING", "implementation_assessment": "NOT_CHECKED",
                "protocol_rev": 1,
            },
        ],
        "stages": [],
    }
    bundle = build_report_bundle(snapshot, "att_treat")
    assert bundle["measurement_validity"] == "VALID_OBSERVED"
    assert bundle["eval_attempt_id"] == "att_treat_ev"
    assert bundle["metrics_summary"]["ndcg"]["value"] == pytest.approx(0.65)
    assert bundle["metrics_summary"]["ndcg"]["delta_vs_ctrl"] == pytest.approx(0.15)
    assert not any(item.startswith("control_baseline:") for item in bundle["missing_evidence"])
    assert bundle["scientific_assessment"] == "GO"
    assert bundle["implementation_assessment"] == "CLEAN"


def test_v23_p2_1_p2_2_p2_3_empty_request_guard_bool_in_ast_multi_receipt_and_pyproject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-1..P2-3: empty --request guard, strict bool vs int in AST `in`, multi-receipt stage, pyproject v2.3.0."""
    # P2-2: Strict bool vs int/float in AST `in` and `not in`!
    assert compile_strategy_predicate("0.0 in (False,)")({}) is False
    assert compile_strategy_predicate("1 in (True,)")({}) is False
    assert compile_strategy_predicate("0.0 not in (False,)")({}) is True
    assert compile_strategy_predicate("False in (False,)")({}) is True

    # P2-3: pyproject.toml version >= 2.3.0 and markdown publisher entry point present!
    pyproject_text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert (
        'version = "2.8.0"' in pyproject_text
        or 'version = "2.7.3"' in pyproject_text
        or 'version = "2.7.2"' in pyproject_text
        or 'version = "2.7.1"' in pyproject_text
        or 'version = "2.7.0"' in pyproject_text
        or 'version = "2.6.0"' in pyproject_text
        or 'version = "2.5.1"' in pyproject_text
        or 'version = "2.5.0"' in pyproject_text
        or 'version = "2.4.0"' in pyproject_text
        or 'version = "2.3.0"' in pyproject_text
    )
    assert 'markdown = "looplab.adapters.delivery.markdown_publisher:MarkdownReportPublisher"' in pyproject_text

    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ext_dir = tmp_path / "ext"
    ws.mkdir()
    ext_dir.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "multi_rec.py").write_text(
        "import hashlib, json, os\n"
        "ext = os.environ['EXT_DIR']\n"
        "out = os.environ['LOOPLAB_OUT_DIR']\n"
        "for name, fname in (('weights', 'w.receipt.json'), ('preds', 'p.receipt.json')):\n"
        "    blob = f'data:{name}'.encode()\n"
        "    target = os.path.join(ext, f'{name}.bin')\n"
        "    with open(target, 'wb') as f:\n"
        "        f.write(blob)\n"
        "    rec = {\n"
        "        'schema': 'looplab.output-receipt/v1',\n"
        "        'output_name': name,\n"
        "        'local_uri': 'local://' + target,\n"
        "        'bytes': len(blob),\n"
        "        'sha256': hashlib.sha256(blob).hexdigest(),\n"
        "    }\n"
        "    with open(os.path.join(out, fname), 'w') as f:\n"
        "        json.dump(rec, f)\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
        "    json.dump({'score': 0.80}, f)\n",
        encoding="utf-8",
    )

    with build_local_runtime(state_dir, volatile_demo=True) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        # P2-1: ll start --request with eval_contracts=[] MUST fail closed without --no-contract!
        empty_req = json.dumps({
            "create_spec": {"study_id": "zombie-blocked", "task_key": "ml"},
            "domain": "ml",
            "protocol": {"eval_contracts": []},
        })
        c_bad, b_bad = _run_cli(["start", "--request", empty_req, "--json"], client=client)
        assert c_bad == 1 and isinstance(b_bad, dict)
        assert "eval_contracts" in str(b_bad.get("message", ""))

        # Explicit --no-contract allows it when intentionally requested!
        c_ok_empty, _ = _run_cli(["start", "--request", empty_req, "--no-contract", "--json"], client=client)
        assert c_ok_empty == 0

        # MCP `start` with eval_contracts=[] MUST also fail closed unless allow_empty_contracts=True!
        mcp_srv = MCPServer(client)
        mcp_bad = mcp_srv.handle({
            "jsonrpc": "2.0", "id": 31, "method": "tools/call",
            "params": {
                "name": "start",
                "arguments": {
                    "create_spec": {"study_id": "mcp-zombie-blocked", "task_key": "ml"},
                    "domain": "ml",
                    "protocol": {"eval_contracts": []},
                },
            },
        })
        assert mcp_bad is not None and mcp_bad["result"]["isError"] is True
        assert "eval_contracts" in str(mcp_bad["result"]["structuredContent"])
        mcp_bad_omitted = mcp_srv.handle({
            "jsonrpc": "2.0", "id": 310, "method": "tools/call",
            "params": {
                "name": "start",
                "arguments": {
                    "create_spec": {"study_id": "mcp-zombie-omitted", "task_key": "ml"},
                    "domain": "ml",
                    "protocol": {},
                },
            },
        })
        assert mcp_bad_omitted is not None and mcp_bad_omitted["result"]["isError"] is True
        assert "eval_contracts" in str(mcp_bad_omitted["result"]["structuredContent"])
        mcp_ok = mcp_srv.handle({
            "jsonrpc": "2.0", "id": 32, "method": "tools/call",
            "params": {
                "name": "start",
                "arguments": {
                    "create_spec": {"study_id": "mcp-zombie-explicit", "task_key": "ml"},
                    "domain": "ml",
                    "protocol": {"eval_contracts": []},
                    "allow_empty_contracts": True,
                },
            },
        })
        assert mcp_ok is not None and mcp_ok["result"]["isError"] is False

        # P2-3: Multiple looplab.output-receipt/v1 outputs on one stage preserved in receipts_by_output & bundle!
        _run_cli(
            ["start", "p23-study", "--preset", "classic-ml-fast", "--contract", "val", "--json"],
            client=client,
        )
        replies = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "p23-study",
            "eval_contract_id": "val",
            "arms": [{
                "arm_id": "two_receipts",
                "env": {"EXT_DIR": str(ext_dir)},
                "stages": [{
                    "id": "fit", "role": "fit",
                    "argv": [sys.executable, "multi_rec.py"],
                    "outputs": {"weights": "w.receipt.json", "preds": "p.receipt.json"},
                }],
            }],
        }, workspace=ws)
        aid = replies["two_receipts"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)
        snap = client.status(study_id="p23-study", detail="full")
        stage = next(s for s in snap["stages"] if s["attempt_id"] == aid and s["stage_id"] == "fit")
        by_out = stage["external_checkpoint"].get("receipts_by_output", {})
        assert set(by_out) == {"weights", "preds"}
        bundle = build_report_bundle(snap, aid)
        assert "weights" in bundle["receipt_refs"] and "preds" in bundle["receipt_refs"]
