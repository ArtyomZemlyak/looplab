"""LoopLab v2.8.0 reliability & safety tests (strictly CPU-only, python -O safe).

Covers:
  1. Disk Pressure re-check at spawn time (LocalProcessBackend, CompositeComputeBackend,
     WorkerHTTPApp.handle_launch, WorkerHTTPApp.handle_snapshot_upload, idempotent retry).
  2. Race protection between prune and launch (remote worker concurrent copytree + prune,
     CAS pinning, protected_invocations, local multi-stage active attempt + shard-lock protection).
  3. Scratch directory resolution off /tmp (/kube) into /dev/shm or --scratch-dir.
  4. Layer B summary visibility alongside Layer A in evaluate_gate_spec, verdict, and ll status
     without breaking Layer A blocking gate semantics.
  5. Per-target reporting auto_obligations=false & exploratory pilot routing isolation.
  6. Zero bare assert statements in production looplab/ code.
"""

from __future__ import annotations

import ast
import fcntl
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from typing import Any
from unittest.mock import patch

import pytest

import looplab
from looplab import __version__
from looplab.adapters.compute.accelerators import CPUProvider, LocalInventoryProvider
from looplab.adapters.compute.allocator import GangResourceAllocator
from looplab.adapters.compute.local_process import LocalProcessBackend
from looplab.adapters.compute.remote_worker import (
    CompositeComputeBackend,
    RemoteHTTPComputeBackend,
    WorkerHTTPApp,
    WorkerHTTPServer,
)
from looplab.bootstrap import build_local_runtime
from looplab.clients.cli import (
    _enrich_status_gate_summary,
    _parser,
    verdict_evaluate_cmd,
)
from looplab.clients.sdk import LoopLabClient, Reply
from looplab.clients.tables import format_status_table, format_verdict_eval_table
from looplab.core.meter import METER_BYTE_LIMIT
from looplab.core.policy import compute_reporting_debt, evaluate_gate_spec, resolve_report_targets
from looplab.protocol import commands as cmd
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.managed_stage import capture_source_with_git, prune_completed_stage_work
from looplab.runtime.project_config import discover_project_config
from looplab.runtime.scratch import resolve_scratch_dir, scratch_tempdir


def _chk(cond: object, msg: str = "") -> None:
    if not cond:
        raise AssertionError(msg or "v2.8.0 check failed")


def _make_grant(
    invocation_key: str,
    cwd: Path,
    argv: tuple[str, ...] = (sys.executable, "-c", "print('ok')"),
    *,
    fence: d.ExecutionFence | None = None,
    reservation: d.ReservationRef | None = None,
    resources: d.ResourceSpec | None = None,
) -> d.ExecutionGrant:
    spec = d.StageSpec(
        stage_id="fit",
        role="train",
        argv=argv,
        cwd=str(cwd),
        resources=resources or d.ResourceSpec(cpu_cores=1, accelerator_count=0),
        timeout_s=30.0,
    )
    eff_fence = fence or d.ExecutionFence("inc-v280", 1)
    eff_res = reservation or d.ReservationRef(f"res-{invocation_key}")
    return d.ExecutionGrant(
        invocation_key=invocation_key,
        fence=eff_fence,
        reservation=eff_res,
        boundary=d.BoundaryRef(f"bnd-{invocation_key}"),
        stage=spec,
        request_digest=d.content_digest(spec),
    )


