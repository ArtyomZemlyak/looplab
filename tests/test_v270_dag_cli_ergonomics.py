"""LoopLab v2.7.0 DAG retry-stage, settlement diagnostics, durable_publish, and CLI/HTTP ergonomics tests."""

from __future__ import annotations

import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from fastapi.testclient import TestClient
import yaml

from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.http_server import HeaderAuth
from looplab.clients.sdk import OWNER_HEADER, LoopLabClient
from looplab.protocol.dto import ArtifactRef
from looplab.runtime.multi_arm import RECIPE_SCHEMA_V25, preview_multi_arm, submit_multi_arm
from looplab.runtime.project_config import compute_closure_digest


def _chk(condition: object, message: str = "check failed") -> None:
    if not condition:
        raise AssertionError(message)


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env)
    return proc.stdout.strip()


def _run_cli(args: list[str], *, client: LoopLabClient | None = None) -> tuple[int, Any]:
    buf = StringIO()
    code = cli.main(args, client=client, stdout=buf)
    raw = buf.getvalue().strip()
    if "--json" in args and raw:
        return code, json.loads(raw)
    return code, raw


def _init_project_repo(ws: Path) -> None:
    ws.mkdir(parents=True, exist_ok=True)
    _git(ws, "init", "-b", "main")
    (ws / ".looplab").mkdir(exist_ok=True)
    (ws / "eval_main.py").write_text(
        "import json, os\n"
        "pred_path = os.environ['LOOPLAB_INPUT_AUDIT']\n"
        "data = json.loads(open(pred_path, encoding='utf-8').read())\n"
        "score_out = {\n"
        "    'primary_score': float(data['primary_score']),\n"
        "    'tail_recall': float(data['tail_recall']),\n"
        "    'latency_ms': float(data.get('latency_ms', 8.5)),\n"
        "}\n"
        "open('score.json', 'w', encoding='utf-8').write(json.dumps(score_out))\n",
        encoding="utf-8",
    )
    digest = compute_closure_digest(ws, ("python3", "eval_main.py"), ("eval_main.py",))
    (ws / ".looplab" / "evaluators.yaml").write_text(
        yaml.safe_dump({
            "schema_version": "looplab.evaluators/v1",
            "evaluators": [{
                "eval_contract_id": "main_v1",
                "release_id": "dev-split",
                "endpoint": "primary_score",
                "direction": "max",
                "inferential_tier": "EXPLORATORY",
                "argv": ["python3", "eval_main.py"],
                "closure_files": ["eval_main.py"],
                "closure_sha256": digest,
            }],
        }, sort_keys=False),
        encoding="utf-8",
    )
    (ws / ".looplab" / "gates.yaml").write_text(
        yaml.safe_dump({
            "schema_version": "looplab.gates/v1",
            "gates": {
                "prod_gate": {
                    "gate_id": "prod_gate",
                    "blocks": [
                        {
                            "id": "LayerA",
                            "checks": [
                                {
                                    "id": "G1_score",
                                    "expr": "metrics.primary_score >= baseline.primary_score + 0.02",
                                },
                            ],
                        },
                        {
                            "id": "LayerB",
                            "checks": [
                                {"id": "G2_tail", "expr": "metrics.tail_recall >= 0.40"},
                                {"id": "G3_sla", "expr": "metrics.latency_ms <= 9.5"},
                            ],
                        },
                    ],
                },
            },
        }, sort_keys=False),
        encoding="utf-8",
    )


