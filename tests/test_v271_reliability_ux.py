"""LoopLab v2.7.1 regression tests: Disk Pressure Guard, /api/runs, FUSE publish retries, queue affinity & UX."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any

from fastapi.testclient import TestClient
import pytest
import yaml

from looplab import __version__
from looplab.adapters.compute.accelerators import AcceleratorVendor, SimulatedAcceleratorProvider
from looplab.adapters.compute.allocator import GangResourceAllocator, NoPlacement
from looplab.adapters.compute.remote_worker import (
    CompositeComputeBackend,
    WorkerHTTPApp,
    WorkerHTTPServer,
)
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.http_server import HeaderAuth
from looplab.clients.sdk import OWNER_HEADER, LoopLabClient
from looplab.clients.stdlib_mcp import MCPServer
from looplab.clients.tables import format_status_table
from looplab.core.meter import METER_BYTE_LIMIT, build_meter
from looplab.protocol import dto as d
from looplab.protocol.commands import StatusCommand
from looplab.runtime.multi_arm import RECIPE_SCHEMA_V25, preview_multi_arm, submit_multi_arm
from looplab.runtime.project_config import compute_closure_digest
from looplab.runtime.runs_view import build_runs_payload


def _chk(condition: object, message: str = "check failed") -> None:
    if not condition:
        raise AssertionError(message)


class _StaticInventory:
    single_host_only = False

    def __init__(self, rows: tuple[d.JSONMap, ...]) -> None:
        self._rows = rows

    def resources(self, pool: d.PoolRef) -> tuple[d.JSONMap, ...]:
        del pool
        return self._rows


def _cpu_rows(node: str, cores: int, ram_mib: int) -> tuple[d.JSONMap, ...]:
    return tuple(
        {"id": f"{node}:cpu:{idx}", "kind": "cpu", "node": node, "ram_mib": ram_mib, "healthy": True}
        for idx in range(cores)
    )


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
                                {"id": "G1_score", "expr": "metrics.primary_score >= baseline.primary_score + 0.02"},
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
        }, sort_keys=False),
        encoding="utf-8",
    )


def test_v271_disk_pressure_guard_worker_local_serve_flags_and_token_file_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _chk(__version__ in {"2.7.1", "2.7.2", "2.7.3", "2.8.0"}, f"Expected version 2.7.1/2.7.2/2.7.3/2.8.0, got {__version__}")
    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)

    # 1. Worker Disk Pressure Guard MUST block admissions on root/shm/state thresholds even when min_free_disk_gib=None!
    for flag_name, low_key in (
        ("min_root_free_gib", "root_low"),
        ("min_shm_free_gib", "shm_low"),
        ("min_state_free_gib", "state_low"),
    ):
        kwargs_w: dict[str, Any] = {
            "host_id": f"w-{flag_name}",
            "state_dir": tmp_path / f"w-{flag_name}",
            "token": "tok-guard",
            "inventory_provider": sim_inv,
            "min_free_disk_gib": None,
            "min_root_free_gib": 0.0,
            "min_shm_free_gib": 0.0,
            "min_state_free_gib": 0.0,
            flag_name: 9999999.0,
        }
        w_app = WorkerHTTPApp(**kwargs_w)
        code, h_body = w_app.handle_health()
        press = h_body["pressure"]
        _chk(
            code == 200
            and press[low_key] is True
            and press["disk_pressure"] is True
            and press["admitting"] is False,
            f"Worker Disk Pressure Guard failed to block on {flag_name}: {press}",
        )

    # 2. Local CompositeComputeBackend blocks local admission on min_root/shm/state_free_gib and surfaces NoPlacement
    comp_local = CompositeComputeBackend(
        local=None,
        local_inventory=sim_inv,
        state_dir=tmp_path / "comp-local-procs",
        store_incarnation=lambda: "inc-loc",
        min_state_free_gib=9999999.0,
    )
    pool = d.PoolRef("local")
    loc_rows = comp_local.local_resources(pool)
    _chk(
        any(
            r.get("kind") == "cpu" and r.get("disk_pressure") is True and r.get("admitting") is False
            for r in loc_rows
        ),
        f"CompositeComputeBackend.local_resources missed local disk pressure: {loc_rows}",
    )
    alloc = GangResourceAllocator(
        comp_local, database=tmp_path / "loc_guard.sqlite", store_incarnation=lambda: "inc-loc",
    )
    try:
        np_loc = alloc.plan_for(
            d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=1),
            pool,
            d.ActionKey("loc-blocked"),
        )
        _chk(
            isinstance(np_loc, NoPlacement) and np_loc.retryable is True and "disk_pressure" in str(np_loc),
            f"Expected retryable disk_pressure NoPlacement on local backend, got {np_loc}",
        )
    finally:
        alloc.close()

    # 3. `ll serve` / `ll ui` CLI accepts all 4 disk guard flags + initializes worker_token_file BEFORE worker persist!
    parser = cli._parser()
    tok_file = tmp_path / "coord_worker.token"
    secret = "v271-secret-worker-bearer"
    tok_file.write_text(secret + "\n", encoding="utf-8")
    tok_file.chmod(0o600)
    parsed_opts = parser.parse_args([
        "serve",
        "--state-dir", str(tmp_path / "serve-state"),
        "--min-root-free-gib", "15.0",
        "--min-shm-free-gib", "5.0",
        "--min-state-free-gib", "2.0",
        "--min-free-disk-gib", "1.5",
        "--worker-token-file", str(tok_file),
    ])
    _chk(
        parsed_opts.min_root_free_gib == 15.0
        and parsed_opts.min_shm_free_gib == 5.0
        and parsed_opts.min_state_free_gib == 2.0
        and parsed_opts.min_free_disk_gib == 1.5,
        f"serve parser failed to capture disk flags: {parsed_opts}",
    )

    monkeypatch.setenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "1")
    monkeypatch.delenv("LOOPLAB_REMOTE_WORKER_TOKEN", raising=False)
    monkeypatch.delenv("LOOPLAB_WORKER_TOKEN", raising=False)
    live_w_app = WorkerHTTPApp(
        host_id="remote-train",
        state_dir=tmp_path / "remote-train-dir",
        token=secret,
        inventory_provider=sim_inv,
        min_root_free_gib=0.0,
        min_shm_free_gib=0.0,
        min_state_free_gib=0.0,
    )
    coord_state = tmp_path / "coord-persist-state"
    with WorkerHTTPServer(("127.0.0.1", 0), live_w_app) as w_srv:
        with build_local_runtime(
            coord_state,
            volatile_demo=True,
            worker_token_file=tok_file,
            remote_workers=({"host_id": "remote-train", "url": w_srv.url, "token": secret},),
            min_root_free_gib=0.0,
            min_shm_free_gib=0.0,
            min_state_free_gib=0.0,
        ) as rt1:
            reg_json_path = coord_state / "processes" / "remote_workers.json"
            _chk(reg_json_path.is_file(), "Expected remote_workers.json to exist")
            raw_txt = reg_json_path.read_text(encoding="utf-8")
            _chk(secret not in raw_txt, "Secret leaked into remote_workers.json!")
            reg_doc = json.loads(raw_txt)
            _chk(
                reg_doc["workers"][0].get("token_file") == str(tok_file.resolve()),
                f"worker_token_file was not persisted before register_worker: {reg_doc}",
            )
            _chk(
                rt1.compute._default_worker_token_file == str(tok_file.resolve()),
                "Missing _default_worker_token_file",
            )

        # Restart runtime WITHOUT passing remote_workers -> persisted worker restores cleanly using worker_token_file!
        with build_local_runtime(
            coord_state,
            volatile_demo=True,
            worker_token_file=tok_file,
        ) as rt2:
            restored_workers = rt2.compute.list_workers(refresh=True)
            _chk(
                len(restored_workers) == 1
                and restored_workers[0]["host_id"] == "remote-train"
                and restored_workers[0]["status"] == "online",
                f"Failed to restore persisted worker via worker_token_file: {restored_workers}",
            )


def test_v271_api_runs_gpu_uuid_index_stale_fit_guard_ps_mcp_and_meter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_dt = datetime(2026, 12, 30, 6, 30, 0, tzinfo=timezone.utc)
    uuid_0 = "GPU-3b1f9396-0dde-d100-3c52-61c6182936bb"
    uuid_1 = "GPU-7c2a8811-1111-2222-3333-444455556666"
    uuid_r2 = "GPU-0bab47f6-aaaa-bbbb-cccc-ddddeeeeffff"

    fake_snap = {
        "studies": [{"study_id": "s-obs", "state": "OPEN"}],
        "experiments": [
            {
                "experiment_id": "e1", "study_id": "s-obs",
                "arm_name": "arm_fit_live", "eval_contract": {"endpoint": "sc"},
            },
            {
                "experiment_id": "e2", "study_id": "s-obs",
                "arm_name": "arm_post_eval", "eval_contract": {"endpoint": "sc"},
            },
            {
                "experiment_id": "e3", "study_id": "s-obs",
                "arm_name": "arm_cancelled", "eval_contract": {"endpoint": "sc"},
            },
        ],
        "attempts": [
            {
                "attempt_id": "arm_fit_live-111122223333",
                "experiment_id": "e1",
                "study_id": "s-obs",
                "attempt_no": 1,
                "state": "RUNNING",
                "measurement_validity": "NOT_MEASURED",
                "device_hours_spent": 3.5,
                "progress": {
                    "stage_id": "fit",
                    "step": 15000,
                    "total_steps": 16000,
                    "loss": 9.1524,
                    "sec_per_step": 2.31,
                    "eta_s": 2310.0,
                    "last_log_age_s": 1.2,
                    "timeout_risk": True,
                    "projected_overrun_s": 1400.0,
                    "recommended_timeout_s": 46200,
                },
            },
            {
                "attempt_id": "arm_post_eval-444455556666",
                "experiment_id": "e2",
                "study_id": "s-obs",
                "attempt_no": 1,
                "state": "RUNNING",
                "measurement_validity": "NOT_MEASURED",
                "device_hours_spent": 4.25,
                # Stale fit progress left over while post_eval stage is now RUNNING!
                "progress": {
                    "stage_id": "fit",
                    "step": 16000,
                    "total_steps": 16000,
                    "eta_s": 0.0,
                },
            },
            {
                "attempt_id": "arm_cancelled-777788889999",
                "experiment_id": "e3",
                "study_id": "s-obs",
                "attempt_no": 1,
                "state": "CANCELLED",
                "measurement_validity": "NOT_MEASURED",
                "device_hours_spent": 0.5,
                "progress": {},
            },
        ],
        "stages": [
            {
                "attempt_id": "arm_fit_live-111122223333",
                "stage_id": "fit",
                "run_no": 1,
                "role": "fit",
                "state": "RUNNING",
                "reserved_resource_ids": [f"nvidia:{uuid_0}", f"nvidia:{uuid_1}", "cpu:0"],
                "started_at_utc": (now_dt - timedelta(minutes=25)).isoformat(),
            },
            {
                "attempt_id": "arm_post_eval-444455556666",
                "stage_id": "fit",
                "run_no": 1,
                "role": "fit",
                "state": "SUCCEEDED",
                "reserved_resource_ids": [f"train:nvidia:{uuid_r2}"],
                "started_at_utc": (now_dt - timedelta(minutes=90)).isoformat(),
                "finished_at_utc": (now_dt - timedelta(minutes=15)).isoformat(),
            },
            {
                "attempt_id": "arm_post_eval-444455556666",
                "stage_id": "eval_open",
                "run_no": 1,
                "role": "postprocess",
                "state": "RUNNING",
                "reserved_resource_ids": [f"train:nvidia:{uuid_r2}", "train:cpu:0"],
                "started_at_utc": (now_dt - timedelta(minutes=14)).isoformat(),
            },
            {
                "attempt_id": "arm_cancelled-777788889999",
                "stage_id": "fit",
                "run_no": 1,
                "role": "fit",
                "state": "CANCELLED",
                "reserved_resource_ids": [],
            },
        ],
    }
    fake_telemetry = [
        {"id": f"nvidia:{uuid_0}", "uuid": uuid_0, "host_id": "local", "gpu_index": 0, "sm_util_pct": 96,
         "vram_used_mib": 71680, "vram_total_mib": 143360},
        {"id": f"nvidia:{uuid_1}", "uuid": uuid_1, "host_id": "local", "gpu_index": 1, "sm_util_pct": 94,
         "vram_used_mib": 72704, "vram_total_mib": 143360},
        {"id": f"train:nvidia:{uuid_r2}", "uuid": uuid_r2, "host_id": "train", "gpu_index": 2, "sm_util_pct": 62,
         "vram_used_mib": 32768, "vram_total_mib": 143360},
    ]

    runs_payload = build_runs_payload(
        fake_snap, telemetry_devices=fake_telemetry, include_stages=True, now_utc=now_dt,
    )
    by_arm = {r["arm_name"]: r for r in runs_payload["runs"]}
    r_fit = by_arm["arm_fit_live"]
    _chk(r_fit["gpu_summary"] == "local:GPU 0,1", f"Expected 'local:GPU 0,1', got {r_fit['gpu_summary']}")
    _chk(
        "loss=9.1524" in r_fit["progress_summary"]
        and "2.31s/st" in r_fit["progress_summary"]
        and "log=1s" in r_fit["progress_summary"]
        and "TIMEOUT_RISK" in r_fit["progress_summary"],
        f"Missing live loss/sps/log_age/timeout_risk in progress_summary: {r_fit['progress_summary']}",
    )
    _chk(len(r_fit["stages"]) == 1, f"Expected stages breakdown with include_stages=True: {r_fit}")

    r_post = by_arm["arm_post_eval"]
    _chk(r_post["gpu_summary"] == "train:GPU 2", f"Expected 'train:GPU 2', got {r_post['gpu_summary']}")
    _chk(
        "16000/16000" not in r_post["progress_summary"]
        and r_post["step"] is None
        and "running 14m" in r_post["progress_summary"],
        f"Stale fit step leaked into post-fit stage progress: {r_post}",
    )

    r_canc = by_arm["arm_cancelled"]
    _chk("CANCELLED" in r_canc["dag_summary"] and "ok" not in r_canc["dag_summary"], f"Bad CANCELLED DAG: {r_canc}")

    # `format_status_table` aggregates DEV_HOURS from attempts onto studies (no 0.00h bug!)
    tbl_txt = format_status_table(fake_snap)
    _chk("8.25h" in tbl_txt, f"Expected aggregated 8.25h DEV_HOURS in STUDIES table, got:\n{tbl_txt}")

    # Verify HTTP `GET /api/runs` & `GET /api/leaderboard` work unauthenticated on `--ui-readonly-loopback`,
    # plus `ll ps --stages`, `build_meter` multi-run projection, and `looplab_runs` MCP tool!
    monkeypatch.setenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "1")
    ws = tmp_path / "ws_api"
    _init_project_repo(ws)
    (ws / "emit_audit.py").write_text(
        "import json, os, pathlib, sys\n"
        "obj = {'primary_score': float(sys.argv[1]), 'tail_recall': 0.45, 'latency_ms': 8.0}\n"
        "pathlib.Path(os.environ['LOOPLAB_OUT_DIR'], 'audit.json').write_text(json.dumps(obj))\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "init api test")

    with build_local_runtime(tmp_path / "api-state", volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.03
        runtime.supervisor.start()
        inproc = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(["start", "s-http", "--workspace", str(ws), "--json"], client=inproc)
        reps = submit_multi_arm(
            inproc,
            {
                "schema_version": RECIPE_SCHEMA_V25,
                "study_id": "s-http",
                "eval_contract_id": "main_v1",
                "arms": [{
                    "arm_id": "arm_one",
                    "stages": [
                        {
                            "id": "audit",
                            "role": "postprocess",
                            "argv": [sys.executable, "emit_audit.py", "0.52"],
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
                }],
            },
            workspace=ws,
        )
        aid = reps["arm_one"].body["response"]["attempt"]["attempt_id"]
        inproc.wait(targets=[aid], timeout_s=15.0)

        ro_access = d.AccessContext(
            "loopback-viewer", runtime.namespace_id, "loopback-ro", "worker",
            capabilities=("read", "read:attempt_evidence"),
        )
        auth = HeaderAuth(owners={"secret-own": runtime.owner}, readonly_loopback_access=ro_access)
        app = runtime.create_http_app(auth=auth)
        with TestClient(app) as tc:
            # Unauthenticated loopback GET /api/runs and GET /api/leaderboard MUST return 200 OK!
            r_resp = tc.get("/api/runs", params={"study_id": "s-http", "all": "1", "stages": "1"})
            _chk(r_resp.status_code == 200, f"GET /api/runs failed on readonly loopback: {r_resp.text}")
            r_json = r_resp.json()
            _chk(
                r_json["schema"] == "looplab.runs/v1"
                and r_json["count"] == 1
                and len(r_json["runs"][0]["stages"]) == 2,
                f"Unexpected /api/runs payload: {r_json}",
            )

            lb_resp = tc.get("/api/leaderboard", params={"study_id": "s-http"})
            _chk(lb_resp.status_code == 200, f"GET /api/leaderboard failed on readonly loopback: {lb_resp.text}")
            lb_json = lb_resp.json()
            _chk(
                lb_json["schema"] == "looplab.leaderboard/v1" and lb_json["count"] == 1,
                f"Unexpected /api/leaderboard payload: {lb_json}",
            )

        # CLI `ll ps --stages` alias
        rc_ps, txt_ps = _run_cli(["ps", "s-http", "--all", "--stages"], client=inproc)
        _chk(rc_ps == 0 and "STAGES" in txt_ps and "arm_one" in txt_ps, f"ll ps --stages failed:\n{txt_ps}")

        # MCP `looplab_runs` and `looplab_leaderboard` tools
        mcp = MCPServer(inproc, include_helpers=True)
        tools_res = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_res["result"]["tools"]}  # type: ignore[index]
        _chk({"looplab_runs", "looplab_leaderboard"} <= tool_names, f"Missing new MCP tools: {tool_names}")
        call_runs = mcp.handle({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "looplab_runs", "arguments": {"study_id": "s-http", "all": True, "stages": True}},
        })
        _chk(
            call_runs is not None
            and not call_runs["result"]["isError"]  # type: ignore[index]
            and call_runs["result"]["structuredContent"]["count"] == 1,  # type: ignore[index]
            f"MCP looplab_runs call failed: {call_runs}",
        )

        # `build_meter` shows parallel active_runs and filters out stale fit step on post-fit stages
        snap_obj = runtime.service.status(StatusCommand("s-http", "full"), runtime.owner)
        base_att = snap_obj.attempts[0]
        att_a = d.Attempt(
            attempt_id="att-parallel-a",
            experiment_id=base_att.experiment_id,
            study_id="s-http",
            attempt_no=2,
            protocol_rev=base_att.protocol_rev,
            source_digest=base_att.source_digest,
            applied_config_digest=base_att.applied_config_digest,
            state=d.AttemptState.RUNNING,
            progress={"stage_id": "fit", "step": 500, "total_steps": 1000, "eta_s": 250.0, "timeout_risk": True},
        )
        att_b = d.Attempt(
            attempt_id="att-parallel-b",
            experiment_id=base_att.experiment_id,
            study_id="s-http",
            attempt_no=3,
            protocol_rev=base_att.protocol_rev,
            source_digest=base_att.source_digest,
            applied_config_digest=base_att.applied_config_digest,
            state=d.AttemptState.RUNNING,
            # Stale fit progress while stage 'eval_post' is running
            progress={"stage_id": "fit", "step": 1000, "total_steps": 1000, "eta_s": 0.0},
        )
        st_a = d.StageRun("att-parallel-a", "fit", 1, "fit", "inv-pa", state=d.StageState.RUNNING)
        st_b = d.StageRun("att-parallel-b", "eval_post", 1, "postprocess", "inv-pb", state=d.StageState.RUNNING)
        synth_snap = d.AuthoritySnapshot(
            namespace_id=snap_obj.namespace_id,
            studies=snap_obj.studies,
            revisions=snap_obj.revisions,
            experiments=snap_obj.experiments,
            attempts=(att_a, att_b),
            stages=(st_a, st_b),
        )
        meter_res = build_meter(synth_snap, "s-http")
        _chk(len(d.canonical_json(meter_res)) <= METER_BYTE_LIMIT, "build_meter exceeded 2048-byte limit!")
        res_m = meter_res["resources"]
        _chk(res_m["active_attempt"] == "att-parallel-b", f"Expected active_attempt in meter: {res_m}")
        _chk("step" not in res_m, f"Stale fit step leaked into top-level meter resources for eval_post: {res_m}")
        _chk(
            isinstance(res_m.get("active_runs"), list) and len(res_m["active_runs"]) == 2,
            f"Expected both parallel active_runs in meter: {res_m}",
        )


def test_v271_remote_sync_errors_durable_publish_retries_and_worker_log_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "1")
    with build_local_runtime(tmp_path / "m-state", volatile_demo=True) as runtime:
        sf = runtime.stage_files
        if sf is None:
            raise AssertionError("Expected ManagedStageFiles on LocalRuntime")

        # 1. Flat worker `{out_key: err_msg}` in remote_sync_errors.json is parsed and surfaced in settlement_error!
        inv_sync = "inv-flat-sync-err"
        st_root = sf.root / inv_sync
        work_dir = st_root / "work"
        work_dir.mkdir(parents=True)
        (st_root / "remote_sync_errors.json").write_text(
            json.dumps({"gates": "file exceeds 4 MiB transfer limit"}), encoding="utf-8",
        )
        parsed_errs = sf._read_remote_sync_errors(st_root)
        _chk(parsed_errs == ["gates: file exceeds 4 MiB transfer limit"], f"Flat sync_errors missed: {parsed_errs}")

        spec_missing = d.StageSpec("post", "postprocess", ("python3", "p.py"), outputs={"gates": "gates.json"})
        stg_missing = d.StageRun(
            "att-1", "post", 1, "postprocess", inv_sync, state=d.StageState.RUNNING, spec=spec_missing,
        )
        obs_ok = d.ExecutionObservation(inv_sync, d.ExecutionFence("inc-1", 1), d.StageState.SUCCEEDED)
        settled_bad, _ = sf.settle(stg_missing, obs_ok, runtime.owner)
        _chk(settled_bad.state == d.StageState.FAILED, f"Expected FAILED when output missing: {settled_bad}")
        err_msg = sf.pop_settlement_error(inv_sync) or ""
        _chk(
            "gates: file exceeds 4 MiB transfer limit" in err_msg,
            f"settlement_error omitted flat remote_sync_errors: {err_msg}",
        )

        # 2. Remote worker `last_log_age_s` inside PROGRESS.json is preserved when no local log_path exists!
        inv_prog = "inv-remote-prog"
        prog_work = sf.root / inv_prog / "work"
        prog_work.mkdir(parents=True)
        (prog_work / "PROGRESS.json").write_text(
            json.dumps({"step": 200, "total_steps": 1000, "sec_per_step": 1.5, "last_log_age_s": 742.5}),
            encoding="utf-8",
        )
        stg_prog = d.StageRun(
            "att-2", "fit", 1, "fit", inv_prog, state=d.StageState.RUNNING,
            spec=d.StageSpec("fit", "fit", ("python3", "t.py")),
        )
        live_p = sf.read_live_progress(stg_prog, log_path=None)
        _chk(
            live_p is not None and float(live_p["last_log_age_s"]) >= 742.5,  # type: ignore[arg-type]
            f"Worker last_log_age_s was overwritten with 0.0: {live_p}",
        )

        # 3. Transient `TimeoutExpired` during durable_publish retries (StageState.EXITED) up to 2 times, then succeeds!
        inv_pub_ok = "inv-pub-retry-ok"
        pub_work = sf.root / inv_pub_ok / "work"
        pub_work.mkdir(parents=True)
        (pub_work / "out.json").write_text('{"score": 0.91}\n', encoding="utf-8")
        durable_dst = tmp_path / "durable_fuse" / "out.json"
        spec_pub = d.StageSpec(
            "post",
            "postprocess",
            ("python3", "p.py"),
            outputs={"res": "out.json"},
            durable_publish={"res": str(durable_dst)},
        )
        stg_pub = d.StageRun("att-3", "post", 1, "postprocess", inv_pub_ok, state=d.StageState.RUNNING, spec=spec_pub)
        obs_pub = d.ExecutionObservation(inv_pub_ok, d.ExecutionFence("inc-1", 1), d.StageState.SUCCEEDED)

        real_subproc_run = subprocess.run
        call_counter = [0]

        def _flaky_run(*p_args: Any, **p_kwargs: Any) -> Any:
            cmd = p_args[0] if p_args else p_kwargs.get("args", ())
            if isinstance(cmd, list) and len(cmd) >= 3 and cmd[1] == "-S" and cmd[2] == "-c":
                call_counter[0] += 1
                if call_counter[0] <= 2:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=30.0)
            return real_subproc_run(*p_args, **p_kwargs)

        monkeypatch.setattr(subprocess, "run", _flaky_run)
        s1, _ = sf.settle(stg_pub, obs_pub, runtime.owner)
        _chk(s1.state == d.StageState.EXITED, f"1st transient timeout must return EXITED (retryable), got {s1}")
        s2, _ = sf.settle(stg_pub, obs_pub, runtime.owner)
        _chk(s2.state == d.StageState.EXITED, f"2nd transient timeout must return EXITED (retryable), got {s2}")
        s3, arts3 = sf.settle(stg_pub, obs_pub, runtime.owner)
        _chk(
            s3.state == d.StageState.SUCCEEDED and len(arts3) == 1 and durable_dst.is_file(),
            f"3rd attempt must succeed and materialize durable target, got {s3}",
        )

        # 4. Bounded failure: 3 consecutive transient timeouts transition cleanly to StageState.FAILED!
        inv_pub_fail = "inv-pub-retry-exhausted"
        fail_work = sf.root / inv_pub_fail / "work"
        fail_work.mkdir(parents=True)
        (fail_work / "out.json").write_text('{"score": 0.11}\n', encoding="utf-8")
        stg_pub_fail = d.StageRun(
            "att-4", "post", 1, "postprocess", inv_pub_fail, state=d.StageState.RUNNING, spec=spec_pub,
        )
        obs_pub_fail = d.ExecutionObservation(inv_pub_fail, d.ExecutionFence("inc-1", 1), d.StageState.SUCCEEDED)

        def _always_timeout(*p_args: Any, **p_kwargs: Any) -> Any:
            cmd = p_args[0] if p_args else p_kwargs.get("args", ())
            if isinstance(cmd, list) and len(cmd) >= 3 and cmd[1] == "-S" and cmd[2] == "-c":
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=30.0)
            return real_subproc_run(*p_args, **p_kwargs)

        monkeypatch.setattr(subprocess, "run", _always_timeout)
        f1, _ = sf.settle(stg_pub_fail, obs_pub_fail, runtime.owner)
        f2, _ = sf.settle(stg_pub_fail, obs_pub_fail, runtime.owner)
        f3, _ = sf.settle(stg_pub_fail, obs_pub_fail, runtime.owner)
        _chk(
            f1.state == d.StageState.EXITED
            and f2.state == d.StageState.EXITED
            and f3.state == d.StageState.FAILED,
            f"Expected EXITED, EXITED, FAILED on 3 consecutive timeouts, got {(f1.state, f2.state, f3.state)}",
        )
        exhaust_err = sf.pop_settlement_error(inv_pub_fail) or ""
        _chk("after 3 attempts" in exhaust_err, f"Expected bounded retry count in error: {exhaust_err}")
        monkeypatch.setattr(subprocess, "run", real_subproc_run)


def test_v271_allocator_legacy_migration_required_host_id_quiet_backfill_eta_stage_and_timeout_risk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Helpful error message when user passes named host to host_affinity instead of host_id
    caught_aff: ValueError | None = None
    try:
        d.ResourceSpec(cpu_cores=1, host_affinity="train")
    except ValueError as exc:
        caught_aff = exc
    _chk(
        caught_aff is not None and "host_id='train'" in str(caught_aff),
        f"Expected host_id='train' hint in ResourceSpec ValueError, got {caught_aff}",
    )

    # 2. Backward-compatible SQLite migration of pre-v2.7.1 `allocator.sqlite` without `required_host_id` column!
    legacy_db = tmp_path / "legacy_allocator.sqlite"
    conn = sqlite3.connect(legacy_db)
    with conn:
        conn.execute(
            "CREATE TABLE reservations ("
            "id TEXT PRIMARY KEY, pool TEXT NOT NULL, plan BLOB NOT NULL, "
            "state TEXT NOT NULL DEFAULT 'RESERVED', invocation TEXT UNIQUE, "
            "fence BLOB, runner TEXT, release_proof BLOB)"
        )
        conn.execute("CREATE TABLE occupancy (resource_id TEXT PRIMARY KEY, reservation TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE queue ("
            "sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, pool TEXT NOT NULL, "
            "request BLOB NOT NULL, queued_at REAL NOT NULL, priority INTEGER NOT NULL DEFAULT 0)"
        )
        legacy_spec = d.ResourceSpec(cpu_cores=1)
        conn.execute(
            "INSERT INTO queue(id, pool, request, queued_at, priority) VALUES (?, ?, ?, ?, ?)",
            ("legacy-q1", "cluster", d.canonical_json(legacy_spec), 10.0, 0),
        )
    conn.close()

    nv = AcceleratorVendor.NVIDIA_GPU
    inv = _StaticInventory((
        *_cpu_rows("local", 8, 64000),
        {"id": "local:nvidia:0", "kind": "accelerator", "node": "local", "group": "local",
         "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 0},
        {"id": "local:nvidia:1", "kind": "accelerator", "node": "local", "group": "local",
         "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 1},
        *_cpu_rows("remoteB", 8, 64000),
        {"id": "remoteB:nvidia:0", "kind": "accelerator", "node": "remoteB", "group": "remoteB",
         "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 0},
        {"id": "remoteB:nvidia:1", "kind": "accelerator", "node": "remoteB", "group": "remoteB",
         "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 1},
    ))
    clock_now = [100.0]
    alloc = GangResourceAllocator(
        inv, database=legacy_db, aging_s=30.0, clock=lambda: clock_now[0], store_incarnation=lambda: "inc-m",
    )
    pool = d.PoolRef("cluster")
    try:
        # Legacy queued item dispatches cleanly after migration!
        disp_leg = alloc.dispatch(pool)
        if disp_leg is None or disp_leg.ref.reservation_id != "legacy-q1":
            raise AssertionError(f"Legacy dispatch failed: {disp_leg}")
        f_leg = d.ExecutionFence("inc-m", 1)
        alloc.bind_execution(disp_leg.ref, "inv-leg", f_leg, d.ResourceSpec(cpu_cores=1))
        alloc.release(disp_leg.ref, d.ReleaseProof("inv-leg", f_leg, "p-leg", never_spawned=True))

        # 3. Enqueue `node_exclusive` with `required_host_id='remoteB'` (host_affinity) while remoteB has 1 busy GPU:
        #    MUST NOT block free GPUs on `local`, MUST place strictly on `remoteB` once free, and pass bind_execution!
        plan_b0 = alloc.plan_for(
            d.ResourceSpec(cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=1, host_id="remoteB"),
            pool,
            d.ActionKey("b-fit"),
        )
        if not isinstance(plan_b0, d.AllocationPlan):
            raise AssertionError(f"Expected remoteB fit plan: {plan_b0}")
        rcpt_b0 = alloc.reserve(plan_b0, d.ActionKey("b-fit"))

        sla_orig_req = d.ResourceSpec(
            cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=1,
            reserve_node=True, host_affinity="stage:fit",
        )
        miss_sla = alloc.plan_for(sla_orig_req, pool, d.ActionKey("b-sla"), priority=100, required_host_id="remoteB")
        _chk(isinstance(miss_sla, NoPlacement), f"Expected NoPlacement while remoteB busy, got {miss_sla}")
        alloc.enqueue(sla_orig_req, pool, d.ActionKey("b-sla"), priority=100, required_host_id="remoteB")
        clock_now[0] = 200.0  # aged + higher priority!

        # Free GPUs on `local` MUST NOT be blocked by remoteB's queued quiet_host waiter!
        plan_loc = alloc.plan_for(
            d.ResourceSpec(cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=2, host_id="local"),
            pool,
            d.ActionKey("loc-fit"),
        )
        if not isinstance(plan_loc, d.AllocationPlan):
            raise AssertionError(f"Cross-host false block on local! got {plan_loc}")
        rcpt_loc = alloc.reserve(plan_loc, d.ActionKey("loc-fit"))

        # Meanwhile a new GPU job on `remoteB` IS blocked by remoteB's high-prio drain waiter!
        blocked_b = alloc.plan_for(
            d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=1, host_id="remoteB"),
            pool,
            d.ActionKey("b-intruder"),
        )
        _chk(isinstance(blocked_b, NoPlacement), f"Expected remoteB drain protection, got {blocked_b}")

        # Release remoteB's active fit -> dispatch() places `b-sla` strictly on remoteB and bind_execution succeeds!
        alloc.bind_execution(rcpt_b0.ref, "inv-b0", f_leg)
        alloc.release(rcpt_b0.ref, d.ReleaseProof("inv-b0", f_leg, "p-b0", never_spawned=True))
        disp_sla = alloc.dispatch(pool)
        if disp_sla is None or disp_sla.ref.reservation_id != "b-sla" or not all(
            rid.startswith("remoteB:") for rid in disp_sla.plan.resource_ids if not rid.startswith("ram:")
        ):
            raise AssertionError(f"Expected b-sla dispatched strictly on remoteB, got {disp_sla}")
        # Critical check: `disp_sla.plan.request == sla_orig_req` so bind_execution with original spec succeeds!
        alloc.bind_execution(disp_sla.ref, "inv-bsla", f_leg, sla_orig_req)
        alloc.release(disp_sla.ref, d.ReleaseProof("inv-bsla", f_leg, "p-bsla", never_spawned=True))
        alloc.bind_execution(rcpt_loc.ref, "inv-loc", f_leg)
        alloc.release(rcpt_loc.ref, d.ReleaseProof("inv-loc", f_leg, "p-loc", never_spawned=True))

        # 4. Default priority=0 `reserve_node=True` uses `backfill` once aged: allows 0-GPU & short GPU, blocks 9h fit!
        p_long = alloc.plan_for(
            d.ResourceSpec(cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=1, host_id="local"),
            pool,
            d.ActionKey("loc-running"),
        )
        if not isinstance(p_long, d.AllocationPlan):
            raise AssertionError(f"Expected p_long AllocationPlan, got {p_long}")
        r_long = alloc.reserve(p_long, d.ActionKey("loc-running"))
        eta_map = {r_long.ref: 900.0}

        quiet_default = d.ResourceSpec(
            cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=1, reserve_node=True,
        )
        alloc.enqueue(quiet_default, pool, d.ActionKey("loc-quiet-def"), priority=0, required_host_id="local")
        clock_now[0] = 300.0  # aged (> 30s)!

        # 9-hour fit (32400s > 900s - 60s) on local is blocked so quiet_host never starves for 9 hours!
        p_9h = alloc.plan_for(
            d.ResourceSpec(cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=1, host_id="local"),
            pool,
            d.ActionKey("loc-9h-fit"),
            running_eta_s=eta_map,
            request_duration_s=32400.0,
        )
        _chk(isinstance(p_9h, NoPlacement), f"Default backfill failed to block 9h fit after aging: {p_9h}")

        # Short 120s predict (120s <= 900s - 60s) and 0-GPU CPU stage ARE allowed in backfill window!
        p_short = alloc.plan_for(
            d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=1, host_id="local"),
            pool,
            d.ActionKey("loc-short-pred"),
            running_eta_s=eta_map,
            request_duration_s=120.0,
        )
        _chk(isinstance(p_short, d.AllocationPlan), f"Default backfill blocked short 120s GPU stage: {p_short}")
        p_cpu = alloc.plan_for(
            d.ResourceSpec(cpu_cores=2, host_id="local"),
            pool,
            d.ActionKey("loc-0gpu-eval"),
            running_eta_s=eta_map,
        )
        _chk(isinstance(p_cpu, d.AllocationPlan), f"Default backfill blocked 0-GPU CPU stage: {p_cpu}")

        # Multi-host equal-priority protection (no early `break` in `_blocking_protection`!):
        # Enqueue a 2nd priority=0 aged drain waiter on `remoteB` while `remoteB` is busy -> BOTH hosts protected!
        p_b_busy = alloc.plan_for(
            d.ResourceSpec(cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=1, host_id="remoteB"),
            pool,
            d.ActionKey("remB-running"),
            running_eta_s=eta_map,
        )
        if not isinstance(p_b_busy, d.AllocationPlan):
            raise AssertionError(f"Expected remoteB busy plan, got {p_b_busy}")
        r_b_busy = alloc.reserve(p_b_busy, d.ActionKey("remB-running"))
        eta_both = {r_long.ref: 900.0, r_b_busy.ref: 900.0}
        alloc.enqueue(
            d.ResourceSpec(
                cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=1,
                reserve_node=True, node_reservation_mode="drain",
            ),
            pool,
            d.ActionKey("remB-quiet-second"),
            priority=0,
            required_host_id="remoteB",
        )
        clock_now[0] = 400.0  # both equal-priority waiters are aged!
        p_b_blocked = alloc.plan_for(
            d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=1, host_id="remoteB"),
            pool,
            d.ActionKey("remB-9h-fit"),
            running_eta_s=eta_both,
            request_duration_s=32400.0,
        )
        _chk(
            isinstance(p_b_blocked, NoPlacement),
            f"Early break left second host remoteB unprotected! got {p_b_blocked}",
        )
    finally:
        alloc.close()

    # 5. Supervisor `_compute_running_eta_s` checks `stage_id` match + `_observe_active` & `doctor` flag `timeout_risk`!
    monkeypatch.setenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "1")
    ws_doc = tmp_path / "ws_doc"
    _init_project_repo(ws_doc)
    (ws_doc / "slow_step.py").write_text(
        "import json, os, pathlib, time\n"
        "p = pathlib.Path(os.environ['LOOPLAB_PROGRESS_PATH'])\n"
        "p.write_text(json.dumps({'step': 10, 'total_steps': 1000, 'sec_per_step': 50.0, 'eta_s': 49500.0}))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    _git(ws_doc, "add", ".")
    _git(ws_doc, "commit", "-m", "slow step")
    with build_local_runtime(tmp_path / "sup-state", volatile_demo=True, workspace=ws_doc) as runtime:
        t0 = runtime.supervisor._utcnow() - timedelta(seconds=600)
        att_stale = d.Attempt(
            attempt_id="att-eta",
            experiment_id="exp-eta",
            study_id="s-eta",
            attempt_no=1,
            protocol_rev=1,
            source_digest="0" * 64,
            applied_config_digest="0" * 64,
            state=d.AttemptState.RUNNING,
            # Stale fit progress has eta_s=0.0 while eval_long (timeout_s=2400) is running!
            progress={"stage_id": "fit", "step": 1000, "total_steps": 1000, "eta_s": 0.0},
        )
        st_eval = d.StageRun(
            attempt_id="att-eta",
            stage_id="eval_long",
            run_no=1,
            role="postprocess",
            invocation_key="inv-eval-long",
            state=d.StageState.RUNNING,
            reservation_ref=d.ReservationRef("res-eval-long"),
            started_at_utc=t0,
            spec=d.StageSpec("eval_long", "postprocess", ("python3", "e.py"), timeout_s=2400),
        )
        snap_eta = d.AuthoritySnapshot(attempts=(att_stale,), stages=(st_eval,))
        etas_computed = runtime.supervisor._compute_running_eta_s(snap_eta)
        rem_est = etas_computed[d.ReservationRef("res-eval-long")]
        _chk(1700.0 <= rem_est <= 1850.0, f"Stale fit eta_s=0.0 poisoned running_eta_s! got {rem_est}")

        # Live stage with timeout_s=100, eta_s=49500 -> supervisor sets timeout_risk=True & doctor shows extend-timeout!
        runtime.supervisor._interval = 0.03
        runtime.supervisor._progress_interval_s = 0.01
        runtime.supervisor.start()
        doc_client = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(["start", "s-risk", "--workspace", str(ws_doc), "--json"], client=doc_client)
        risk_reps = submit_multi_arm(
            doc_client,
            {
                "schema_version": RECIPE_SCHEMA_V25,
                "study_id": "s-risk",
                "eval_contract_id": "main_v1",
                "arms": [{
                    "arm_id": "arm_slow",
                    "stages": [{
                        "id": "fit",
                        "role": "fit",
                        "argv": [sys.executable, "slow_step.py"],
                        "timeout_s": 100,
                    }],
                }],
            },
            workspace=ws_doc,
        )
        slow_aid = risk_reps["arm_slow"].body["response"]["attempt"]["attempt_id"]
        found_risk = False
        for _ in range(80):
            cur_snap = doc_client.status(study_id="s-risk", detail="full")
            cur_att = next((a for a in cur_snap["attempts"] if a["attempt_id"] == slow_aid), None)
            if cur_att and (cur_att.get("progress") or {}).get("timeout_risk") is True:
                found_risk = True
                break
            import time as _t
            _t.sleep(0.05)
        _chk(found_risk, "Supervisor failed to record timeout_risk=True on overrun ETA!")
        doc_rep = cli.run_doctor(
            state_dir=tmp_path / "sup-state",
            workspace=ws_doc,
            client=doc_client,
            explicit_state_dir=True,
        )
        _chk(
            any("TIMEOUT_RISK" in w and "ll stage extend-timeout" in w for w in doc_rep.body.get("warnings", ())),
            f"ll doctor missed TIMEOUT_RISK warning: {doc_rep.body.get('warnings')}",
        )
        _run_cli(["cancel", slow_aid, "--study", "s-risk", "--json"], client=doc_client)


def test_v271_multi_target_durable_publish_preflight_checks_and_leaderboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "1")
    ws = tmp_path / "ws_lb"
    _init_project_repo(ws)
    (ws / "emit_audit.py").write_text(
        "import json, os, pathlib, sys\n"
        "obj = {'primary_score': float(sys.argv[1]), 'tail_recall': float(sys.argv[2]), 'latency_ms': 8.1}\n"
        "pathlib.Path(os.environ['LOOPLAB_OUT_DIR'], 'audit.json').write_text(json.dumps(obj))\n",
        encoding="utf-8",
    )
    (ws / "bench_fail.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "init multi-publish and leaderboard repo")

    pub_dir_a = tmp_path / "pub_a"
    pub_dir_b = tmp_path / "pub_b"

    with build_local_runtime(tmp_path / "lb-state", volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.03
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        _run_cli(["start", "s-lb", "--workspace", str(ws), "--json"], client=client)

        # 1. Pre-flight check: unknown host_id -> UNKNOWN_OR_OFFLINE_HOST; benchmark optional=False -> warning
        bad_host_recipe = {
            "schema_version": RECIPE_SCHEMA_V25,
            "study_id": "s-lb",
            "eval_contract_id": "main_v1",
            "arms": [{
                "arm_id": "arm_ghost",
                "stages": [
                    {
                        "id": "audit",
                        "role": "postprocess",
                        "argv": [sys.executable, "emit_audit.py", "0.40", "0.40"],
                        "outputs": {"audit": "audit.json"},
                        "resources": {"cpus": 1, "host_id": "ghost_worker"},
                        "durable_publish": {"audit": "/tmp/ephemeral_only_test.json"},
                    },
                    {
                        "id": "bench_sla",
                        "role": "benchmark",
                        "needs": ["audit"],
                        "argv": [sys.executable, "bench_fail.py"],
                        "optional": False,
                    },
                ],
            }],
        }
        prev_host = preview_multi_arm(bad_host_recipe, workspace=ws, client=client)
        _chk(
            prev_host["ready"] is False
            and any(e.get("code") == "UNKNOWN_OR_OFFLINE_HOST" for e in prev_host["errors"]),
            f"Expected UNKNOWN_OR_OFFLINE_HOST error in preview: {prev_host}",
        )
        _chk(
            any("optional=False" in w for w in prev_host["warnings"])
            and any("ephemeral" in w for w in prev_host["warnings"]),
            f"Expected benchmark optional=False and ephemeral durable_publish warnings: {prev_host['warnings']}",
        )

        # 2. Submit 3 arms:
        #    - ctrl_base (SUCCEEDED + VALID_OBSERVED, score=0.40)
        #    - cand_clean (SUCCEEDED + VALID_OBSERVED, score=0.46, multi-target durable_publish with placeholders!)
        #    - cand_partial (VALID_OBSERVED score=0.51, but non-optional bench_sla fails -> attempt FAILED!)
        wave_recipe = {
            "schema_version": RECIPE_SCHEMA_V25,
            "study_id": "s-lb",
            "eval_contract_id": "main_v1",
            "arms": [
                {
                    "arm_id": "ctrl_base",
                    "stages": [
                        {
                            "id": "audit",
                            "role": "postprocess",
                            "argv": [sys.executable, "emit_audit.py", "0.40", "0.38"],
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
                    "arm_id": "cand_clean",
                    "control_exp_id": None,
                    "stages": [
                        {
                            "id": "audit",
                            "role": "postprocess",
                            "argv": [sys.executable, "emit_audit.py", "0.46", "0.44"],
                            "outputs": {"audit": "audit.json"},
                            "durable_publish": {
                                "audit": [
                                    str(pub_dir_a / "{study_id}" / "{stage_id}_copy1.json"),
                                    str(pub_dir_b / "{attempt_id}" / "copy2.json"),
                                ],
                            },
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
                    "arm_id": "cand_partial",
                    "stages": [
                        {
                            "id": "audit",
                            "role": "postprocess",
                            "argv": [sys.executable, "emit_audit.py", "0.51", "0.48"],
                            "outputs": {"audit": "audit.json"},
                        },
                        {
                            "id": "score",
                            "role": "score",
                            "needs": ["audit"],
                            "inputs": {"audit": "stage:audit/audit"},
                            "evaluator_ref": "contract:main_v1",
                        },
                        {
                            "id": "bench_sla",
                            "role": "benchmark",
                            "needs": ["score"],
                            "argv": [sys.executable, "bench_fail.py"],
                        },
                    ],
                },
            ],
        }
        reps = submit_multi_arm(client, wave_recipe, workspace=ws)
        aids = [r.body["response"]["attempt"]["attempt_id"] for r in reps.values()]
        for aid_item in aids:
            client.wait(targets=[aid_item], timeout_s=15.0)

        clean_aid = reps["cand_clean"].body["response"]["attempt"]["attempt_id"]
        target_1 = pub_dir_a / "s-lb" / "audit_copy1.json"
        target_2 = pub_dir_b / clean_aid / "copy2.json"
        _chk(
            target_1.is_file() and target_2.is_file(),
            f"Multi-target durable_publish missed files: {target_1}, {target_2}",
        )
        _chk(
            hashlib.sha256(target_1.read_bytes()).hexdigest() == hashlib.sha256(target_2.read_bytes()).hexdigest(),
            "Multi-target durable_publish copies have mismatched SHA-256!",
        )

        # 3. `ll leaderboard` without `--include-partial-valid` shows 2 clean runs and notes 1 hidden partial-valid
        rc_lb1, lb1 = _run_cli(
            ["leaderboard", "s-lb", "--anchor", "ctrl_base", "--gate", "prod_gate", "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(
            rc_lb1 == 0 and lb1["count"] == 2 and lb1["hidden_partial_valid_count"] == 1,
            f"Unexpected default leaderboard: {lb1}",
        )
        _chk(lb1["entries"][0]["arm_name"] == "cand_clean", f"Expected cand_clean #1: {lb1['entries']}")

        # With `--include-partial-valid`, `cand_partial` (0.51) ranks #1 (`partial_valid=True, failed_stage=bench_sla`)!
        rc_lb2, lb2 = _run_cli(
            [
                "leaderboard", "s-lb",
                "--anchor", "ctrl_base",
                "--gate", "prod_gate",
                "--include-partial-valid",
                "--workspace", str(ws),
                "--json",
            ],
            client=client,
        )
        _chk(rc_lb2 == 0 and lb2["count"] == 3, f"Expected 3 entries with --include-partial-valid: {lb2}")
        top_entry = lb2["entries"][0]
        _chk(
            top_entry["arm_name"] == "cand_partial"
            and top_entry["partial_valid"] is True
            and top_entry["failed_stage"] == "bench_sla"
            and top_entry["gate_status"] == "PASS"
            and abs(float(top_entry["delta_vs_anchor"]) - 0.11) < 1e-6,
            f"Partial-valid leaderboard entry malformed: {top_entry}",
        )
        rc_md, md_txt = _run_cli(
            ["leaderboard", "s-lb", "--anchor", "ctrl_base", "--include-partial-valid", "--markdown"],
            client=client,
        )
        _chk(
            rc_md == 0 and "`FAILED*`" in md_txt and "`cand_partial`" in md_txt,
            f"Bad markdown leaderboard:\n{md_txt}",
        )

        # 4. Pre-flight check: mutate `eval_main.py` & `evaluators.yaml` without `ll amend` -> CLOSURE_SHA256_DRIFT!
        (ws / "eval_main.py").write_text(
            (ws / "eval_main.py").read_text(encoding="utf-8") + "# evaluator comment bump\n",
            encoding="utf-8",
        )
        new_digest = compute_closure_digest(ws, ("python3", "eval_main.py"), ("eval_main.py",))
        ev_doc = yaml.safe_load((ws / ".looplab" / "evaluators.yaml").read_text(encoding="utf-8"))
        ev_doc["evaluators"][0]["closure_sha256"] = new_digest
        (ws / ".looplab" / "evaluators.yaml").write_text(yaml.safe_dump(ev_doc, sort_keys=False), encoding="utf-8")

        drift_prev = preview_multi_arm(
            {
                "schema_version": RECIPE_SCHEMA_V25,
                "study_id": "s-lb",
                "eval_contract_id": "main_v1",
                "arms": [{
                    "arm_id": "arm_drift",
                    "stages": [
                        {
                            "id": "audit",
                            "role": "postprocess",
                            "argv": [sys.executable, "emit_audit.py", "0.45", "0.42"],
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
                }],
            },
            workspace=ws,
            client=client,
        )
        _chk(
            drift_prev["ready"] is False
            and any(
                e.get("code") == "CLOSURE_SHA256_DRIFT"
                and "ll amend s-lb --add-contract main_v1" in str(e.get("hint"))
                for e in drift_prev["errors"]
            ),
            f"Expected CLOSURE_SHA256_DRIFT with ll amend hint in preview_multi_arm: {drift_prev}",
        )