def test_v280_version_and_zero_bare_asserts_in_prod() -> None:
    _chk(__version__ == "2.8.0", f"Expected version 2.8.0, got {__version__}")
    repo_root = Path(__file__).resolve().parents[1]
    looplab_dir = repo_root / "looplab"
    hits: list[tuple[str, int]] = []
    for py_file in sorted(looplab_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                hits.append((str(py_file.relative_to(repo_root)), node.lineno))
    _chk(not hits, f"Bare assert statements found in production looplab/ code: {hits}")


def test_v280_disk_pressure_recheck_at_local_and_remote_spawn(tmp_path: Path) -> None:
    # 1. LocalProcessBackend directly refuses spawn under disk pressure with RESOURCE_BUSY + never_spawned=True
    local_state = tmp_path / "local-proc"
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True)
    pressured = {"active": True}

    def _health_fn() -> dict[str, object]:
        if pressured["active"]:
            return {
                "disk_pressure": True,
                "admitting": False,
                "root_low": True,
                "shm_low": False,
                "reasons": ["root '/' low: 5.0 GiB < 15.0 GiB"],
            }
        return {"disk_pressure": False, "admitting": True, "reasons": []}

    backend = LocalProcessBackend(local_state, disk_health_provider=_health_fn)
    grant = _make_grant("inv-local-pressure", work_dir)
    caught: ProtocolError | None = None
    try:
        backend.launch(grant)
    except ProtocolError as exc:
        caught = exc
    _chk(caught is not None, "Expected local spawn to fail under disk pressure")
    _chk(caught.code == ErrorCode.RESOURCE_BUSY, f"Expected RESOURCE_BUSY, got {caught.code}")
    _chk(caught.detail.retryable is True, "Disk pressure spawn refusal must be retryable")
    _chk(getattr(caught, "never_spawned", False) is True, "Expected never_spawned=True on disk pressure refusal")
    _chk(not (local_state / f"{d.content_digest('inv-local-pressure')}.json").exists(), "No custody record should exist")

    # Once pressure clears, launch succeeds; then even if pressure returns, idempotent retry still returns receipt
    pressured["active"] = False
    rcpt = backend.launch(grant)
    _chk(bool(rcpt.ref.native_id), "Expected valid launch receipt once pressure clears")
    pressured["active"] = True
    rcpt_retry = backend.launch(grant)
    _chk(rcpt_retry.ref == rcpt.ref, "Idempotent retry of already-launched stage must still succeed")

    # 2. CompositeComputeBackend wires local_disk_health into attached LocalProcessBackend
    comp_dir = tmp_path / "composite"
    comp = CompositeComputeBackend(
        local=None,
        local_inventory=LocalInventoryProvider(accelerators=()),
        state_dir=comp_dir,
        min_root_free_gib=999_999.0,  # Guaranteed to trip disk pressure
    )
    loc2 = LocalProcessBackend(comp_dir / "proc")
    comp.attach_local(loc2)
    grant2 = _make_grant("inv-composite-pressure", work_dir)
    caught2: ProtocolError | None = None
    try:
        comp.launch(grant2)
    except ProtocolError as exc:
        caught2 = exc
    _chk(caught2 is not None and caught2.code == ErrorCode.RESOURCE_BUSY, f"Expected RESOURCE_BUSY, got {caught2}")
    _chk(getattr(caught2, "never_spawned", False) is True, "Expected never_spawned=True on composite local refusal")

    # 3. Remote WorkerHTTPApp re-checks disk pressure in handle_launch AND handle_snapshot_upload
    worker_state = tmp_path / "worker-state"
    token = "secret-v280-token"
    app = WorkerHTTPApp(
        host_id="worker-p",
        state_dir=worker_state,
        token=token,
        inventory_provider=LocalInventoryProvider(cpu=CPUProvider(node="worker-p"), accelerators=()),
        min_root_free_gib=0.0,
        min_shm_free_gib=0.0,
        min_state_free_gib=0.0,
    )
    with WorkerHTTPServer(("127.0.0.1", 0), app) as srv:
        alloc = GangResourceAllocator(
            LocalInventoryProvider(cpu=CPUProvider(node="worker-p"), accelerators=()),
            database=":memory:",
            store_incarnation=lambda: "inc-w",
        )
        try:
            remote = RemoteHTTPComputeBackend(
                url=srv.url,
                token=token,
                host_id="worker-p",
                allocator=alloc,
                state_dir=tmp_path / "coord-remote",
            )
            # Upload snapshot while worker is healthy (simulates admission-time pass)
            src_dir = tmp_path / "src-ok"
            src_dir.mkdir()
            (src_dir / "run.py").write_text("print('hi')\n", encoding="utf-8")
            dig, hit = remote.ensure_snapshot(src_dir)
            _chk(not hit and len(dig) == 64, "Initial snapshot upload should succeed")

            # Plan & reserve while worker is healthy (admission-time pass)
            res_req = d.ResourceSpec(cpu_cores=1, accelerator_count=0, host_id="worker-p")
            pool_ref = d.PoolRef("worker-p")
            plan = alloc.plan(res_req, alloc.inventory(pool_ref))
            _chk(isinstance(plan, d.AllocationPlan), f"Expected AllocationPlan, got {plan}")
            res_rcpt = alloc.reserve(plan, d.ActionKey("act-remote-pressure"))
            _chk(isinstance(res_rcpt, d.ReservationReceipt), f"Expected ReservationReceipt, got {res_rcpt}")

            # Now disk fills up AFTER admission/reservation and BEFORE spawn!
            app.min_root_free_gib = 999_999.0
            fence = d.ExecutionFence("inc-w", 1)
            r_grant = _make_grant(
                "inv-remote-pressure", src_dir, fence=fence, reservation=res_rcpt.ref, resources=res_req,
            )
            r_err: ProtocolError | None = None
            try:
                remote.launch_prepared(
                    r_grant,
                    src_dir,
                    {"LOOPLAB_RUN_DIR": str(tmp_path / "run-remote-p")},
                )
            except ProtocolError as exc:
                r_err = exc
            _chk(r_err is not None, "Expected remote launch to fail under spawn-time disk pressure")
            _chk(r_err.code == ErrorCode.RESOURCE_BUSY, f"Expected RESOURCE_BUSY, got {r_err.code}: {r_err}")
            _chk(r_err.detail.retryable is True, "Remote disk pressure refusal must be retryable")
            _chk(getattr(r_err, "never_spawned", False) is True, "Expected never_spawned=True on remote 409 refusal")
            # Stage-work must NOT have been copied under disk pressure
            _chk(
                not (app.stage_work_dir / d.content_digest("inv-remote-pressure") / "work").exists(),
                "Worker must not copytree snapshot when disk pressure blocks spawn",
            )

            # New snapshot upload under disk pressure is also rejected with retryable RESOURCE_BUSY
            src_dir2 = tmp_path / "src-new"
            src_dir2.mkdir()
            (src_dir2 / "other.py").write_text("print('other')\n", encoding="utf-8")
            snap_err: ProtocolError | None = None
            try:
                remote.ensure_snapshot(src_dir2)
            except ProtocolError as exc:
                snap_err = exc
            _chk(
                snap_err is not None and snap_err.code == ErrorCode.RESOURCE_BUSY and snap_err.detail.retryable,
                f"Expected retryable RESOURCE_BUSY on snapshot upload under disk pressure, got {snap_err}",
            )

            # Once disk pressure clears, the unbound reservation can be cleanly launched!
            app.min_root_free_gib = 0.0
            r_rcpt = remote.launch_prepared(
                r_grant,
                src_dir,
                {"LOOPLAB_RUN_DIR": str(tmp_path / "run-remote-p")},
            )
            _chk(bool(r_rcpt.ref.native_id), "Expected remote launch to succeed once disk pressure clears")
        finally:
            alloc.close()