def test_v270_settlement_output_not_found_diagnostics_preflight_lint_and_durable_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "1")
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ext_wrong = tmp_path / "external_wrong"
    durable_target_dir = tmp_path / "durable_archive"
    ext_wrong.mkdir()
    durable_target_dir.mkdir()
    _init_project_repo(ws)

    (ws / "writer.py").write_text(
        "import json, pathlib, sys\n"
        "out_p = pathlib.Path(sys.argv[2])\n"
        "out_p.parent.mkdir(parents=True, exist_ok=True)\n"
        "pathlib.Path('unrelated_local.txt').write_text('here', encoding='utf-8')\n"
        "out_p.write_text(json.dumps({'primary_score': 0.50, 'tail_recall': 0.45}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "initial writer")

    # 1. Preflight lint in preview_multi_arm detects OUTPUT_PATH_MISMATCH
    mismatch_recipe = {
        "schema_version": RECIPE_SCHEMA_V25,
        "study_id": "s-settle",
        "eval_contract_id": "main_v1",
        "arms": [{
            "arm_id": "arm_bad_out",
            "stages": [{
                "id": "audit",
                "role": "postprocess",
                "argv": [sys.executable, "writer.py", "--out-json", str(ext_wrong / "audit.json")],
                "outputs": {"audit": "audit.json"},
            }],
        }],
    }
    prev_mis = preview_multi_arm(mismatch_recipe, workspace=ws)
    _chk(
        len(prev_mis["output_path_mismatches"]) == 1
        and prev_mis["output_path_mismatches"][0]["code"] == "OUTPUT_PATH_MISMATCH",
        f"Expected OUTPUT_PATH_MISMATCH in preview_multi_arm, got {prev_mis}",
    )

    # Using {looplab_out_dir}/audit.json + durable_publish produces ZERO mismatches!
    durable_out_file = durable_target_dir / "arm_good" / "audit.json"
    good_recipe = {
        "schema_version": RECIPE_SCHEMA_V25,
        "study_id": "s-settle",
        "eval_contract_id": "main_v1",
        "arms": [{
            "arm_id": "arm_good_out",
            "stages": [
                {
                    "id": "audit",
                    "role": "postprocess",
                    "argv": [sys.executable, "writer.py", "--out-json", "{looplab_out_dir}/audit.json"],
                    "outputs": {"audit": "audit.json"},
                    "durable_publish": {"audit": str(durable_out_file)},
                },
                {
                    "id": "score",
                    "role": "score",
                    "needs": ["audit"],
                    "inputs": {"audit": "stage:audit/audit"},
                    "evaluator_ref": "contract:main_v1",
                },
            ],
        }],
    }
    prev_good = preview_multi_arm(good_recipe, workspace=ws)
    _chk(prev_good["output_path_mismatches"] == [], f"Unexpected mismatch on {{looplab_out_dir}}: {prev_good}")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.03
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc_st, _ = _run_cli(["start", "s-settle", "--workspace", str(ws), "--json"], client=client)
        _chk(rc_st == 0, "Failed to start s-settle")

        # 2. Run mismatch_recipe -> stage exits 0, fails settlement with explicit SETTLEMENT_ERROR: OUTPUT_NOT_FOUND
        bad_reps = submit_multi_arm(client, mismatch_recipe, workspace=ws)
        bad_aid = bad_reps["arm_bad_out"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[bad_aid], timeout_s=15.0)

        snap_bad = client.status(study_id="s-settle", detail="full")
        st_bad = next(s for s in snap_bad["stages"] if s["attempt_id"] == bad_aid and s["stage_id"] == "audit")
        _chk(st_bad["state"] == "FAILED", f"Expected FAILED settlement state, got {st_bad}")
        settle_msg = str((st_bad.get("external_checkpoint") or {}).get("settlement_error") or "")
        _chk(
            "SETTLEMENT_ERROR: OUTPUT_NOT_FOUND" in settle_msg
            and "unrelated_local.txt" in settle_msg
            and "EXISTS_OUTSIDE_OUT_DIR" in settle_msg,
            f"Expected rich OUTPUT_NOT_FOUND diagnostic, got: {settle_msg}",
        )

        # Verify `ll logs --attempt <id>` displays both exit_code=0 and SETTLEMENT_ERROR in stage.log!
        rc_log, log_text = _run_cli(["logs", "--attempt", bad_aid, "--stage", "audit"], client=client)
        _chk(
            rc_log == 0 and "exit_code=0" in log_text and "SETTLEMENT_ERROR: OUTPUT_NOT_FOUND" in log_text,
            f"ll logs --attempt missing settlement error diagnostic: {log_text}",
        )

        # 3. Run good_recipe -> {looplab_out_dir} expands cleanly and durable_publish writes verified durable file!
        good_reps = submit_multi_arm(client, good_recipe, workspace=ws)
        good_aid = good_reps["arm_good_out"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[good_aid], timeout_s=15.0)

        snap_good = client.status(study_id="s-settle", detail="full")
        att_good = next(a for a in snap_good["attempts"] if a["attempt_id"] == good_aid)
        _chk(
            att_good["state"] == "SUCCEEDED" and att_good["measurement_validity"] == "VALID_OBSERVED",
            f"Expected SUCCEEDED + VALID_OBSERVED on good_recipe, got {att_good}",
        )
        _chk(durable_out_file.is_file(), "durable_publish did not materialize target file!")
        durable_bytes = durable_out_file.read_bytes()
        durable_sha = hashlib.sha256(durable_bytes).hexdigest()
        st_good = next(s for s in snap_good["stages"] if s["attempt_id"] == good_aid and s["stage_id"] == "audit")
        pub_meta = ((st_good.get("external_checkpoint") or {}).get("durable_published") or {}).get("audit") or {}
        _chk(
            pub_meta.get("sha256") == durable_sha and pub_meta.get("bytes") == len(durable_bytes),
            f"durable_published metadata mismatch: {pub_meta} vs {durable_sha}",
        )


def test_v270_retry_stage_per_stage_source_ref_recipe_only_skip_and_completed_study(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "1")
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    fit_counter_file = tmp_path / "fit_executions.txt"
    _init_project_repo(ws)

    (ws / "fit.py").write_text(
        "import json, pathlib, sys\n"
        f"cnt_p = pathlib.Path({str(fit_counter_file)!r})\n"
        "prev = int(cnt_p.read_text()) if cnt_p.exists() else 0\n"
        "cnt_p.write_text(str(prev + 1))\n"
        "marker = pathlib.Path('commit_tag.txt').read_text().strip()\n"
        "pathlib.Path('model.json').write_text(json.dumps({'fit_tag': marker, 'base': 0.42}))\n",
        encoding="utf-8",
    )
    (ws / "flaky_aux.py").write_text(
        "import pathlib\npathlib.Path('aux.json').write_text('{}')\n",
        encoding="utf-8",
    )
    # Commit 1: post_audit.py has a bug (exits 1)!
    (ws / "commit_tag.txt").write_text("commit-1\n", encoding="utf-8")
    (ws / "post_audit.py").write_text(
        "import sys\nsys.stderr.write('bug_on_commit_1\\n')\nsys.exit(1)\n", encoding="utf-8",
    )

    recipe_path = ws / "wave_recipe.yaml"
    base_recipe_doc = {
        "schema_version": RECIPE_SCHEMA_V25,
        "study_id": "s-wave",
        "eval_contract_id": "main_v1",
        "arms": [{
            "arm_id": "arm_alpha",
            "stages": [
                {
                    "id": "fit",
                    "role": "fit",
                    "argv": [sys.executable, "fit.py"],
                    "outputs": {"model": "model.json"},
                },
                {
                    "id": "aux_step",
                    "role": "postprocess",
                    "needs": ["fit"],
                    "argv": [sys.executable, "flaky_aux.py"],
                    "outputs": {"aux": "aux.json"},
                },
                {
                    "id": "post_audit",
                    "role": "postprocess",
                    "needs": ["fit", "aux_step"],
                    "inputs": {"model": "stage:fit/model"},
                    "argv": [sys.executable, "post_audit.py", "--bonus", "0.01"],
                    "outputs": {"audit": "audit.json"},
                },
                {
                    "id": "score_main",
                    "role": "score",
                    "needs": ["post_audit"],
                    "inputs": {"audit": "stage:post_audit/audit"},
                    "evaluator_ref": "contract:main_v1",
                },
            ],
        }],
    }
    recipe_path.write_text(yaml.safe_dump(base_recipe_doc, sort_keys=False), encoding="utf-8")
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "commit 1 broken post_audit")
    sha1 = _git(ws, "rev-parse", "HEAD")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.03
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(["start", "s-wave", "--workspace", str(ws), "--json"], client=client)

        # Submit on commit 1 -> fit succeeds (count=1), post_audit fails!
        reps1 = submit_multi_arm(client, base_recipe_doc, workspace=ws)
        att1_id = reps1["arm_alpha"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[att1_id], timeout_s=15.0)
        _chk(fit_counter_file.read_text() == "1", "Expected fit to run once on att1")

        # Advance to Commit 2: fix post_audit.py and bump --bonus in wave_recipe.yaml to 0.05!
        (ws / "commit_tag.txt").write_text("commit-2\n", encoding="utf-8")
        (ws / "post_audit.py").write_text(
            "import json, os, pathlib, sys\n"
            "bonus = float(sys.argv[sys.argv.index('--bonus') + 1])\n"
            "m = json.loads(pathlib.Path(os.environ['LOOPLAB_INPUT_MODEL']).read_text())\n"
            "tag = pathlib.Path('commit_tag.txt').read_text().strip()\n"
            "out = {\n"
            "    'primary_score': round(float(m['base']) + bonus, 4),\n"
            "    'tail_recall': 0.44,\n"
            "    'latency_ms': 8.2,\n"
            "    'post_tag': tag,\n"
            "    'fit_tag': m['fit_tag'],\n"
            "}\n"
            "pathlib.Path(os.environ['LOOPLAB_OUT_DIR'], 'audit.json').write_text(json.dumps(out))\n"
            "pathlib.Path(os.environ['LOOPLAB_METRICS_PATH']).write_text(json.dumps({'bonus_used': bonus}))\n",
            encoding="utf-8",
        )
        base_recipe_doc["arms"][0]["stages"][2]["argv"] = [sys.executable, "post_audit.py", "--bonus", "0.05"]
        recipe_path.write_text(yaml.safe_dump(base_recipe_doc, sort_keys=False), encoding="utf-8")
        _git(ws, "add", ".")
        _git(ws, "commit", "-m", "commit 2 fixed post_audit and recipe")
        sha2 = _git(ws, "rev-parse", "HEAD")
        _chk(sha2 != sha1, "Expected new commit sha2")

        # Run top-level `ll retry-stage` with --from-attempt, --stage, --skip-stage, --from-recipe, --workspace!
        rc_r2, body_r2 = _run_cli([
            "retry-stage",
            "--from-attempt", att1_id,
            "--stage", "post_audit",
            "--skip-stage", "aux_step",
            "--from-recipe", str(recipe_path),
            "--workspace", str(ws),
            "--json",
        ], client=client)
        _chk(rc_r2 == 0, f"ll retry-stage failed: {body_r2}")
        att2_id = body_r2["attempt_id"]
        _chk(body_r2["reused_stages"] == ["fit"], f"Expected fit reused: {body_r2}")
        _chk(body_r2["skipped_stages"] == ["aux_step"], f"Expected aux_step skipped: {body_r2}")
        _chk(sorted(body_r2["retried_stages"]) == ["post_audit", "score_main"], f"Unexpected retried: {body_r2}")

        client.wait(targets=[att2_id], timeout_s=15.0)
        _chk(fit_counter_file.read_text() == "1", "fit must NOT re-execute during retry-stage!")

        snap2 = client.status(study_id="s-wave", detail="full")
        att1_row = next(a for a in snap2["attempts"] if a["attempt_id"] == att1_id)
        att2_row = next(a for a in snap2["attempts"] if a["attempt_id"] == att2_id)
        _chk(att2_row["state"] == "SUCCEEDED", f"Expected att2 SUCCEEDED, got {att2_row}")
        _chk(att2_row["measurement_validity"] == "VALID_OBSERVED", f"Expected VALID_OBSERVED: {att2_row}")
        _chk(abs(float(att2_row["metrics"]["primary_score"]) - 0.47) < 1e-6, f"Expected 0.42+0.05=0.47: {att2_row}")

        # CRITICAL provenance check: attempt-level source_digest & git_head_sha preserved commit 1 (fit),
        # while post_audit's StageSpec.source_ref used commit 2!
        _chk(
            att2_row["source_digest"] == att1_row["source_digest"]
            and att2_row["git_provenance"]["git_head_sha"] == sha1,
            f"Attempt-level fit provenance was overwritten: {att2_row['git_provenance']} vs {sha1}",
        )
        post2_st = next(s for s in snap2["stages"] if s["attempt_id"] == att2_id and s["stage_id"] == "post_audit")
        _chk(
            post2_st["spec"]["source_ref"]["sha256"] != att2_row["source_digest"],
            f"Expected per-stage source_ref on post_audit to differ from attempt fit source_ref: {post2_st}",
        )
        _chk(
            att2_row["plan"]["downstream_source_provenance"]["git_provenance"]["git_head_sha"] == sha2,
            f"Missing downstream_source_provenance sha2 in attempt.plan: {att2_row['plan']}",
        )

        # Finish study s-wave using friendly `ll finish s-wave` (NO --intent flag required!)
        rc_fin, body_fin = _run_cli(["finish", "s-wave", "--summary", "Wave done", "--json"], client=client)
        _chk(rc_fin == 0, f"Friendly ll finish without --intent failed: {body_fin}")
        client.wait(targets=["s-wave"], timeout_s=5.0)

        # Advance to Commit 3: run --only-stage post_audit with --allow-completed-study on COMPLETED study!
        (ws / "commit_tag.txt").write_text("commit-3\n", encoding="utf-8")
        _git(ws, "add", "commit_tag.txt")
        _git(ws, "commit", "-m", "commit 3 post-only diagnostic")

        rc_r3, body_r3 = _run_cli([
            "retry-stage",
            "--from-attempt", att2_id,
            "--stage", "post_audit",
            "--only-stage",
            "--allow-completed-study",
            "--with-spec", json.dumps({"argv": [sys.executable, "post_audit.py", "--bonus", "0.09"]}),
            "--workspace", str(ws),
            "--json",
        ], client=client)
        _chk(rc_r3 == 0, f"retry-stage --allow-completed-study --only-stage failed: {body_r3}")
        att3_id = body_r3["attempt_id"]
        _chk(body_r3["retried_stages"] == ["post_audit"], f"Expected strictly post_audit retried: {body_r3}")
        _chk(sorted(body_r3["reused_stages"]) == ["fit", "score_main"], f"Expected fit & score_main reused: {body_r3}")

        client.wait(targets=[att3_id], timeout_s=15.0)
        _chk(fit_counter_file.read_text() == "1", "fit must still have run strictly once!")
        snap3 = client.status(study_id="s-wave", detail="full")
        att3_row = next(a for a in snap3["attempts"] if a["attempt_id"] == att3_id)
        _chk(
            att3_row["state"] == "SUCCEEDED" and att3_row["measurement_validity"] == "VALID_OBSERVED",
            f"Expected SUCCEEDED + VALID_OBSERVED preserved from reused score_main: {att3_row}",
        )

        # Cross-study --into-study reuse into a brand-new OPEN study s-wave-followup!
        _run_cli(["start", "s-wave-followup", "--workspace", str(ws), "--json"], client=client)
        rc_r4, body_r4 = _run_cli([
            "retry-stage",
            "--from-attempt", att2_id,
            "--into-study", "s-wave-followup",
            "--stage", "post_audit",
            "--with-spec", json.dumps({"argv": [sys.executable, "post_audit.py", "--bonus", "0.08"]}),
            "--workspace", str(ws),
            "--json",
        ], client=client)
        _chk(rc_r4 == 0, f"Cross-study --into-study retry-stage failed: {body_r4}")
        att4_id = body_r4["attempt_id"]
        client.wait(targets=[att4_id], timeout_s=15.0)
        snap4 = client.status(study_id="s-wave-followup", detail="full")
        att4_row = next(a for a in snap4["attempts"] if a["attempt_id"] == att4_id)
        _chk(
            att4_row["state"] == "SUCCEEDED" and abs(float(att4_row["metrics"]["primary_score"]) - 0.50) < 1e-6,
            f"Cross-study retry-stage unexpected result: {att4_row}",
        )


