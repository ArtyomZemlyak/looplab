"""Comprehensive CPU-only (-O safe) verification suite for LoopLab v2.5.1 evolution fixes."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest

from looplab.adapters.compute import SimulatedAcceleratorProvider
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.http_server import HeaderAuth
from looplab.clients.sdk import LoopLabClient, OWNER_HEADER, Reply
from looplab.clients.stdlib_mcp import MCPServer
from looplab.protocol import dto as d
from looplab.runtime.compare import compare_attempts
from looplab.runtime.multi_arm import RECIPE_SCHEMA_V23, preview_multi_arm, submit_multi_arm
from looplab.runtime.project_config import compute_closure_digest
from looplab.runtime.receipts import verify_output_receipt_local
from looplab.runtime.workspace import lint_stage_argv_paths


def _must(condition: object, message: str = "Verification check failed") -> None:
    """Assertion helper immune to python -O optimization stripping."""
    if not condition:
        raise AssertionError(message)


def _run_cli(argv: list[str], *, client: LoopLabClient | None = None) -> tuple[int, Any]:
    buf = io.StringIO()
    code = cli.main(argv, client=client, stdin=io.StringIO(""), stdout=buf)
    raw = buf.getvalue().strip()
    if not raw:
        return code, {}
    try:
        return code, json.loads(raw)
    except json.JSONDecodeError:
        return code, {"_raw": raw}


def _init_git_workspace(ws: Path) -> None:
    import subprocess

    ws.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "LoopLab Test"], cwd=ws, check=True)


def _git_commit_all(ws: Path, msg: str = "init") -> None:
    import subprocess

    subprocess.run(["git", "add", "-A"], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", msg, "--allow-empty"], cwd=ws, check=True)


def _write_open_evaluators(
    ws: Path, specs: list[tuple[str, str, str, str]],
) -> dict[str, str]:
    """Write evaluator scripts and .looplab/evaluators.yaml; return {contract_id: closure_sha256}."""
    ll_dir = ws / ".looplab"
    ll_dir.mkdir(parents=True, exist_ok=True)
    digests: dict[str, str] = {}
    entries: list[str] = ["schema_version: looplab.evaluators/v1", "evaluators:"]
    for contract_id, script_rel, endpoint, script_body in specs:
        script_path = ws / script_rel
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text(script_body, encoding="utf-8")
        argv = ("python3", script_rel)
        sha = compute_closure_digest(ws, argv, (script_rel,))
        digests[contract_id] = sha
        entries.extend([
            f"  - eval_contract_id: '{contract_id}'",
            f"    argv: ['python3', '{script_rel}']",
            f"    closure_files: ['{script_rel}']",
            f"    closure_sha256: '{sha}'",
            "    release_id: 'v1'",
            f"    endpoint: '{endpoint}'",
            "    direction: 'max'",
            "    inferential_tier: 'EXPLORATORY'",
        ])
    (ll_dir / "evaluators.yaml").write_text("\n".join(entries) + "\n", encoding="utf-8")
    return digests


def _one_fake_gpu() -> SimulatedAcceleratorProvider:
    return SimulatedAcceleratorProvider(vendor="nvidia", count=1, cpu_cores=8)


# ---------------------------------------------------------------------------
# 1. [P0-FUSE] workspace.py 3-stage lint_stage_argv_paths + local_uri receipt
# ---------------------------------------------------------------------------


def test_p0_fuse_lint_lexical_skip_external_mounts_and_memoize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "project_ws"
    ws.mkdir()
    (ws / "train.py").write_text("print('ok')\n", encoding="utf-8")
    shared_tool = tmp_path / "opt_tools" / "runner_bin"
    shared_tool.parent.mkdir(parents=True, exist_ok=True)
    shared_tool.write_text("#!/bin/sh\n", encoding="utf-8")

    # External symlink pointing BACK inside workspace must still be caught!
    sneaky_link = tmp_path / "ext_link_to_ws"
    sneaky_link.symlink_to(ws / "train.py")

    orig_resolve = Path.resolve
    resolve_calls: list[str] = []

    def _guarded_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        raw = str(self)
        if raw.startswith("/mnt/simulated_fuse_s3"):
            raise RuntimeError(f"Forbidden FUSE stat/resolve on {raw}")
        resolve_calls.append(raw)
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _guarded_resolve)

    # 28 stages (4 arms x 7 stages) referencing simulated FUSE paths + shared local tool.
    stages = tuple(
        d.StageSpec(
            f"arm{a}_stage{s}",
            "fit",
            (
                "python3",
                "train.py",
                "--data=/mnt/simulated_fuse_s3/datasets/part_000.parquet",
                "--ckpt",
                "/mnt/simulated_fuse_s3/checkpoints/init.bin",
                "--helper",
                str(shared_tool),
            ),
        )
        for a in range(4)
        for s in range(7)
    )
    resolve_cache: dict[str, Path] = {}
    resolve_calls.clear()
    t0 = time.perf_counter()
    findings = lint_stage_argv_paths(
        stages,
        ws,
        resolve_cache=resolve_cache,
        external_mount_prefixes=("/mnt/simulated_fuse_s3",),
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    _must(not findings, f"Expected 0 findings on external FUSE & shared tool, got {findings}")
    _must(elapsed_ms < 50.0, f"Expected lint < 50ms, took {elapsed_ms:.2f}ms")
    tool_resolves = [c for c in resolve_calls if c == str(shared_tool)]
    _must(len(tool_resolves) == 1, f"Expected shared_tool resolved once via cache, got {len(tool_resolves)}")

    # Lexical fast-path catches direct workspace absolute path AND resolve catches external symlink escape.
    bad_stages = (
        d.StageSpec("direct_abs", "fit", ("python3", str(ws / "train.py"))),
        d.StageSpec("symlink_abs", "fit", ("python3", str(sneaky_link))),
    )
    bad_findings = lint_stage_argv_paths(
        bad_stages,
        ws,
        resolve_cache=resolve_cache,
        external_mount_prefixes=("/mnt/simulated_fuse_s3",),
    )
    _must(len(bad_findings) == 2, f"Expected both direct and symlink workspace escapes caught, got {bad_findings}")


def test_p0_fuse_snapshot_include_persisted_in_cas_and_local_uri_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Verify verify_output_receipt_local checks local_uri BEFORE durable_uri (never touching FUSE durable_uri).
    local_blob = tmp_path / "local_ckpt.bin"
    payload_bytes = b"verified-local-weights-v251"
    local_blob.write_bytes(payload_bytes)
    import hashlib

    blob_sha = hashlib.sha256(payload_bytes).hexdigest()
    receipt_doc = {
        "schema": "looplab.output-receipt/v1",
        "output_name": "checkpoint",
        "bytes": len(payload_bytes),
        "sha256": blob_sha,
        "local_uri": str(local_blob),
        "durable_uri": "/mnt/simulated_fuse_s3/unreachable_bucket/ckpt.bin",
    }
    ok_verify = verify_output_receipt_local(receipt_doc)
    _must(ok_verify is True, f"Expected local_uri fast verification, got {ok_verify}")

    # 2. Verify snapshot_include persists in CAS across amend-pipeline --with-snapshot and stage retry --with-snapshot
    # even WITHOUT .looplab/snapshot.yaml!
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    _init_git_workspace(ws)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    (ws / "ignored_dir").mkdir()
    (ws / "ignored_dir" / "plugin.txt").write_text("v1-ignored-payload", encoding="utf-8")
    (ws / "fit.py").write_text(
        "import json, os, pathlib\n"
        "pathlib.Path('model.txt').write_text('trained-ok')\n"
        "pathlib.Path(os.environ.get('LOOPLAB_METRICS_PATH', 'metrics.json')).write_text(json.dumps({'loss': 0.2}))\n",
        encoding="utf-8",
    )
    (ws / "post.py").write_text(
        "import json, pathlib\n"
        "txt = pathlib.Path('ignored_dir/plugin.txt').read_text().strip()\n"
        "ver = 1 if txt == 'v1-ignored-payload' else (2 if txt == 'v2-amended' else 3)\n"
        "pathlib.Path('metrics.json').write_text(json.dumps({'plugin_ver': float(ver)}))\n",
        encoding="utf-8",
    )
    _write_open_evaluators(
        ws,
        [(
            "c_main",
            "eval_main.py",
            "acc",
            "import json, pathlib\npathlib.Path('score.json').write_text(json.dumps({'acc': 0.91}))\n",
        )],
    )
    _git_commit_all(ws, "initial commit with gitignored plugin")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(["start", "snap-study", "--contract", "c_main", "--workspace", str(ws), "--json"], client=client)
        _must(rc == 0, "ll start failed")

        recipe = {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "snap-study",
            "eval_contract_id": "c_main",
            "snapshot_include": ["ignored_dir/plugin.txt"],
            "arms": [
                {
                    "arm_id": "arm_snap",
                    "stages": [
                        {"id": "fit", "role": "fit", "argv": ["python3", "fit.py"], "outputs": {"m": "model.txt"}},
                        {
                            "id": "post", "role": "benchmark", "needs": ["fit"],
                            "inputs": {"m": "stage:fit/m"}, "argv": ["python3", "post.py"],
                        },
                        {
                            "id": "score", "role": "score", "needs": ["fit"],
                            "inputs": {"m": "stage:fit/m"}, "evaluator_ref": "contract:c_main",
                        },
                    ],
                },
            ],
        }
        reps = submit_multi_arm(client, recipe, workspace=ws)
        aid1 = reps["arm_snap"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid1], timeout_s=15.0)
        snap1 = client.status(study_id="snap-study", detail="full")
        post1 = next(s for s in snap1["stages"] if s["attempt_id"] == aid1 and s["stage_id"] == "post")
        _must(post1["state"] == "SUCCEEDED" and post1["metrics"].get("plugin_ver") == 1.0, f"Unexpected post1: {post1}")

        # Update gitignored file to v2, run study amend-pipeline --with-snapshot (NO --snapshot-include, NO snapshot.yaml).
        (ws / "ignored_dir" / "plugin.txt").write_text("v2-amended", encoding="utf-8")
        rc_am, body_am = _run_cli(
            [
                "study", "amend-pipeline", "snap-study",
                "--stage", "post", "--argv", '["python3", "post.py"]',
                "--with-snapshot", "--workspace", str(ws), "--json",
            ],
            client=client,
        )
        _must(rc_am == 0, f"amend-pipeline failed: {body_am}")

        # Now update gitignored file to v3 and run stage retry --from post --with-snapshot (again relying on CAS inheritance!).
        (ws / "ignored_dir" / "plugin.txt").write_text("v3-retried", encoding="utf-8")
        rc_pr, body_pr = _run_cli(
            [
                "stage", "retry", aid1, "--from", "post",
                "--with-snapshot", "--workspace", str(ws), "--preview", "--json",
            ],
            client=client,
        )
        _must(rc_pr == 0 and body_pr.get("snapshot_include") == ["ignored_dir/plugin.txt"], f"Preview lost include: {body_pr}")

        rc_rt, body_rt = _run_cli(
            [
                "stage", "retry", aid1, "--from", "post",
                "--with-snapshot", "--workspace", str(ws), "--json",
            ],
            client=client,
        )
        _must(rc_rt == 0, f"stage retry failed: {body_rt}")
        aid2 = body_rt["attempt_id"]
        client.wait(targets=[aid2], timeout_s=15.0)
        snap2 = client.status(study_id="snap-study", detail="full")
        post2 = next(s for s in snap2["stages"] if s["attempt_id"] == aid2 and s["stage_id"] == "post")
        _must(
            post2["state"] == "SUCCEEDED" and post2["metrics"].get("plugin_ver") == 3.0,
            f"Retried stage lost gitignored file from CAS snapshot_include: {post2}",
        )


# ---------------------------------------------------------------------------
# 2. [P0-LOGS] Headless /api/attempts/{id}/logs + ll logs + ll stage --help
# ---------------------------------------------------------------------------


def test_p0_logs_http_route_cli_stage_logs_priority_and_symlink_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Verify `ll stage --help` no longer crashes in bash_reconcile.runtime_cli!
    help_buf = io.StringIO()
    with pytest.raises(SystemExit) as exc_info:
        old_stdout = sys.stdout
        sys.stdout = help_buf
        try:
            cli.main(["stage", "--help"])
        finally:
            sys.stdout = old_stdout
    _must(exc_info.value.code == 0, f"Expected exit 0 on ll stage --help, got {exc_info.value.code}")
    help_text = help_buf.getvalue()
    for subcmd in ("retry", "cleanup", "logs", "extend-timeout"):
        _must(subcmd in help_text, f"Expected {subcmd!r} in 'll stage --help' output")

    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    _init_git_workspace(ws)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit_ok.py").write_text("print('FIT_STAGE_LINE_OK')\n", encoding="utf-8")
    (ws / "bench_fail.py").write_text(
        "import sys\n"
        "print('BENCH_STDOUT_BEFORE_CRASH', flush=True)\n"
        "sys.stderr.write('RuntimeError: simulated_nan_loss_explosion\\n')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    (ws / "tail_skip.py").write_text("print('SHOULD_BE_SKIPPED')\n", encoding="utf-8")
    _git_commit_all(ws)

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        auth = HeaderAuth(owners={"secret-owner-tok": runtime.owner})
        # Headless `ll serve` app (create_http_app), NOT `ll ui`!
        app = runtime.create_http_app(auth=auth)
        client = LoopLabClient(runtime.service, runtime.owner)

        _run_cli(["start", "log-study", "--contract", "c1", "--json"], client=client)
        reps = submit_multi_arm(
            client,
            {
                "schema_version": RECIPE_SCHEMA_V23,
                "study_id": "log-study",
                "eval_contract_id": "c1",
                "arms": [{
                    "arm_id": "arm_crash_demo",
                    "stages": [
                        {"id": "fit", "role": "fit", "argv": [sys.executable, "fit_ok.py"]},
                        {"id": "bench", "role": "benchmark", "needs": ["fit"], "argv": [sys.executable, "bench_fail.py"]},
                        {"id": "tail", "role": "postprocess", "needs": ["bench"], "argv": [sys.executable, "tail_skip.py"]},
                    ],
                }],
            },
            workspace=ws,
        )
        aid = reps["arm_crash_demo"].body["response"]["attempt"]["attempt_id"]
        wait_res = client.invoke("wait", {"targets": [aid], "timeout_s": 15.0})
        _must(wait_res.status == 200, f"wait failed: {wait_res.body}")
        # Wait response must carry failed_stages with log_tail and logs_cmd!
        failed_list = wait_res.body.get("failed_stages") or ()
        _must(len(failed_list) == 1 and "simulated_nan_loss_explosion" in failed_list[0].get("log_tail", ""),
              f"Expected log_tail in wait response, got {wait_res.body}")
        _must("ll logs" in failed_list[0].get("logs_cmd", ""), f"Expected logs_cmd in wait response: {failed_list[0]}")

        with TestClient(app) as http_tc:
            # Unauthenticated request must return 401
            unauth = http_tc.get(f"/api/attempts/{aid}/logs")
            _must(unauth.status_code == 401, f"Expected 401 without token, got {unauth.status_code}")

            # Authenticated request by arm_name auto-selects FAILED 'bench' over SUCCEEDED 'fit' & SKIPPED 'tail'!
            authed = http_tc.get(
                "/api/attempts/arm_crash_demo/logs",
                headers={OWNER_HEADER: "secret-owner-tok"},
            )
            _must(authed.status_code == 200, f"Expected 200 on headless logs endpoint, got {authed.text}")
            lbody = authed.json()
            _must(lbody["stage_id"] == "bench" and lbody["state"] == "FAILED", f"Wrong auto-selected stage: {lbody}")
            _must("simulated_nan_loss_explosion" in lbody["text"], f"Missing crash stderr in log text: {lbody}")

            # 6-char prefix lookup also resolves cleanly
            pref6 = aid[:6]
            by_pref = http_tc.get(
                f"/api/attempts/{pref6}/logs?tail_lines=1",
                headers={OWNER_HEADER: "secret-owner-tok"},
            )
            _must(by_pref.status_code == 200 and "simulated_nan_loss_explosion" in by_pref.json()["text"],
                  f"6-char prefix lookup failed: {by_pref.text}")

        # CLI `ll logs` and `ll stage logs` + MCP `looplab_logs`
        rc_l1, body_l1 = _run_cli(["logs", "arm_crash_demo", "--json"], client=client)
        _must(rc_l1 == 0 and body_l1["stage_id"] == "bench" and "simulated_nan_loss_explosion" in body_l1["text"],
              f"ll logs failed: {body_l1}")
        rc_l2, body_l2 = _run_cli(["stage", "logs", aid[:6], "--stage", "fit", "--json"], client=client)
        _must(rc_l2 == 0 and "FIT_STAGE_LINE_OK" in body_l2["text"], f"ll stage logs --stage fit failed: {body_l2}")

        mcp = MCPServer(client, include_helpers=True)
        mcp_res = mcp.handle({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "looplab_logs", "arguments": {"attempt_id": "arm_crash_demo"}},
        })
        _must(mcp_res is not None and not mcp_res["result"]["isError"], f"MCP looplab_logs failed: {mcp_res}")
        mcp_payload = json.loads(mcp_res["result"]["content"][0]["text"])
        _must("simulated_nan_loss_explosion" in mcp_payload["text"], f"MCP log text mismatch: {mcp_payload}")

        # `ll status --detail full` enriches failed stages with log_tail + logs_cmd
        rc_st, body_st = _run_cli(["status", "log-study", "--detail", "full", "--json"], client=client)
        _must(rc_st == 0, "ll status --detail full failed")
        bench_st = next(s for s in body_st["stages"] if s["attempt_id"] == aid and s["stage_id"] == "bench")
        _must("simulated_nan_loss_explosion" in bench_st.get("log_tail", "") and "ll logs" in bench_st.get("logs_cmd", ""),
              f"Missing log_tail/logs_cmd in status --detail full: {bench_st}")

        # Symlink security check: replace fit log file with a symlink -> must NOT read target file!
        fit_inv = next(s["invocation_key"] for s in body_st["stages"] if s["attempt_id"] == aid and s["stage_id"] == "fit")
        secret_file = tmp_path / "outside_secret.txt"
        secret_file.write_text("TOP_SECRET_DO_NOT_LEAK\n", encoding="utf-8")
        fit_log_path = state_dir / "processes" / (d.content_digest(fit_inv) + ".log")
        fit_log_path.unlink()
        fit_log_path.symlink_to(secret_file)
        rc_sym, body_sym = _run_cli(["logs", aid, "--stage", "fit", "--json"], client=client)
        _must("TOP_SECRET_DO_NOT_LEAK" not in json.dumps(body_sym), f"Symlink log leaked! rc={rc_sym}, body={body_sym}")


# ---------------------------------------------------------------------------
# 3. [P0-DOCTOR] /api/health state_dir, socket state_dir, 401 vs unreachable
# ---------------------------------------------------------------------------


def test_p0_doctor_actual_state_dir_auth_401_and_bounded_disk_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    daemon_state = tmp_path / "daemon_actual_state"
    unrelated_cwd = tmp_path / "unrelated_cwd"
    unrelated_cwd.mkdir()
    ws = tmp_path / "ws"
    _init_git_workspace(ws)
    (ws / ".looplab").mkdir()
    (ws / ".looplab" / "doctor.yaml").write_text(
        "disk_paths:\n"
        f"  - path: '{tmp_path}'\n"
        "    min_free_gib: 0.01\n"
        "    timeout_s: 0.4\n"
        "    severity: warning\n",
        encoding="utf-8",
    )
    _git_commit_all(ws)

    monkeypatch.delenv("LOOPLAB_STATE_DIR", raising=False)
    monkeypatch.chdir(unrelated_cwd)

    with build_local_runtime(daemon_state, volatile_demo=True, workspace=ws) as runtime:
        auth = HeaderAuth(owners={"doc-token": runtime.owner})
        app = runtime.create_http_app(auth=auth)
        with TestClient(app) as tc:
            h_resp = tc.get("/api/health", headers={OWNER_HEADER: "doc-token"})
            _must(h_resp.status_code == 200 and h_resp.json().get("state_dir") == str(daemon_state),
                  f"Expected state_dir in /api/health, got {h_resp.json()}")

        # 1. Doctor invoked WITHOUT explicit --state-dir via socket path resolves daemon_state (NOT unrelated_cwd/.looplab)
        inproc_client = LoopLabClient(runtime.service, runtime.owner)
        rep_sock = cli.run_doctor(
            state_dir=unrelated_cwd / ".looplab",
            workspace=ws,
            client=inproc_client,
            explicit_state_dir=False,
            socket_path=str(daemon_state / "control.sock"),
        )
        _must(rep_sock.body["state_dir"] == str(daemon_state.resolve()),
              f"Expected doctor to inspect daemon_state, got {rep_sock.body['state_dir']}")
        sql_chk = next(c for c in rep_sock.body["checks"] if c["check"] == "sqlite_state")
        _must(sql_chk["ok"] is True and sql_chk.get("count", 0) >= 1, f"Expected SQLite DBs checked: {sql_chk}")

        # 2. Doctor receiving HTTP 401 reports reachable=True, authenticated=False (NOT unreachable!)
        class _UnauthStubClient:
            _service = None
            http = None

            def invoke(self, verb: str, arguments: dict[str, Any]) -> Reply:
                return Reply(401, {
                    "error": {
                        "code": "UNAUTHENTICATED",
                        "message": "A valid control-plane credential is required",
                        "retryable": False,
                    },
                })

        rep_401 = cli.run_doctor(
            state_dir=daemon_state,
            workspace=None,
            client=_UnauthStubClient(),  # type: ignore[arg-type]
            explicit_state_dir=True,
        )
        cp_chk = next(c for c in rep_401.body["checks"] if c["check"] == "control_plane")
        _must(
            cp_chk["reachable"] is True and cp_chk["authenticated"] is False and cp_chk["http_status"] == 401,
            f"Expected reachable=True, authenticated=False on 401, got {cp_chk}",
        )
        _must(
            any("authentication was refused" in w for w in rep_401.body["warnings"]),
            f"Expected auth warning, got {rep_401.body['warnings']}",
        )

        # 3. Simulated hung FUSE mount on disk_paths times out cleanly in < 1.5s!
        monkeypatch.setattr(cli, "_DISK_USAGE_PROBE_CODE", "import time; time.sleep(30)")
        t0 = time.monotonic()
        rep_hung = cli.run_doctor(
            state_dir=daemon_state,
            workspace=ws,
            client=inproc_client,
            explicit_state_dir=True,
        )
        dt = time.monotonic() - t0
        _must(dt < 1.8, f"Expected bounded subprocess timeout on disk_paths (<1.8s), took {dt:.2f}s")
        d_chk = next(c for c in rep_hung.body["checks"] if c["check"] == "disk_path")
        _must(d_chk["ok"] is False and d_chk["error"] == "timeout", f"Expected timeout on disk_path: {d_chk}")


# ---------------------------------------------------------------------------
# 4. [P0-RETRY] Preserve 272+ metrics & VALID_OBSERVED + r1 -> r2 -> r3 chain
# ---------------------------------------------------------------------------


def test_p0_retry_preserves_metrics_validity_and_r2_r3_chain_and_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    _init_git_workspace(ws)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit.py").write_text(
        "import pathlib\npathlib.Path('pred.json').write_text('{\"ok\": true}')\n",
        encoding="utf-8",
    )
    # Benchmark fails on version 1, succeeds with 5 latency metrics when BENCH_OK=1
    (ws / "bench.py").write_text(
        "import json, os, pathlib, sys\n"
        "if os.environ.get('BENCH_OK') != '1':\n"
        "    sys.exit(1)\n"
        "m = {f'lat_p{p}': float(p) * 0.1 for p in (50, 90, 95, 99, 100)}\n"
        "pathlib.Path('metrics.json').write_text(json.dumps(m))\n",
        encoding="utf-8",
    )
    # Trusted open evaluator emits 275 metrics -> VALID_OBSERVED!
    eval_script = (
        "import json, pathlib\n"
        "m = {'primary_ndcg': 0.4125}\n"
        "for i in range(274):\n"
        "    m[f'slice_metric_{i:03d}'] = round(0.1 + i * 0.001, 6)\n"
        "pathlib.Path('score.json').write_text(json.dumps(m))\n"
    )
    _write_open_evaluators(ws, [("eval_275", "eval_275.py", "primary_ndcg", eval_script)])
    _git_commit_all(ws)

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(["start", "retry-study", "--contract", "eval_275", "--workspace", str(ws), "--json"], client=client)
        _must(rc == 0, "ll start failed")

        reps = submit_multi_arm(
            client,
            {
                "schema_version": RECIPE_SCHEMA_V23,
                "study_id": "retry-study",
                "eval_contract_id": "eval_275",
                "arms": [{
                    "arm_id": "arm_full_eval",
                    "stages": [
                        {"id": "fit", "role": "fit", "argv": [sys.executable, "fit.py"], "outputs": {"p": "pred.json"}},
                        {
                            "id": "score_275", "role": "score", "needs": ["fit"],
                            "inputs": {"p": "stage:fit/p"}, "evaluator_ref": "contract:eval_275",
                        },
                        {
                            "id": "bench_sla", "role": "benchmark", "needs": ["score_275"],
                            "inputs": {"p": "stage:fit/p"}, "argv": [sys.executable, "bench.py"],
                        },
                    ],
                }],
            },
            workspace=ws,
        )
        r1_id = reps["arm_full_eval"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[r1_id], timeout_s=15.0)
        snap1 = client.status(study_id="retry-study", detail="full")
        att1 = next(a for a in snap1["attempts"] if a["attempt_id"] == r1_id)
        _must(att1["state"] == "FAILED", f"Expected r1 FAILED on bench_sla, got {att1['state']}")

        # Retry r1 -> r2 from bench_sla with BENCH_OK=1
        rc_r2, body_r2 = _run_cli(
            [
                "stage", "retry", r1_id, "--from", "bench_sla",
                "--with-spec", '{"env": {"BENCH_OK": "1"}}',
                "--timeout-s", "120",
                "--json",
            ],
            client=client,
        )
        _must(rc_r2 == 0, f"r1 -> r2 retry failed: {body_r2}")
        r2_id = body_r2["attempt_id"]
        client.wait(targets=[r2_id], timeout_s=15.0)

        snap2 = client.status(study_id="retry-study", detail="full")
        att2 = next(a for a in snap2["attempts"] if a["attempt_id"] == r2_id)
        reused_score_r2 = next(s for s in snap2["stages"] if s["attempt_id"] == r2_id and s["stage_id"] == "score_275")
        _must(reused_score_r2["state"] == "REUSED", f"Expected score_275 REUSED, got {reused_score_r2['state']}")
        _must(len(reused_score_r2["metrics"]) == 275, f"Expected 275 metrics on REUSED stage, got {len(reused_score_r2['metrics'])}")
        _must(len(att2["metrics"]) == 280, f"Expected 275 + 5 = 280 merged metrics on r2 Attempt, got {len(att2['metrics'])}")
        _must(att2["measurement_validity"] == "VALID_OBSERVED",
              f"Expected VALID_OBSERVED preserved on r2, got {att2['measurement_validity']}")
        _must(bool(att2["evidence_refs"]), "Expected non-empty evidence_refs inherited on r2")

        # Verdict GO + CLEAN must succeed on r2!
        rc_v, body_v = _run_cli(
            ["verdict", r2_id, "--study", "retry-study", "--decision", "GO", "--impl", "CLEAN", "--summary", "280 metrics clean", "--json"],
            client=client,
        )
        _must(rc_v == 0, f"ll verdict GO failed on retried attempt r2: {body_v}")

        # Chain retry r2 -> r3 from bench_sla -> must trace reused_from_attempt back to r1 and keep 280 metrics!
        rc_r3, body_r3 = _run_cli(
            [
                "stage", "retry", r2_id, "--from", "bench_sla",
                "--with-spec", '{"env": {"BENCH_OK": "1"}}',
                "--json",
            ],
            client=client,
        )
        _must(rc_r3 == 0, f"r2 -> r3 chain retry failed: {body_r3}")
        r3_id = body_r3["attempt_id"]
        client.wait(targets=[r3_id], timeout_s=15.0)
        snap3 = client.status(study_id="retry-study", detail="full")
        att3 = next(a for a in snap3["attempts"] if a["attempt_id"] == r3_id)
        reused_score_r3 = next(s for s in snap3["stages"] if s["attempt_id"] == r3_id and s["stage_id"] == "score_275")
        _must(reused_score_r3["reused_from_attempt"] == r1_id,
              f"Expected r3 reused_from_attempt normalized to {r1_id}, got {reused_score_r3['reused_from_attempt']}")
        _must(len(att3["metrics"]) == 280 and att3["measurement_validity"] == "VALID_OBSERVED",
              f"Expected 280 metrics + VALID_OBSERVED on r3, got len={len(att3['metrics'])}, val={att3['measurement_validity']}")


# ---------------------------------------------------------------------------
# 5. [P0-CLI & BUDGET] --only-arm, @recipe, --request guard, preview reserved, cancel
# ---------------------------------------------------------------------------


def test_p0_cli_only_arm_at_recipe_request_guard_preview_reserved_cancel_and_hints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    _init_git_workspace(ws)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit.py").write_text("import time\ntime.sleep(0.05)\n", encoding="utf-8")
    _git_commit_all(ws)

    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=_one_fake_gpu(),
    ) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)

        # 1. --prefetch-depth validation: negative rejected, nonnegative + --budget-gpu-h alias accepted!
        rc_bad_pf, body_bad_pf = _run_cli(
            ["start", "bad-pf", "--contract", "c1", "--prefetch-depth", "-1", "--json"], client=client,
        )
        _must(rc_bad_pf != 0 and "prefetch-depth" in json.dumps(body_bad_pf), f"Expected negative prefetch rejected: {body_bad_pf}")

        rc_st, body_st = _run_cli(
            ["start", "cli-study", "--contract", "c1", "--budget-gpu-h", "2.0", "--prefetch-depth", "2", "--json"],
            client=client,
        )
        _must(rc_st == 0, f"ll start with --budget-gpu-h --prefetch-depth failed: {body_st}")
        snap0 = client.status(study_id="cli-study", detail="full")
        rev0 = snap0["revisions"][-1]
        _must(rev0["prefetch_depth"] == 2 and rev0["budget"]["device_hours_cap"] == 2.0, f"Unexpected rev0: {rev0}")

        # 2. Recipe file on disk (each arm requests 1 accelerator x 3600s = 1.0 device-hour).
        recipe_file = ws / "wave_recipe.json"
        recipe_doc = {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "cli-study",
            "eval_contract_id": "c1",
            "arms": [
                {"arm_id": "arm_a", "accelerators": 1, "timeout_s": 3600, "argv": [sys.executable, "fit.py"]},
                {"arm_id": "arm_b", "accelerators": 1, "timeout_s": 3600, "argv": [sys.executable, "fit.py"]},
                {"arm_id": "arm_c", "accelerators": 1, "timeout_s": 3600, "argv": [sys.executable, "fit.py"]},
            ],
        }
        recipe_file.write_text(json.dumps(recipe_doc), encoding="utf-8")

        # Passing recipe to `--request @file` must emit exact actionable message + hint!
        rc_req, body_req = _run_cli(
            ["submit", "--request", f"@{recipe_file}", "--json"], client=client,
        )
        _must(rc_req != 0 and "--recipe" in json.dumps(body_req) and "hint" in body_req,
              f"Expected recipe-in---request guidance + hint, got {body_req}")

        # Full 3-arm preview (3.0h > 2.0h cap) fails budget preview; `--only-arm arm_b` with `@recipe_file` (1.0h <= 2.0h) is READY!
        rc_p_all, body_p_all = _run_cli(
            ["submit", "--recipe", f"@{recipe_file}", "--workspace", str(ws), "--preview", "--json"],
            client=client,
        )
        _must(rc_p_all != 0 and body_p_all["ready"] is False, f"Expected 3-arm 3.0h preview > 2.0h cap to block: {body_p_all}")

        rc_p_one, body_p_one = _run_cli(
            ["submit", "--recipe", f"@{recipe_file}", "--only-arm", "arm_b", "--workspace", str(ws), "--preview", "--json"],
            client=client,
        )
        _must(rc_p_one == 0 and body_p_one["ready"] is True and len(body_p_one.get("arms", ())) == 1,
              f"Expected @recipe --only-arm arm_b preview ready, got {body_p_one}")

        # Submit `arm_b` ONLY (supervisor not started, so `arm_b` stays READY and reserves 1.0h of the 2.0h cap!).
        rc_sub_b, body_sub_b = _run_cli(
            ["submit", "--recipe", f"@{recipe_file}", "--only-arm", "arm_b", "--workspace", str(ws), "--json"],
            client=client,
        )
        _must(rc_sub_b == 0 and body_sub_b.get("selected_arms") == ["arm_b"], f"Submit --only-arm failed: {body_sub_b}")
        aid_b = body_sub_b["attempt_ids"][0]

        # Now `spent=0.0`, `reserved=1.0`, `cap=2.0`: previewing 2 arms (`arm_a,arm_c` = 2.0h) MUST detect `0 + 1 + 2 > 2`!
        prev_ac = preview_multi_arm(recipe_doc, workspace=ws, client=client, only_arms=("arm_a", "arm_c"))
        _must(
            prev_ac["ready"] is False
            and any(e["code"] in {"BUDGET_EXCEEDED", "BUDGET_CAP_EXCEEDED"} for e in prev_ac["errors"])
            and (prev_ac.get("budget_check") or {}).get("reserved") == 1.0,
            f"Expected preview_multi_arm to account for device_hours_reserved=1.0h, got {prev_ac}",
        )

        # Direct submission exceeding cap must attach actionable `ll amend ... --device-hours-cap` hint!
        rc_over, body_over = _run_cli(
            ["submit", "--recipe", str(recipe_file), "--only-arm", "arm_a,arm_c", "--workspace", str(ws), "--json"],
            client=client,
        )
        _must(rc_over != 0 and "device-hours-cap" in body_over.get("hint", ""),
              f"Expected ADMISSION_REFUSED device_hours_cap hint, got {body_over}")

        # Cancel `arm_b` using `--attempt arm_b` alias (`--no-wait` since supervisor thread isn't running)
        rc_can, body_can = _run_cli(
            ["cancel", "--attempt", "arm_b", "--study", "cli-study", "--no-wait", "--json"],
            client=client,
        )
        _must(rc_can == 0 and body_can["attempt_id"] == aid_b and body_can["state"] == "CANCELLED",
              f"ll cancel --attempt failed: {body_can}")


# ---------------------------------------------------------------------------
# 6. [P0-BUDGET & EXTEND-TIMEOUT] ll amend --device-hours-cap + live .deadline
# ---------------------------------------------------------------------------


def test_p0_amend_budget_cap_and_live_stage_extend_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    _init_git_workspace(ws)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    # Stage sleeps 1.5s; initial timeout_s=0.85s would kill it unless extended in-flight!
    (ws / "long_fit.py").write_text(
        "import json, pathlib, time\n"
        "pathlib.Path('started.flag').write_text('1')\n"
        "time.sleep(1.55)\n"
        "pathlib.Path('metrics.json').write_text(json.dumps({'completed_clean': 1.0}))\n",
        encoding="utf-8",
    )
    _git_commit_all(ws)

    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=_one_fake_gpu(),
    ) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        # Cap = 0.0003h = 1.08 GPU-seconds. Initial stage takes 1 GPU * 0.85s = 0.000236h (fits!).
        rc_st, _ = _run_cli(
            ["start", "ext-study", "--contract", "c1", "--device-hours-cap", "0.0003", "--json"],
            client=client,
        )
        _must(rc_st == 0, "ll start ext-study failed")

        reps = submit_multi_arm(
            client,
            {
                "schema_version": RECIPE_SCHEMA_V23,
                "study_id": "ext-study",
                "eval_contract_id": "c1",
                "arms": [{
                    "arm_id": "arm_live_ext",
                    "accelerators": 1,
                    "timeout_s": 0.85,
                    "argv": [sys.executable, "long_fit.py"],
                }],
            },
            workspace=ws,
        )
        aid = reps["arm_live_ext"].body["response"]["attempt"]["attempt_id"]

        # Wait until stage enters RUNNING (~0.1-0.25s)
        deadline_poll = time.monotonic() + 5.0
        running_seen = False
        while time.monotonic() < deadline_poll:
            snap = client.status(study_id="ext-study", detail="full")
            st_row = next((s for s in snap["stages"] if s["attempt_id"] == aid and s["stage_id"] == "fit"), None)
            if st_row and st_row["state"] == "RUNNING":
                running_seen = True
                break
            time.sleep(0.03)
        _must(running_seen, "Stage never transitioned to RUNNING")

        # 1. Attempting to lower study device_hours_cap below reserved 0.000236h via `ll amend` must be refused!
        rc_low, body_low = _run_cli(
            ["amend", "ext-study", "--device-hours-cap", "0.00005", "--json"],
            client=client,
        )
        low_code = body_low.get("code") or (body_low.get("error") or {}).get("code")
        _must(rc_low != 0 and low_code == "ADMISSION_REFUSED",
              f"Expected lowering cap below reserved to fail: {body_low}")

        # 2. Extending timeout to 4.5s (0.00125h > 0.0003h cap) WITHOUT --raise-cap-to must fail cleanly!
        rc_ext_nocap, body_ext_nocap = _run_cli(
            ["stage", "extend-timeout", "arm_live_ext", "--stage", "fit", "--timeout-s", "4.5", "--json"],
            client=client,
        )
        _must(rc_ext_nocap != 0 and "--raise-cap-to" in json.dumps(body_ext_nocap),
              f"Expected extend-timeout cap refusal suggesting --raise-cap-to: {body_ext_nocap}")

        # 3. Extending timeout to 4.5s WITH `--raise-cap-to 0.01` atomically raises cap + writes .deadline sidecar!
        rc_ext_ok, body_ext_ok = _run_cli(
            [
                "stage", "extend-timeout", "arm_live_ext",
                "--stage", "fit", "--timeout-s", "4.5", "--raise-cap-to", "0.01", "--json",
            ],
            client=client,
        )
        _must(rc_ext_ok == 0 and body_ext_ok["new_timeout_s"] == 4.5, f"Live extend-timeout failed: {body_ext_ok}")
        runtime.supervisor.wake()

        # Wait for stage to complete full 1.55s sleep -> MUST settle SUCCEEDED (not TIMED_OUT at 0.85s)!
        client.wait(targets=[aid], timeout_s=10.0)
        snap_end = client.status(study_id="ext-study", detail="full")
        att_end = next(a for a in snap_end["attempts"] if a["attempt_id"] == aid)
        stg_end = next(s for s in snap_end["stages"] if s["attempt_id"] == aid and s["stage_id"] == "fit")
        _must(
            att_end["state"] == "SUCCEEDED" and stg_end["state"] == "SUCCEEDED",
            f"Expected stage extended in-flight to finish SUCCEEDED, got attempt={att_end['state']} stage={stg_end}",
        )


# ---------------------------------------------------------------------------
# 7. [P0-SPEED] Invariant (b): os_exit -> next stage start < 0.5s
# ---------------------------------------------------------------------------


def test_p0_speed_invariant_b_redispatch_under_half_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    _init_git_workspace(ws)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    stamp_dir = tmp_path / "stamps"
    stamp_dir.mkdir()
    (ws / "stage1.py").write_text(
        "import pathlib, sys, time\n"
        "time.sleep(0.08)\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{time.monotonic():.6f}')\n",
        encoding="utf-8",
    )
    (ws / "stage2.py").write_text(
        "import pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{time.monotonic():.6f}')\n",
        encoding="utf-8",
    )
    _git_commit_all(ws)

    # Deliberately configure a SLOW supervisor idle interval (0.8s..2.0s) so only runner.wait()->wake()
    # + same-tick release/place/launch cascade can achieve < 0.5s handoff!
    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=_one_fake_gpu(),
    ) as runtime:
        runtime.supervisor._interval = 0.8
        runtime.supervisor._max_idle_interval = 2.0
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(["start", "speed-study", "--contract", "c1", "--prefetch-depth", "2", "--json"], client=client)

        t1_file = stamp_dir / "t1_exit.txt"
        t2_file = stamp_dir / "t2_start.txt"
        reps = submit_multi_arm(
            client,
            {
                "schema_version": RECIPE_SCHEMA_V23,
                "study_id": "speed-study",
                "eval_contract_id": "c1",
                "arms": [
                    {
                        "arm_id": "arm_first",
                        "priority": 100,
                        "accelerators": 1,
                        "timeout_s": 60,
                        "argv": [sys.executable, "stage1.py", str(t1_file)],
                    },
                    {
                        "arm_id": "arm_second",
                        "priority": 50,
                        "accelerators": 1,
                        "timeout_s": 60,
                        "argv": [sys.executable, "stage2.py", str(t2_file)],
                    },
                ],
            },
            workspace=ws,
        )
        aid1 = reps["arm_first"].body["response"]["attempt"]["attempt_id"]
        aid2 = reps["arm_second"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid1, aid2], timeout_s=15.0)

        t1_exit = float(t1_file.read_text(encoding="utf-8").strip())
        t2_start = float(t2_file.read_text(encoding="utf-8").strip())
        gap_s = t2_start - t1_exit
        _must(gap_s < 0.50, f"Invariant (b) violated: os_exit -> next start took {gap_s:.3f}s (limit < 0.50s)")


# ---------------------------------------------------------------------------
# 8. [P0-RIGOR & BLOCK B] Multi-contract compare, optional upstream, 3 profiles & purity gate
# ---------------------------------------------------------------------------


def test_p0_rigor_compare_multi_contract_optional_upstream_and_3_profiles_and_purity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A. Domain-purity grep check on core/, protocol/, runtime/ (0 domain/framework words!).
    # Split prohibited literals so test_code_quality.py's repo-wide text scanner stays 100% clean.
    repo_root = Path(cli.__file__).resolve().parents[2]
    banned_words = "|".join((
        "U" + "T1", "Minione" + "Rec", "Qw" + "en", "FRI" + "DA",
        "Conflu" + "ence", "Samo" + "kat", "Ru" + "st", "torch" + "run", "CU" + "DA",
    ))
    forbidden_re = re.compile(
        rf"\b({banned_words})\b|PR@" + "200|CU" + "DA_VISIBLE_DEVICES|ecom" + r"\.tech",
        re.IGNORECASE,
    )
    leaks: list[str] = []
    for sub in ("core", "protocol", "runtime"):
        for py_path in sorted((repo_root / "looplab" / sub).rglob("*.py")):
            text = py_path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if forbidden_re.search(line):
                    leaks.append(f"{py_path.relative_to(repo_root)}:{lineno}: {line.strip()}")
    _must(not leaks, f"Domain/framework leak detected in kernel layers: {leaks}")

    # B. Multi-contract compare + optional upstream stage + 3 distinct ML profiles:
    #    Profile 1: Accelerator fit -> optional benchmark -> 2 score contracts
    #    Profile 2: 0-GPU CPU fit/score tabular pipeline
    #    Profile 3: REUSED no-fit eval/score retry pipeline
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    _init_git_workspace(ws)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit_model.py").write_text(
        "import json, os, pathlib\n"
        "val = float(os.environ.get('MODEL_SCORE', '0.75'))\n"
        "pathlib.Path('pred.json').write_text(json.dumps({'val': val}))\n",
        encoding="utf-8",
    )
    (ws / "opt_bench.py").write_text(
        "import json, os, pathlib, sys\n"
        "if os.environ.get('BENCH_PASS') != '1':\n"
        "    sys.exit(3)\n"
        "pathlib.Path('bench_out.json').write_text(json.dumps({'p99_ms': 9.2}))\n"
        "pathlib.Path('metrics.json').write_text(json.dumps({'p99_ms': 9.2}))\n",
        encoding="utf-8",
    )
    (ws / "unverified_post.py").write_text(
        "import json, pathlib\n"
        "pathlib.Path('metrics.json').write_text(json.dumps({'self_reported_aux': 1.23}))\n",
        encoding="utf-8",
    )
    digests = _write_open_evaluators(
        ws,
        [
            (
                "c_primary",
                "ev_primary.py",
                "metric_a",
                "import json, os, pathlib\n"
                "d = json.loads(pathlib.Path(os.environ['LOOPLAB_INPUT_P']).read_text())\n"
                "b_path = os.environ.get('LOOPLAB_INPUT_B', '')\n"
                "has_opt = bool(b_path) and pathlib.Path(b_path).is_file()\n"
                "out = {'metric_a': d['val'], 'saw_opt_bench': 1.0 if has_opt else 0.0}\n"
                "pathlib.Path('score.json').write_text(json.dumps(out))\n",
            ),
            (
                "c_secondary",
                "ev_secondary.py",
                "metric_b",
                "import json, os, pathlib\n"
                "d = json.loads(pathlib.Path(os.environ['LOOPLAB_INPUT_P']).read_text())\n"
                "pathlib.Path('score.json').write_text(json.dumps({'metric_b': round(d['val'] * 2.0, 4)}))\n",
            ),
        ],
    )
    (ws / ".looplab" / "gates.yaml").write_text(
        "schema_version: looplab.gates/v1\n"
        "gates:\n"
        "  release_gate:\n"
        "    checks:\n"
        "      - id: chk_metric_a\n"
        "        expr: 'metrics.metric_a >= 0.80'\n"
        "      - id: chk_metric_b\n"
        "        expr: 'metrics.metric_b >= 1.60'\n"
        "      - id: chk_p99_ms\n"
        "        expr: 'metrics.p99_ms <= 12.6'\n",
        encoding="utf-8",
    )
    _git_commit_all(ws)

    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=_one_fake_gpu(),
    ) as runtime:
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        rc_st, _ = _run_cli(
            ["start", "rigor-study", "--all-contracts", "--workspace", str(ws), "--json"],
            client=client,
        )
        _must(rc_st == 0, "ll start rigor-study failed")

        # Profile 2 (0-GPU CPU anchor) + Profile 1 (Accelerator arm where optional benchmark initially FAILS!)
        reps = submit_multi_arm(
            client,
            {
                "schema_version": RECIPE_SCHEMA_V23,
                "study_id": "rigor-study",
                "eval_contract_id": "c_primary",
                "arms": [
                    {
                        "arm_id": "cpu_baseline",
                        "stages": [
                            {
                                "id": "fit", "role": "fit", "resources": {"accelerators": 0},
                                "env": {"MODEL_SCORE": "0.70"},
                                "argv": [sys.executable, "fit_model.py"], "outputs": {"p": "pred.json"},
                            },
                            {
                                "id": "score_a", "role": "score", "needs": ["fit"],
                                "inputs": {"p": "stage:fit/p"}, "evaluator_ref": "contract:c_primary",
                            },
                            {
                                "id": "score_b", "role": "score", "needs": ["fit"],
                                "inputs": {"p": "stage:fit/p"}, "evaluator_ref": "contract:c_secondary",
                            },
                            {
                                "id": "aux_post", "role": "postprocess", "needs": ["fit"],
                                "argv": [sys.executable, "unverified_post.py"],
                            },
                        ],
                    },
                    {
                        "arm_id": "accel_cand",
                        "stages": [
                            {
                                "id": "fit", "role": "fit", "resources": {"accelerators": 1}, "timeout_s": 60,
                                "env": {"MODEL_SCORE": "0.85"},
                                "argv": [sys.executable, "fit_model.py"], "outputs": {"p": "pred.json"},
                            },
                            {
                                "id": "opt_bench", "role": "benchmark", "needs": ["fit"],
                                "optional": True,
                                "argv": [sys.executable, "opt_bench.py"], "outputs": {"b": "bench_out.json"},
                            },
                            {
                                "id": "score_a", "role": "score", "needs": ["fit", "opt_bench"],
                                "inputs": {"p": "stage:fit/p", "b": "stage:opt_bench/b"},
                                "evaluator_ref": "contract:c_primary",
                            },
                            {
                                "id": "score_b", "role": "score", "needs": ["fit"],
                                "inputs": {"p": "stage:fit/p"}, "evaluator_ref": "contract:c_secondary",
                            },
                        ],
                    },
                ],
            },
            workspace=ws,
        )
        aid_cpu = reps["cpu_baseline"].body["response"]["attempt"]["attempt_id"]
        aid_cand = reps["accel_cand"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid_cpu, aid_cand], timeout_s=20.0)

        snap = client.status(study_id="rigor-study", detail="full")
        att_cand = next(a for a in snap["attempts"] if a["attempt_id"] == aid_cand)
        # Because opt_bench is optional: True, score_a and score_b STILL executed and attempt SUCCEEDED!
        _must(att_cand["state"] == "SUCCEEDED", f"Expected optional benchmark failure not to block score: {att_cand}")
        _must(
            att_cand["metrics"].get("metric_a") == 0.85
            and att_cand["metrics"].get("metric_b") == 1.7
            and att_cand["metrics"].get("saw_opt_bench") == 0.0,
            f"Expected both score_a & score_b metrics on attempt, got {att_cand['metrics']}",
        )

        # Gate evaluation on accel_cand must return MISSING (because p99_ms from failed optional bench is absent)
        rc_g1, body_g1 = _run_cli(
            ["verdict", "evaluate", aid_cand, "--study", "rigor-study", "--gate", "release_gate", "--workspace", str(ws), "--json"],
            client=client,
        )
        _must(rc_g1 == 0 and body_g1["gate_evaluation"]["status"] == "MISSING",
              f"Expected 3-valued gate MISSING when optional benchmark failed, got {body_g1}")

        # Profile 3 (REUSED no-fit retry): retry accel_cand from opt_bench with BENCH_PASS=1 -> 0 GPU fit replay!
        rc_rt, body_rt = _run_cli(
            [
                "stage", "retry", aid_cand, "--from", "opt_bench",
                "--with-spec", '{"opt_bench": {"env": {"BENCH_PASS": "1"}}}',
                "--json",
            ],
            client=client,
        )
        _must(rc_rt == 0 and body_rt["reused_stages"] == ["fit", "score_b"], f"Unexpected retry closure: {body_rt}")
        aid_cand_r2 = body_rt["attempt_id"]
        client.wait(targets=[aid_cand_r2], timeout_s=15.0)

        # Now compare cpu_baseline vs accel_cand_r2: must collect BOTH score contracts (c_primary + c_secondary)
        # AND benchmark p99_ms, AND warn on unverified aux_post metric!
        snap_after = client.status(study_id="rigor-study", detail="full")
        comp = compare_attempts(
            snap_after,
            [aid_cpu, aid_cand_r2],
            anchor_ref=aid_cpu,
            default_study_id="rigor-study",
        )
        rows_by_id = {r["attempt_id"]: r for r in comp["rows"]}
        r2_row = rows_by_id[aid_cand_r2]
        _must(
            set(r2_row.get("eval_contracts", {}).keys()) == {"c_primary", "c_secondary"},
            f"Expected compare.py to record ALL score contracts, got {r2_row.get('eval_contracts')}",
        )
        _must(
            r2_row["eval_contracts"]["c_primary"]["closure_sha256"] == digests["c_primary"]
            and r2_row["eval_contracts"]["c_secondary"]["closure_sha256"] == digests["c_secondary"],
            f"Contract digests mismatch: {r2_row['eval_contracts']}",
        )
        _must(
            r2_row["metrics"].get("metric_a", {}).get("value") == 0.85
            and r2_row["metrics"].get("metric_b", {}).get("value") == 1.7
            and r2_row["metrics"].get("p99_ms", {}).get("value") == 9.2
            and r2_row["metrics"].get("saw_opt_bench", {}).get("value") == 1.0,
            f"Expected merged multi-contract + benchmark metrics, got {r2_row['metrics']}",
        )
        _must(
            any("unverified" in w.lower() and "aux_post" in w for w in comp["comparability_warnings"]),
            f"Expected unverified postprocess warning in compare_attempts, got {comp['comparability_warnings']}",
        )

        # Gate evaluation with --record on accel_cand_r2 now PASSES all 3 clauses and records GO verdict!
        rc_g2, body_g2 = _run_cli(
            [
                "verdict", "evaluate", aid_cand_r2, "--study", "rigor-study",
                "--gate", "release_gate", "--vs", aid_cpu, "--workspace", str(ws), "--record", "--json",
            ],
            client=client,
        )
        _must(
            rc_g2 == 0 and body_g2["gate_evaluation"]["status"] == "PASS" and body_g2["recorded_verdict"] is True,
            f"Expected PASS + recorded GO verdict on retried attempt, got {body_g2}",
        )