def test_v280_prune_vs_launch_race_protection_remote_and_local(tmp_path: Path) -> None:
    # 1. Remote worker: concurrent handle_prune during a slow copytree inside handle_launch
    worker_state = tmp_path / "w-race"
    token = "race-token"
    app = WorkerHTTPApp(
        host_id="worker-r",
        state_dir=worker_state,
        token=token,
        inventory_provider=LocalInventoryProvider(cpu=CPUProvider(node="worker-r"), accelerators=()),
        min_root_free_gib=0.0,
        min_shm_free_gib=0.0,
        min_state_free_gib=0.0,
    )
    # Seed two CAS snapshots: old unused + active target being launched
    old_cas_dig = "a" * 64
    new_cas_dig = "b" * 64
    for dig_val, content, mtime_off in ((old_cas_dig, "old", -3600.0), (new_cas_dig, "new", -120.0)):
        cdir = app.cas_dir / dig_val
        cdir.mkdir(parents=True)
        (cdir / "script.py").write_text(f"print({content!r})\n", encoding="utf-8")
        rdy = app.cas_dir / f"{dig_val}.ready"
        rdy.write_text("1\n", encoding="utf-8")
        ts = time.time() + mtime_off
        os.utime(rdy, (ts, ts))

    # Also seed a third newer CAS snapshot so new_cas_dig is NOT protected by keep_cas_last=1!
    newest_cas_dig = "c" * 64
    (app.cas_dir / newest_cas_dig).mkdir(parents=True)
    (app.cas_dir / newest_cas_dig / "x.py").write_text("print('newest')\n", encoding="utf-8")
    (app.cas_dir / f"{newest_cas_dig}.ready").write_text("1\n", encoding="utf-8")

    # Seed an old settled stage-work that SHOULD be pruned
    settled_inv = "inv-old-settled"
    settled_dig = d.content_digest(settled_inv)
    (app.stage_work_dir / settled_dig / "work").mkdir(parents=True)
    (app.stage_work_dir / settled_dig / "work" / "out.txt").write_text("settled", encoding="utf-8")
    (app.processes_dir / f"{settled_dig}.json").write_text(
        json.dumps({"settled": {"state": "SUCCEEDED"}}), encoding="utf-8",
    )

    # Seed a protected settled stage-work passed via protected_invocations
    prot_inv = "inv-protected-queued-parent"
    prot_dig = d.content_digest(prot_inv)
    (app.stage_work_dir / prot_dig / "work").mkdir(parents=True)
    (app.processes_dir / f"{prot_dig}.json").write_text(
        json.dumps({"settled": {"state": "SUCCEEDED"}}), encoding="utf-8",
    )

    # Launch a new stage whose copytree pauses mid-flight while handle_prune runs concurrently!
    copy_entered = threading.Event()
    allow_copy_finish = threading.Event()
    real_copytree = shutil.copytree

    def _slow_copytree(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        # Backdate stage_root mtime > 60s to ensure age heuristic alone could NOT save it!
        stage_dir_path = Path(dst).parent
        old_ts = time.time() - 600.0
        os.utime(stage_dir_path, (old_ts, old_ts))
        copy_entered.set()
        allow_copy_finish.wait(timeout=5.0)
        return real_copytree(src, dst, *args, **kwargs)

    launch_inv = "inv-launching-now"
    launch_dig = d.content_digest(launch_inv)
    grant = _make_grant(launch_inv, tmp_path, argv=(sys.executable, "script.py"))
    launch_result: dict[str, Any] = {}

    def _run_launch() -> None:
        with patch("looplab.adapters.compute.remote_worker.shutil.copytree", side_effect=_slow_copytree):
            st, body = app.handle_launch({
                "grant": json.loads(d.canonical_json(grant)),
                "source_digest": new_cas_dig,
                "stage_cwd_rel": ".",
                "assigned_devices": [],
            })
            launch_result["status"] = st
            launch_result["body"] = body

    t_launch = threading.Thread(target=_run_launch)
    t_launch.start()
    _chk(copy_entered.wait(timeout=5.0), "Slow copytree was never entered")

    # Run handle_prune concurrently while handle_launch holds digest lock + CAS pin + .preparing.json!
    prune_result: dict[str, Any] = {}

    def _run_prune() -> None:
        st, body = app.handle_prune({
            "keep_last": 0,
            "keep_failed": False,
            "keep_cas_last": 1,
            "protected_invocations": [prot_inv],
        })
        prune_result["status"] = st
        prune_result["body"] = body

    t_prune = threading.Thread(target=_run_prune)
    t_prune.start()
    time.sleep(0.15)
    allow_copy_finish.set()
    t_launch.join(timeout=10.0)
    t_prune.join(timeout=10.0)

    _chk(launch_result.get("status") == 200, f"Concurrent launch failed: {launch_result}")
    _chk(prune_result.get("status") == 200, f"Concurrent prune failed: {prune_result}")
    p_body = prune_result["body"]
    _chk(settled_dig in p_body["removed_stage_work"], f"Settled stage should be pruned: {p_body}")
    _chk(launch_dig not in p_body["removed_stage_work"], f"Launching stage was pruned! {p_body}")
    _chk(prot_dig not in p_body["removed_stage_work"], f"Protected invocation was pruned! {p_body}")
    _chk(old_cas_dig in p_body["removed_cas"], f"Unused old CAS should be pruned: {p_body}")
    _chk(new_cas_dig not in p_body["removed_cas"], f"In-flight CAS snapshot was pruned! {p_body}")
    _chk((app.stage_work_dir / launch_dig / "work" / "script.py").is_file(), "Launching stage work missing!")
    _chk((app.cas_dir / new_cas_dig / "script.py").is_file(), "In-flight CAS snapshot missing!")
    _chk(not (app.stage_work_dir / launch_dig / ".preparing.json").exists(), ".preparing.json must be cleaned up")

    # 2. Local prune_completed_stage_work: protects active/queued multi-stage attempts, .preparing.json, and locked shards
    sw_root = tmp_path / "local-state" / "stage-work"
    locks_dir = tmp_path / "local-state" / "locks"
    locks_dir.mkdir(parents=True)
    for inv_name in ("inv-att-a-s1", "inv-att-b-done", "inv-prep", "inv-locked"):
        (sw_root / inv_name / "work").mkdir(parents=True)
        (sw_root / inv_name / "work" / "data.bin").write_bytes(b"z" * 128)
    (sw_root / "inv-prep" / ".preparing.json").write_text("{}", encoding="utf-8")

    # Hold the launch shard lock for inv-locked
    shard_id = int(d.content_digest("inv-locked")[:2], 16) % 16
    lock_file = locks_dir / f"launch-shard-{shard_id:02x}.lock"
    stages = [
        # Attempt A: stage 1 SUCCEEDED, but stage 2 is QUEUED -> stage 1 must NOT be pruned!
        {"invocation_key": "inv-att-a-s1", "attempt_id": "att-a", "state": "SUCCEEDED", "termination_confirmed": True, "release_pending": False},
        {"invocation_key": "inv-att-a-s2", "attempt_id": "att-a", "state": "READY", "termination_confirmed": False, "release_pending": False},
        # Attempt B: fully terminal -> eligible for prune
        {"invocation_key": "inv-att-b-done", "attempt_id": "att-b", "state": "SUCCEEDED", "termination_confirmed": True, "release_pending": False},
        # Marked preparing on disk
        {"invocation_key": "inv-prep", "attempt_id": "att-p", "state": "SUCCEEDED", "termination_confirmed": True, "release_pending": False},
        # Shard lock held concurrently by launcher
        {"invocation_key": "inv-locked", "attempt_id": "att-l", "state": "SUCCEEDED", "termination_confirmed": True, "release_pending": False},
    ]
    attempts_by_id = {
        "att-a": {"attempt_id": "att-a", "study_id": "s1", "state": "RUNNING"},
        "att-b": {"attempt_id": "att-b", "study_id": "s1", "state": "SUCCEEDED"},
        "att-p": {"attempt_id": "att-p", "study_id": "s1", "state": "SUCCEEDED"},
        "att-l": {"attempt_id": "att-l", "study_id": "s1", "state": "SUCCEEDED"},
    }
    with lock_file.open("a") as lfh:
        fcntl.flock(lfh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            res = prune_completed_stage_work(
                sw_root,
                stages,
                attempts_by_id=attempts_by_id,
                locks_dir=locks_dir,
                keep_last=0,
                keep_failed=False,
                dry_run=False,
            )
        finally:
            fcntl.flock(lfh, fcntl.LOCK_UN)

    removed_keys = [row["invocation_key"] for row in res["removed"]]
    _chk(removed_keys == ["inv-att-b-done"], f"Only terminal unlocked attempt should be pruned: {res}")
    _chk((sw_root / "inv-att-a-s1").exists(), "Stage 1 of active multi-stage attempt must survive prune")
    _chk((sw_root / "inv-prep").exists(), "Directory with .preparing.json must survive prune")
    _chk((sw_root / "inv-locked").exists(), "Directory whose launch shard lock is held must survive prune")
    _chk(
        {"inv-att-a-s1", "inv-prep", "inv-locked"}.issubset(set(res["kept_active"])),
        f"Expected protected dirs in kept_active: {res}",
    )


def test_v280_scratch_dir_off_tmp_and_cli_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOPLAB_SCRATCH_DIR", raising=False)

    # 1. Explicit scratch_dir always wins
    explicit = tmp_path / "custom-scratch"
    _chk(resolve_scratch_dir(scratch_dir=explicit) == explicit.resolve(), "Explicit scratch_dir must take precedence")

    # 2. LOOPLAB_SCRATCH_DIR env var takes precedence over defaults
    env_scratch = tmp_path / "env-scratch"
    monkeypatch.setenv("LOOPLAB_SCRATCH_DIR", str(env_scratch))
    _chk(resolve_scratch_dir() == env_scratch.resolve(), "LOOPLAB_SCRATCH_DIR env must take precedence")
    monkeypatch.delenv("LOOPLAB_SCRATCH_DIR", raising=False)

    # 3. Non-tmpfs state_dir automatically prefers /dev/shm when /dev/shm is available & writable
    shm = Path("/dev/shm")
    if shm.is_dir() and os.access(shm, os.W_OK | os.X_OK) and shutil.disk_usage(shm).free >= 64 * 1024 * 1024:
        non_tmpfs_state = Path("/tmp/looplab-v280-non-tmpfs-test-probe")
        resolved = resolve_scratch_dir(state_dir=non_tmpfs_state)
        _chk(str(resolved).startswith("/dev/shm/"), f"Expected /dev/shm scratch for /tmp state_dir, got {resolved}")

    # 4. scratch_tempdir creates directory inside explicit scratch_dir (never /tmp)
    with scratch_tempdir(prefix="looplab-unit-", scratch_dir=explicit) as td:
        _chk(Path(td).parent == explicit.resolve(), f"Expected tempdir inside {explicit}, got {td}")

    # 5. capture_source_with_git stages inside explicit scratch_dir
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.py").write_text("x = 1\n", encoding="utf-8")
    runtime = build_local_runtime(tmp_path / "rt-state", volatile_demo=True, scratch_dir=explicit)
    try:
        ref, _ = capture_source_with_git(
            ws, runtime.artifacts, runtime.owner, excluded=set(), scratch_dir=explicit,
        )
        _chk(len(ref.sha256) == 64, "capture_source_with_git should succeed with scratch_dir")
    finally:
        runtime.close()

    # 6. CLI parser accepts --scratch-dir on both serve and worker
    parser = _parser()
    serve_opts = parser.parse_args(["serve", "--scratch-dir", str(explicit)])
    worker_opts = parser.parse_args(["worker", "serve", "--scratch-dir", str(explicit)])
    _chk(serve_opts.scratch_dir == explicit, f"serve --scratch-dir mismatch: {serve_opts.scratch_dir}")
    _chk(worker_opts.scratch_dir == explicit, f"worker --scratch-dir mismatch: {worker_opts.scratch_dir}")


def test_v280_layer_b_visibility_in_verdict_and_status(tmp_path: Path) -> None:
    gate_spec: dict[str, object] = {
        "id": "demo_v21_test_gate",
        "description": "Layer A (blocking) + Layer B (breakthrough targets)",
        "require_valid_measurement": True,
        "blocks": [
            {
                "id": "layer_a_guardrails",
                "label": "Layer A Mandatory",
                "checks": [
                    {"id": "A01", "expr": "metrics.ic_pr50 >= 44.0", "required": True},
                    {"id": "A02", "expr": "metrics.lc_pr50 >= 37.0", "required": True},
                ],
            },
            {
                "id": "layer_b_breakthrough_targets",
                "label": "Layer B Breakthrough",
                "checks": [
                    {"id": "B01", "expr": "metrics.ic_pr200 >= 63.0", "required": False},
                    {"id": "B02", "expr": "metrics.lc_pr200 >= 56.0", "required": False},
                    {"id": "B03", "expr": "metrics.nb_pr200 >= 57.0", "required": False},
                ],
            },
        ],
    }

    # Case 1: Layer A 2/2 PASS, Layer B 2/3 -> overall PASS/GO preserved, Layer B clearly reported!
    res_pass = evaluate_gate_spec(
        gate_spec,
        candidate_metrics={"ic_pr50": 45.0, "lc_pr50": 38.0, "ic_pr200": 64.0, "lc_pr200": 57.0, "nb_pr200": 55.0},
        measurement_validity="VALID_OBSERVED",
    )
    _chk(res_pass["overall_pass"] is True and res_pass["status"] == "PASS", f"Layer A PASS broken: {res_pass}")
    _chk(res_pass["recommended_decision"] == "GO", f"Expected GO on Layer A PASS, got {res_pass}")
    _chk(res_pass["layer_a_passed"] == 2 and res_pass["layer_a_total"] == 2, f"Bad Layer A counts: {res_pass}")
    _chk(
        res_pass["layer_b_passed"] == 2 and res_pass["layer_b_failed"] == 1 and res_pass["layer_b_total"] == 3,
        f"Bad Layer B counts: {res_pass}",
    )

    # Case 2: Layer A 1/2 FAIL, Layer B 3/3 -> overall FAIL/REVIEW_FAIL preserved!
    res_fail = evaluate_gate_spec(
        gate_spec,
        candidate_metrics={"ic_pr50": 40.0, "lc_pr50": 38.0, "ic_pr200": 64.0, "lc_pr200": 57.0, "nb_pr200": 59.0},
        measurement_validity="VALID_OBSERVED",
    )
    _chk(res_fail["overall_pass"] is False and res_fail["status"] == "FAIL", f"Layer A FAIL broken: {res_fail}")
    _chk(res_fail["layer_a_passed"] == 1 and res_fail["layer_a_total"] == 2, f"Bad Layer A counts: {res_fail}")
    _chk(res_fail["layer_b_passed"] == 3 and res_fail["layer_b_total"] == 3, f"Bad Layer B counts: {res_fail}")

    # Verdict table formatting displays Layer A and Layer B explicitly
    v_tbl = format_verdict_eval_table({
        "schema": "looplab.gate_receipt/v1",
        "attempt_id": "att-1",
        "gate_evaluation": res_pass,
    })
    _chk("Layer A=2/2" in v_tbl and "Layer B=2/3" in v_tbl, f"Missing Layer A/B in verdict table:\n{v_tbl}")

    # End-to-end with LocalRuntime: ll status (meter + full) & ll verdict evaluate show Layer B!
    ws = tmp_path / "ws-gates"
    (ws / ".looplab").mkdir(parents=True)
    import yaml

    from looplab.runtime.multi_arm import RECIPE_SCHEMA_V23, submit_multi_arm
    from looplab.runtime.project_config import compute_closure_digest

    ev_script = ws / "eval_lb.py"
    ev_script.write_text(
        "import json, os\n"
        "open(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({\n"
        "  'ic_pr50': 45.0, 'lc_pr50': 38.0, 'ic_pr200': 64.0, 'lc_pr200': 57.0, 'nb_pr200': 55.0,\n"
        "}))\n",
        encoding="utf-8",
    )
    ev_argv = (sys.executable, "eval_lb.py")
    ev_sha = compute_closure_digest(ws, ev_argv, ("eval_lb.py",))
    (ws / ".looplab" / "evaluators.yaml").write_text(
        yaml.safe_dump({
            "schema_version": "looplab.evaluators/v1",
            "evaluators": [{
                "eval_contract_id": "ec_lb",
                "release_id": "rel-v1",
                "endpoint": "ic_pr200",
                "direction": "max",
                "inferential_tier": "EXPLORATORY",
                "argv": list(ev_argv),
                "closure_files": ["eval_lb.py"],
                "closure_sha256": ev_sha,
            }],
        }, sort_keys=False),
        encoding="utf-8",
    )
    (ws / ".looplab" / "gates.yaml").write_text(
        yaml.safe_dump({
            "schema_version": "looplab.gates/v1",
            "default_gate": "demo_v21_test_gate",
            "gates": {"demo_v21_test_gate": gate_spec},
        }, sort_keys=False),
        encoding="utf-8",
    )
    (ws / "fit.py").write_text("print('fit ok')\n", encoding="utf-8")

    rt = build_local_runtime(tmp_path / "rt-gates", workspace=ws, volatile_demo=True)
    try:
        from looplab.clients import cli as ll_cli

        client = LoopLabClient(service=rt.service, access=rt.owner)
        buf_out = Path(tmp_path / "start_out.txt")
        with buf_out.open("w", encoding="utf-8") as fh:
            rc = ll_cli.main(
                ["start", "study-lb", "--domain", "ml", "--preset", "classic-ml-fast", "--workspace", str(ws), "--json"],
                client=client,
                stdout=fh,
            )
        _chk(rc == 0, "start study-lb failed")
        submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "study-lb",
            "eval_contract_id": "ec_lb",
            "arms": [{
                "arm_id": "arm-lb-1",
                "stages": [
                    {"stage_id": "train", "role": "train", "argv": [sys.executable, "fit.py"],
                     "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0}},
                    {"stage_id": "score", "role": "score", "needs": ["train"],
                     "evaluator_ref": "contract:ec_lb",
                     "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0}},
                ],
            }],
        }, workspace=ws)
        for _ in range(120):
            rt.supervisor.tick()
            snap_chk = rt.service.authority.snapshot(d.AuthorityQuery(rt.owner.namespace_id), rt.owner)
            if snap_chk.attempts and all(
                a.state in {d.AttemptState.SUCCEEDED, d.AttemptState.FAILED, d.AttemptState.CANCELLED}
                for a in snap_chk.attempts
            ):
                break
            time.sleep(0.02)
        att_id = snap_chk.attempts[0].attempt_id
        _chk(snap_chk.attempts[0].state == d.AttemptState.SUCCEEDED, f"Attempt did not succeed: {snap_chk.attempts[0]}")

        # Compact meter status includes science.gates with layer_a & layer_b within METER_BYTE_LIMIT
        meter_body = rt.service.status(cmd.StatusCommand("study-lb", "meter"), rt.owner)
        _chk(isinstance(meter_body, dict), "Expected meter dict")
        _chk(len(d.canonical_json(meter_body)) <= METER_BYTE_LIMIT, "Meter exceeded 2048 byte budget!")
        sci_gates = meter_body.get("science", {}).get("gates")
        _chk(
            isinstance(sci_gates, dict)
            and sci_gates.get("layer_a_passed") == 2
            and sci_gates.get("layer_a_total") == 2
            and sci_gates.get("layer_b_passed") == 2
            and sci_gates.get("layer_b_total") == 3,
            f"Expected Layer A/B in meter science.gates, got {meter_body}",
        )
        meter_tbl = format_status_table(meter_body)
        _chk("A:2/2 B:2/3" in meter_tbl, f"Expected A:2/2 B:2/3 in compact status table:\n{meter_tbl}")

        # Full status enriched via _enrich_status_gate_summary shows GATES column in ATTEMPTS table
        full_rep = client.invoke("status", {"study_id": "study-lb", "detail": "full"})
        enriched = _enrich_status_gate_summary(client, full_rep, workspace=ws)
        full_tbl = format_status_table(enriched.body)
        _chk("GATES" in full_tbl and "PASS A:2/2 B:2/3" in full_tbl, f"Missing GATES in full status:\n{full_tbl}")

        # verdict_evaluate_cmd --record includes Layer A and Layer B in summary
        v_rep = verdict_evaluate_cmd(
            client,
            attempt_ref=att_id,
            gate_ref=None,
            study_id="study-lb",
            workspace=ws,
            record=True,
            state_dir=tmp_path / "rt-gates",
        )
        _chk(v_rep.status == 200 and v_rep.body.get("decision") == "GO", f"Verdict eval failed: {v_rep.body}")
        ge_out = v_rep.body["gate_evaluation"]
        _chk(ge_out["layer_b_passed"] == 2 and ge_out["layer_b_total"] == 3, f"Bad verdict gate_evaluation: {ge_out}")
    finally:
        rt.close()


def test_v280_per_target_auto_obligations_opt_out_isolates_pilot_track(tmp_path: Path) -> None:
    # Test per-target auto_obligations: false in reporting.yaml prevents false debt on the default page
    reporting_cfg: dict[str, object] = {
        "schema_version": "looplab.reporting/v1",
        "auto_obligations": True,
        "on_admit": True,
        "on_settle": True,
        "max_silence_hours": 3.0,
        "target_ref": "wiki:main-passport",
        "targets": [
            {
                "id": "main_passport",
                "target_ref": "wiki:main-passport",
                "connector_id": "wiki",
                "default": True,
                "max_silence_hours": 3.0,
                "match_study_globs": ["*wave8*", "*stage-main*"],
                "match_arm_globs": ["*cand40*", "*cand41*"],
            },
            {
                "id": "exploratory_adapter_pilot",
                "target_ref": "markdown:exploratory_adapter_pilot",
                "connector_id": "markdown",
                "default": False,
                "auto_obligations": False,
                "require_validator_pass": False,
                "match_study_globs": ["*adapter-pilot*", "*pilot-track*"],
                "match_arm_globs": ["*pilot1_*", "*adapter_*"],
            },
        ],
    }

    # Even without explicit `max_silence_hours: False`, `auto_obligations: False` MUST NOT inherit `base_max_silence=3.0`!
    routed_pilot = resolve_report_targets(reporting_cfg, "exp-adapter-pilot1", "pilot1_adapter_s005_v1")
    _chk(
        len(routed_pilot) == 1
        and routed_pilot[0]["id"] == "exploratory_adapter_pilot"
        and routed_pilot[0]["target_ref"] == "markdown:exploratory_adapter_pilot"
        and routed_pilot[0]["auto_obligations"] is False
        and routed_pilot[0]["max_silence_hours"] is None,
        f"Unexpected pilot route: {routed_pilot}",
    )

    import yaml
    from looplab.clients import cli as ll_cli
    from looplab.runtime.multi_arm import RECIPE_SCHEMA_V23, submit_multi_arm
    from looplab.runtime.project_config import compute_closure_digest

    ws_rep = tmp_path / "ws-rep"
    (ws_rep / ".looplab").mkdir(parents=True)
    (ws_rep / "fit.py").write_text("print('ok')\n", encoding="utf-8")
    ev_script = ws_rep / "eval_pilot.py"
    ev_script.write_text(
        "import json, os\nopen(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({'val_loss': 0.5}))\n",
        encoding="utf-8",
    )
    ev_argv = (sys.executable, "eval_pilot.py")
    ev_sha = compute_closure_digest(ws_rep, ev_argv, ("eval_pilot.py",))
    (ws_rep / ".looplab" / "evaluators.yaml").write_text(
        yaml.safe_dump({
            "schema_version": "looplab.evaluators/v1",
            "evaluators": [{
                "eval_contract_id": "ec_pilot",
                "release_id": "rel-v1",
                "endpoint": "val_loss",
                "direction": "min",
                "inferential_tier": "EXPLORATORY",
                "argv": list(ev_argv),
                "closure_files": ["eval_pilot.py"],
                "closure_sha256": ev_sha,
            }],
        }, sort_keys=False),
        encoding="utf-8",
    )
    (ws_rep / ".looplab" / "reporting.yaml").write_text(
        yaml.safe_dump(reporting_cfg, sort_keys=False),
        encoding="utf-8",
    )

    rt = build_local_runtime(tmp_path / "rt-rep", workspace=ws_rep, volatile_demo=True)
    try:
        client = LoopLabClient(service=rt.service, access=rt.owner)
        # 1. Exploratory pilot study: admit must create ZERO obligations on main passport!
        with (tmp_path / "s_pilot.txt").open("w", encoding="utf-8") as fh:
            rc1 = ll_cli.main(
                ["start", "exp-adapter-pilot1", "--domain", "ml", "--preset", "classic-ml-fast",
                 "--workspace", str(ws_rep), "--json"],
                client=client, stdout=fh,
            )
        _chk(rc1 == 0, "start pilot study failed")
        submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "exp-adapter-pilot1",
            "eval_contract_id": "ec_pilot",
            "arms": [{
                "arm_id": "pilot1_ctrl_v1",
                "start_parked": True,
                "stages": [
                    {"stage_id": "train", "role": "train", "argv": [sys.executable, "fit.py"],
                     "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0}},
                ],
            }],
        }, workspace=ws_rep)
        snap_pilot = rt.service.status(cmd.StatusCommand("exp-adapter-pilot1", "full"), rt.owner)
        debt_pilot = compute_reporting_debt(snap_pilot, reporting_config=reporting_cfg, study_id="exp-adapter-pilot1")
        _chk(
            debt_pilot["pending_obligations_count"] == 0 and debt_pilot["has_debt"] is False,
            f"Exploratory pilot should NOT create reporting debt: {debt_pilot}",
        )
        _chk(
            "wiki:main-passport" not in (debt_pilot.get("by_target") or {}),
            f"Exploratory pilot leaked onto main passport: {debt_pilot}",
        )
        # Even 12 hours later, ensure_stale_report_obligations opens ZERO obligations on the opt-out pilot!
        from datetime import datetime, timedelta, timezone

        debt_pilot_12h = compute_reporting_debt(
            snap_pilot,
            reporting_config=reporting_cfg,
            study_id="exp-adapter-pilot1",
            now_utc=datetime.now(timezone.utc) + timedelta(hours=12),
        )
        _chk(
            debt_pilot_12h["report_stale"] is False and debt_pilot_12h["has_debt"] is False,
            f"Opt-out target became REPORT_STALE after 12h: {debt_pilot_12h}",
        )
        stale_created = rt.service.ensure_stale_report_obligations(rt.owner)
        _chk(not stale_created, f"Unexpected stale obligations created for opt-out target: {stale_created}")

        # 2. Main track study STILL creates auto-obligation on wiki:main-passport!
        with (tmp_path / "s_main.txt").open("w", encoding="utf-8") as fh:
            rc2 = ll_cli.main(
                ["start", "study-wave8-main", "--domain", "ml", "--preset", "classic-ml-fast",
                 "--workspace", str(ws_rep), "--json"],
                client=client, stdout=fh,
            )
        _chk(rc2 == 0, "start main study failed")
        submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "study-wave8-main",
            "eval_contract_id": "ec_pilot",
            "arms": [{
                "arm_id": "cand40_v1",
                "start_parked": True,
                "stages": [
                    {"stage_id": "train", "role": "train", "argv": [sys.executable, "fit.py"],
                     "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0}},
                ],
            }],
        }, workspace=ws_rep)
        snap_main = rt.service.status(cmd.StatusCommand("study-wave8-main", "full"), rt.owner)
        debt_main = compute_reporting_debt(snap_main, reporting_config=reporting_cfg, study_id="study-wave8-main")
        _chk(
            debt_main["pending_obligations_count"] == 1
            and "wiki:main-passport" in (debt_main.get("by_target") or {}),
            f"Main study should still create debt on wiki:main-passport: {debt_main}",
        )
    finally:
        rt.close()