def test_v270_headless_pipeline_server_verdict_evaluate_runs_and_compare_gate_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "1")
    state_dir = tmp_path / "daemon_state"
    ws = tmp_path / "ws"
    empty_client_cwd = tmp_path / "empty_client_cwd"
    empty_client_cwd.mkdir()
    _init_project_repo(ws)

    (ws / "emit_audit.py").write_text(
        "import json, os, pathlib, sys\n"
        "sc = float(sys.argv[1])\n"
        "tr = float(sys.argv[2])\n"
        "obj = {'primary_score': sc, 'tail_recall': tr, 'latency_ms': 8.4}\n"
        "if len(sys.argv) > 3:\n"
        "    obj['extra_diag'] = float(sys.argv[3])\n"
        "pathlib.Path(os.environ['LOOPLAB_OUT_DIR'], 'audit.json').write_text(json.dumps(obj))\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "add emit_audit")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.03
        runtime.supervisor.start()
        auth = HeaderAuth(owners={"owner-secret": runtime.owner})
        # Headless `ll serve` app (create_http_app), NOT `ll ui`!
        app = runtime.create_http_app(auth=auth)
        inproc_client = LoopLabClient(runtime.service, runtime.owner)

        _run_cli(["start", "s-ergo", "--workspace", str(ws), "--json"], client=inproc_client)
        reps = submit_multi_arm(
            inproc_client,
            {
                "schema_version": RECIPE_SCHEMA_V25,
                "study_id": "s-ergo",
                "eval_contract_id": "main_v1",
                "arms": [
                    {
                        "arm_id": "ctrl_arm",
                        "stages": [
                            {
                                "id": "audit",
                                "role": "postprocess",
                                "argv": [sys.executable, "emit_audit.py", "0.40", "0.39"],
                                "outputs": {"audit": "audit.json"},
                            },
                            {
                                "id": "score",
                                "role": "score",
                                "needs": ["audit"],
                                "inputs": {"audit": "stage:audit/audit"},
                                "evaluator_ref": "contract:main_v1",
                            },
                        ],
                    },
                    {
                        "arm_id": "cand_win",
                        "stages": [
                            {
                                "id": "audit",
                                "role": "postprocess",
                                "argv": [sys.executable, "emit_audit.py", "0.45", "0.43", "1.0"],
                                "outputs": {"audit": "audit.json"},
                            },
                            {
                                "id": "score",
                                "role": "score",
                                "needs": ["audit"],
                                "inputs": {"audit": "stage:audit/audit"},
                                "evaluator_ref": "contract:main_v1",
                            },
                        ],
                    },
                ],
            },
            workspace=ws,
        )
        ctrl_aid = reps["ctrl_arm"].body["response"]["attempt"]["attempt_id"]
        cand_aid = reps["cand_win"].body["response"]["attempt"]["attempt_id"]
        inproc_client.wait(targets=[ctrl_aid], timeout_s=15.0)
        inproc_client.wait(targets=[cand_aid], timeout_s=15.0)

        # 1. Headless create_http_app serves /api/pipeline, /api/overview, and POST /api/verdict/evaluate!
        monkeypatch.chdir(empty_client_cwd)
        monkeypatch.delenv("LOOPLAB_STATE_DIR", raising=False)
        with TestClient(app) as tc:
            headers = {OWNER_HEADER: "owner-secret"}
            pipe_res = tc.get("/api/pipeline", params={"study_id": "s-ergo"}, headers=headers)
            _chk(pipe_res.status_code == 200 and "shelves" in pipe_res.json(), f"/api/pipeline failed: {pipe_res.text}")

            ov_res = tc.get("/api/overview", params={"study_id": "s-ergo"}, headers=headers)
            _chk(ov_res.status_code == 200 and "meter" in ov_res.json(), f"/api/overview failed: {ov_res.text}")

            v_res = tc.post(
                "/api/verdict/evaluate",
                headers=headers,
                json={
                    "attempt_ref": cand_aid,
                    "study_id": "s-ergo",
                    "vs": ctrl_aid,
                    "record": True,
                    "gate_spec": {
                        "gate_id": "prod_gate",
                        "blocks": [
                            {
                                "id": "LayerA",
                                "checks": [
                                    {
                                        "id": "G1_score",
                                        "expr": "metrics.primary_score >= baseline.primary_score + 0.02",
                                    },
                                ],
                            },
                            {
                                "id": "LayerB",
                                "checks": [
                                    {"id": "G2_tail", "expr": "metrics.tail_recall >= 0.40"},
                                ],
                            },
                        ],
                    },
                },
            )
            _chk(v_res.status_code == 200, f"POST /api/verdict/evaluate failed: {v_res.text}")
            v_body = v_res.json()
            _chk(
                v_body["recorded_verdict"] is True and v_body["decision"] == "GO",
                f"Expected recorded GO verdict from server endpoint, got {v_body}",
            )
            rcpt_sha = v_body["gate_receipt_ref"]
            # Receipt MUST exist in server CAS and zero stray .looplab created in empty_client_cwd!
            _chk(
                runtime.artifacts.verify(ArtifactRef(rcpt_sha), runtime.owner).verified,
                "Server CAS missing gate_receipt_ref!",
            )
            _chk(not (empty_client_cwd / ".looplab").exists(), "Stray .looplab directory created in client CWD!")

        # 2. `ll runs` (table and --json)
        rc_runs_tbl, runs_tbl = _run_cli(["runs", "s-ergo"], client=inproc_client)
        _chk(
            rc_runs_tbl == 0 and "ctrl_arm" in runs_tbl and "cand_win" in runs_tbl and "VALID_OBSERVED" in runs_tbl,
            f"Unexpected ll runs table output:\n{runs_tbl}",
        )
        rc_runs_js, runs_js = _run_cli(["runs", "--study", "s-ergo", "--json"], client=inproc_client)
        _chk(
            rc_runs_js == 0 and runs_js["schema"] == "looplab.runs/v1" and runs_js["count"] == 2,
            f"Bad runs JSON: {runs_js}",
        )

        # 3. `ll compare --format gate-matrix --out <file>` and `--metrics`
        matrix_out = tmp_path / "gate_matrix.md"
        rc_cmp, cmp_txt = _run_cli([
            "compare",
            "--study", "s-ergo",
            "--vs", "ctrl_arm",
            "--gate", "prod_gate",
            "--workspace", str(ws),
            "--format", "gate-matrix",
            "--out", str(matrix_out),
        ], client=inproc_client)
        _chk(rc_cmp == 0 and matrix_out.is_file(), f"ll compare --format gate-matrix failed: {cmp_txt}")
        saved_md = matrix_out.read_text(encoding="utf-8")
        _chk(
            "LayerA" in saved_md
            and "G1_score" in saved_md
            and "**`PASS`**" in saved_md
            and "0.4500 (+0.0500)" in saved_md,
            f"Gate matrix markdown missing expected clauses/deltas:\n{saved_md}",
        )

        rc_sub_m, sub_m_js = _run_cli([
            "compare", "--study", "s-ergo", "--metrics", "primary_score,latency_ms", "--json",
        ], client=inproc_client)
        _chk(
            rc_sub_m == 0 and sub_m_js["metrics"] == ["primary_score", "latency_ms"],
            f"ll compare --metrics filtering failed: {sub_m_js}",
        )
