"""LoopLab v2.5.0 comprehensive CPU verification suite across Groups A, B, and C (python3 -O safe)."""

from __future__ import annotations

import gzip
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest
from starlette.testclient import TestClient

import looplab
from looplab.adapters.compute import LocalInventoryProvider, SimulatedAcceleratorProvider
from looplab.adapters.compute.allocator import GangResourceAllocator
from looplab.adapters.compute.local_process import (
    ExecutionFence,
    ExecutionLookup,
    ExecutionRef,
    LocalProcessBackend,
)
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli, http_server
from looplab.clients.sdk import LoopLabClient
from looplab.clients.stdlib_mcp import MCPServer
from looplab.core.policy import evaluate_gate_spec
from looplab.protocol import dto as d
from looplab.runtime.multi_arm import (
    RECIPE_SCHEMA_V25,
    load_recipe_file,
    override_argv_flags,
    preview_multi_arm,
    submit_multi_arm,
)
from looplab.runtime.project_config import compute_closure_digest
from looplab.web.static_ui import HTML


def _chk(cond: object, msg: str = "check failed") -> None:
    if not cond:
        raise AssertionError(msg)


def _run_cli(argv: list[str], *, client: LoopLabClient | None = None) -> tuple[int, str]:
    buf = StringIO()
    rc = cli.main(argv, client=client, stdout=buf)
    return rc, buf.getvalue()


def _write_evaluators(ws: Path, entries: list[dict[str, object]]) -> None:
    cfg_dir = ws / ".looplab"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    import yaml

    doc = {"schema_version": "looplab.evaluators/v1", "evaluators": entries}
    (cfg_dir / "evaluators.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _make_eval_entry(
    ws: Path,
    *,
    contract_id: str,
    endpoint: str,
    script_name: str,
    script_body: str,
    direction: str = "max",
    tags: list[str] | None = None,
) -> dict[str, object]:
    (ws / script_name).write_text(script_body, encoding="utf-8")
    argv = (sys.executable, script_name)
    closure = compute_closure_digest(ws, argv, (script_name,))
    entry: dict[str, object] = {
        "eval_contract_id": contract_id,
        "release_id": "v1",
        "endpoint": endpoint,
        "direction": direction,
        "inferential_tier": "EXPLORATORY",
        "argv": list(argv),
        "closure_files": [script_name],
        "closure_sha256": closure,
    }
    if tags:
        entry["tags"] = tags
    return entry


def test_v25_group_a_covering_index_snapshot_cache_quick_watermark_and_study_compact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "fit_prog.py").write_text(
        "import json, os, time\n"
        "p = os.environ['LOOPLAB_PROGRESS_PATH']\n"
        "for step in (10, 20, 30):\n"
        "    with open(p, 'w') as f:\n"
        "        json.dump({'step': step, 'total_steps': 30, 'loss': 1.0 / step, 'sec_per_step': 0.05}, f)\n"
        "    time.sleep(0.08)\n"
        "with open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'pred.json'), 'w') as f:\n"
        "    json.dump({'score': 0.91}, f)\n",
        encoding="utf-8",
    )
    ev = _make_eval_entry(
        ws,
        contract_id="c_main",
        endpoint="score",
        script_name="score.py",
        script_body=(
            "import json, os\n"
            "d = json.load(open(os.environ['LOOPLAB_INPUT_PREDICTIONS']))\n"
            "json.dump({'score': d['score']}, open(os.environ['LOOPLAB_METRICS_PATH'], 'w'))\n"
        ),
        tags=["primary", "offline"],
    )
    _write_evaluators(ws, [ev])

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        # 1. Verify idx_journal_facts_normal exists while schema_version stays "3" for instant rollback
        with runtime.authority._connect() as conn:
            idxs = {r[1] for r in conn.execute("PRAGMA index_list(journal_events)")}
            ver = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
        _chk("idx_journal_facts_normal" in idxs, f"Missing idx_journal_facts_normal: {idxs}")
        _chk(str(ver) == "3", f"Expected rollback-compatible schema_version '3', got {ver!r}")

        # 2. Verify read-only AuthoritySnapshot cache hit on unchanged change_token & invalidation on write
        s1 = runtime.authority.snapshot(d.AuthorityQuery(runtime.namespace_id), runtime.owner)
        s2 = runtime.authority.snapshot(d.AuthorityQuery(runtime.namespace_id), runtime.owner)
        _chk(s1 is s2, "Expected cached AuthoritySnapshot identity when change_token is unchanged")

        runtime.supervisor._progress_interval_s = 0.01
        runtime.supervisor._interval = 0.03
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        rc, _ = _run_cli(
            ["start", "compact-study", "--preset", "classic-ml-fast", "--contract", "c_main",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc == 0, "Failed to start compact-study")
        s3 = runtime.authority.snapshot(d.AuthorityQuery(runtime.namespace_id), runtime.owner)
        _chk(s3 is not s1, "Snapshot cache must invalidate immediately on commit")

        rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V25,
            "study_id": "compact-study",
            "eval_contract_id": "c_main",
            "arms": [{
                "arm_id": "arm_a",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": [sys.executable, "fit_prog.py"],
                     "outputs": {"predictions": "pred.json"}},
                    {"id": "score", "role": "score", "needs": ["fit"],
                     "inputs": {"predictions": "stage:fit/predictions"}, "evaluator_ref": "contract:c_main"},
                ],
            }],
        }, workspace=ws)
        aid = rep["arm_a"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)

        rc_fin, out_fin = _run_cli(
            ["finish", "compact-study", "--intent", "complete", "--summary", "Done", "--json"],
            client=client,
        )
        _chk(rc_fin == 0, f"Finish failed: {out_fin}")
        fin_body = json.loads(out_fin)
        _chk(aid in fin_body["response"].get("pending_verdict_attempts", []), "Expected pending verdict warning")
        client.wait(targets=["compact-study"], timeout_s=10.0)

        # 3. Verify supervisor idle fast-path extends >30s window via quick_watermark() without _snapshot()!
        runtime.supervisor.stop(timeout_s=5.0)
        # First tick drains any final projection/blade event from run_finished; second tick enters idle state.
        runtime.supervisor._step()
        if runtime.supervisor._idle_token is None:
            runtime.supervisor._step()
        _chk(runtime.supervisor._idle_token is not None, "Expected supervisor to enter idle state")
        runtime.supervisor._idle_verified_at = time.monotonic() - 45.0
        snap_calls = {"n": 0}
        orig_snap = runtime.supervisor._snapshot

        def _counting_snap(study_id: str | None = None) -> d.AuthoritySnapshot:
            snap_calls["n"] += 1
            return orig_snap(study_id)

        monkeypatch.setattr(runtime.supervisor, "_snapshot", _counting_snap)
        runtime.supervisor._step()
        _chk(snap_calls["n"] == 0, f"Expected 0 full _snapshot() calls via quick_watermark, got {snap_calls['n']}")
        monkeypatch.setattr(runtime.supervisor, "_snapshot", orig_snap)

        before_snap = runtime.authority.snapshot(d.AuthorityQuery(runtime.namespace_id, "compact-study"), runtime.owner)

    # 4. Run `ll study compact` offline (with --dry-run then --vacuum) and verify archive + state fidelity
    rc_dry, out_dry = _run_cli(["study", "compact", "--state-dir", str(state_dir), "--dry-run", "--json"])
    _chk(rc_dry == 0, f"Dry-run compact failed: {out_dry}")
    dry_rep = json.loads(out_dry)
    _chk(dry_rep["studies_compacted"] == ["compact-study"], f"Unexpected dry-run report: {dry_rep}")

    rc_cmp, out_cmp = _run_cli(["study", "compact", "--state-dir", str(state_dir), "--vacuum", "--json"])
    _chk(rc_cmp == 0, f"Live compact failed: {out_cmp}")
    cmp_rep = json.loads(out_cmp)
    _chk(len(cmp_rep["archives"]) == 1, f"Expected 1 gzipped archive: {cmp_rep}")
    gz_path = Path(cmp_rep["archives"][0]["archive_path"])
    _chk(gz_path.is_file(), "Archive .jsonl.gz missing")
    _chk(sha256(gz_path.read_bytes()).hexdigest() == cmp_rep["archives"][0]["sha256"], "Archive SHA-256 mismatch")
    archived_lines = gzip.decompress(gz_path.read_bytes()).decode("utf-8").strip().splitlines()
    _chk(len(archived_lines) >= 4, "Expected archived study events in .jsonl.gz")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime2:
        after_snap = runtime2.authority.snapshot(
            d.AuthorityQuery(runtime2.namespace_id, "compact-study"), runtime2.owner,
        )
        _chk(after_snap.studies == before_snap.studies, "Study state altered by compaction")
        _chk(after_snap.attempts == before_snap.attempts, "Attempt metrics/state altered by compaction")


def test_v25_group_a_ephemeral_stage_projection_auto_prune_and_sharded_launch_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    for idx in range(5):
        (ws / f"mod_{idx}.py").write_text(f"VAL = {idx}\n", encoding="utf-8")
    (ws / "step.py").write_text(
        "import json, os, sys\n"
        "if os.environ.get('FAIL_ME') == '1':\n"
        "    sys.exit(2)\n"
        "json.dump({'acc': 0.88}, open(os.environ['LOOPLAB_METRICS_PATH'], 'w'))\n",
        encoding="utf-8",
    )

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(["start", "ephem-study", "--preset", "classic-ml-fast", "--contract", "c1", "--json"], client=client)
        _chk(rc == 0, "start failed")

        # Submit 1 attempt and manually prepare stage while counting os.fsync calls in stage_dag._project
        rep1 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V25,
            "study_id": "ephem-study",
            "eval_contract_id": "c1",
            "arms": [{"arm_id": "a0", "stages": [{"id": "fit", "role": "fit", "argv": [sys.executable, "step.py"]}]}],
        }, workspace=ws)
        aid0 = rep1["a0"].body["response"]["attempt"]["attempt_id"]
        snap0 = runtime.authority.snapshot(d.AuthorityQuery(runtime.namespace_id, "ephem-study"), runtime.owner)
        st0 = next(s for s in snap0.stages if s.attempt_id == aid0)

        fsync_calls = {"n": 0}
        real_fsync = os.fsync

        def _counting_fsync(fd: int) -> None:
            fsync_calls["n"] += 1
            real_fsync(fd)

        monkeypatch.setattr(os, "fsync", _counting_fsync)
        prepared = runtime.stage_files.prepare(snap0, st0, runtime.owner)
        monkeypatch.setattr(os, "fsync", real_fsync)
        _chk(prepared is not None, "Expected prepared stage workspace")
        _chk(fsync_calls["n"] == 0, f"Expected 0 os.fsync calls during ephemeral stage projection, got {fsync_calls['n']}")
        shutil.rmtree(runtime.stage_files.root / st0.invocation_key, ignore_errors=True)

        # Now start supervisor and run 5 more arms (4 SUCCEEDED + 1 FAILED) -> total 5 SUCCEEDED + 1 FAILED
        runtime.supervisor._interval = 0.03
        runtime.supervisor.start()
        all_aids = [aid0]
        for idx in range(1, 6):
            fail_flag = "1" if idx == 2 else "0"
            rep = submit_multi_arm(client, {
                "schema_version": RECIPE_SCHEMA_V25,
                "study_id": "ephem-study",
                "eval_contract_id": "c1",
                "arms": [{
                    "arm_id": f"a{idx}",
                    "stages": [{
                        "id": "fit", "role": "fit",
                        "argv": [sys.executable, "step.py"],
                        "env": {"FAIL_ME": fail_flag},
                    }],
                }],
            }, workspace=ws, submission_id=f"sub-{idx}")
            all_aids.append(rep[f"a{idx}"].body["response"]["attempt"]["attempt_id"])
            client.wait(targets=[all_aids[-1]], timeout_s=15.0)

        # Wait briefly for release outbox drain
        time.sleep(0.25)
        runtime.tick()

        # Verify 0 legacy root launch-<64hex>.lock files and <=16 sharded locks in locks/
        root_locks = list(state_dir.glob("launch-*.lock"))
        shard_locks = list((state_dir / "locks").glob("launch-shard-*.lock"))
        _chk(len(root_locks) == 0, f"Expected 0 root launch-*.lock files, found {root_locks}")
        _chk(1 <= len(shard_locks) <= 16, f"Expected 1..16 shard lock files, found {len(shard_locks)}")

        # Verify auto-prune retained keep_last=4 SUCCEEDED stage-work dirs AND preserved the FAILED stage-work dir!
        snap_end = client.status(study_id="ephem-study", detail="full")
        failed_inv = next(s["invocation_key"] for s in snap_end["stages"] if s["state"] == "FAILED")
        remaining_dirs = {p.name for p in (state_dir / "stage-work").iterdir() if p.is_dir()}
        _chk(failed_inv in remaining_dirs, "Auto-prune must preserve FAILED stage-work directory (keep_failed=True)")
        succeeded_remaining = remaining_dirs - {failed_inv}
        _chk(len(succeeded_remaining) <= 4, f"Auto-prune should cap SUCCEEDED stage-work to 4, got {len(succeeded_remaining)}")

        # Plant a fake legacy root launch-<64hex>.lock and verify `ll stage cleanup --keep-failed` removes it
        legacy_lock = state_dir / ("launch-" + ("a" * 64) + ".lock")
        legacy_lock.write_text("", encoding="utf-8")
        rc_cl, out_cl = _run_cli(
            ["stage", "cleanup", "--state-dir", str(state_dir), "--keep-last", "1", "--keep-failed", "--json"],
            client=client,
        )
        _chk(rc_cl == 0, f"stage cleanup failed: {out_cl}")
        cl_body = json.loads(out_cl)
        _chk(cl_body["removed_legacy_locks"] == 1 and not legacy_lock.exists(), "Expected legacy lock removal")
        _chk(failed_inv in cl_body["kept_failed"], "Expected --keep-failed to preserve failed stage-work")


def test_v25_group_a_gpu_priority_inversion_fix_and_quiet_host_protection(tmp_path: Path) -> None:
    pool = d.PoolRef("local")
    clock_now = [100.0]
    provider = LocalInventoryProvider(accelerators=(SimulatedAcceleratorProvider(group_sizes=(4,)),))
    alloc = GangResourceAllocator(
        provider,
        database=tmp_path / "alloc.sqlite",
        aging_s=30.0,
        clock=lambda: clock_now[0],
    )
    try:
        # Hold 2 GPUs in an active run so only 2 GPUs are currently free
        hold_spec = d.ResourceSpec(topology="2gpu")
        p_hold = alloc.plan(hold_spec, alloc.inventory(pool))
        _chk(isinstance(p_hold, d.AllocationPlan), f"Expected initial 2-GPU placement, got {p_hold}")
        r_hold = alloc.reserve(p_hold, d.ActionKey("act-hold"))
        alloc.bind_execution(r_hold.ref, "inv-hold", ExecutionFence("inc1", 1), hold_spec)

        # At t=100.0 (0s elapsed < 30s aging_s!), enqueue a priority=500 4-GPU gang without quiet_host
        gang4_spec = d.ResourceSpec(topology="4gpu")
        alloc.enqueue(gang4_spec, pool, d.ActionKey("act-urgent-4gpu"), priority=500)

        # Immediately at t=100.1 (0.1s < 30s!), a priority=0 2-GPU job tries to grab the 2 free GPUs -> MUST BE BLOCKED!
        clock_now[0] = 100.1
        low2_spec = d.ResourceSpec(topology="2gpu")
        alloc.enqueue(low2_spec, pool, d.ActionKey("act-normal-2gpu"), priority=0)
        plan_low2 = alloc.plan_for(low2_spec, pool, d.ActionKey("act-normal-2gpu"), priority=0)
        _chk(isinstance(plan_low2, d.NoPlacement), f"Priority inversion! Lower-priority 2-GPU stole GPUs: {plan_low2}")

        # Meanwhile a 0-GPU CPU stage CAN still run because reserve_node=False on act-urgent-4gpu!
        cpu_spec = d.ResourceSpec(cpu_cores=1, accelerator_count=0)
        alloc.enqueue(cpu_spec, pool, d.ActionKey("act-cpu-score"), priority=0)
        plan_cpu = alloc.plan_for(cpu_spec, pool, d.ActionKey("act-cpu-score"), priority=0)
        _chk(isinstance(plan_cpu, d.AllocationPlan), "0-GPU CPU stage should run when waiter has reserve_node=False")
        alloc.withdraw(d.ActionKey("act-cpu-score"))

        # Now enqueue a priority=800 quiet_host (reserve_node=True) benchmark -> even 0-GPU CPU stage is blocked at t=0!
        quiet_spec = d.ResourceSpec(topology="1gpu", reserve_node=True)
        alloc.enqueue(quiet_spec, pool, d.ActionKey("act-quiet-bench"), priority=800)
        plan_cpu_blocked = alloc.plan_for(cpu_spec, pool, d.ActionKey("act-cpu-2"), priority=0)
        _chk(
            isinstance(plan_cpu_blocked, d.NoPlacement),
            f"quiet_host (reserve_node=True) waiter must block lower-priority node work immediately: {plan_cpu_blocked}",
        )
    finally:
        alloc.close()


def test_v25_group_a_lockfree_telemetry_timeout_preservation_and_log_tail_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl
    import psutil
    import looplab.adapters.compute.local_process as lp_mod

    # 1. Verify telemetry() does NOT hold custody flock while scanning _members / /proc
    runner = LocalProcessBackend(tmp_path / "custody", telemetry_cache_ttl_s=0.0)
    inv_key = "inv-lockfree-test"
    fence = ExecutionFence("inc-1", 1)
    lookup = ExecutionLookup(inv_key, fence, ExecutionRef(inv_key, "local", runner._boot))
    me = psutil.Process(os.getpid())
    started = me.create_time()
    with runner._custody.locked(inv_key) as rec_path:
        lp_mod._write(rec_path, {
            "pid": os.getpid(), "started": started, "boot_id": runner._boot,
            "fence": {"store_incarnation_id": "inc-1", "execution_fence": 1},
        })
        lp_mod._write(rec_path.with_suffix(".running"), {"monotonic": time.monotonic() - 1.0})
        lock_file = rec_path.with_suffix(".lock")

    lock_was_free = {"ok": False}
    orig_members = LocalProcessBackend._members

    def _probe_lock_during_members(path: Path, record: dict, *, scan_env: bool = False) -> dict[int, float]:
        with lock_file.open("a") as probe_fd:
            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_was_free["ok"] = True
            fcntl.flock(probe_fd, fcntl.LOCK_UN)
        return {os.getpid(): started}

    monkeypatch.setattr(LocalProcessBackend, "_members", staticmethod(_probe_lock_during_members))
    monkeypatch.setattr(runner, "_checked", lambda path, lk: lp_mod._read(rec_path))
    sample = runner.telemetry(lookup)
    monkeypatch.setattr(LocalProcessBackend, "_members", staticmethod(orig_members))
    _chk(lock_was_free["ok"], "telemetry() held custody flock during /proc _members scan!")
    _chk(sample is not None and sample.rss_bytes > 0, f"Invalid telemetry sample: {sample}")

    # 2. Verify stage timeout_s preserves timed_out=True into StageRun.external_checkpoint & UI stage_views
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "slow.py").write_text("import time\ntime.sleep(5.0)\n", encoding="utf-8")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.04
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(["start", "to-study", "--preset", "classic-ml-fast", "--contract", "c1", "--json"], client=client)
        _chk(rc == 0, "start failed")

        rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V25,
            "study_id": "to-study",
            "eval_contract_id": "c1",
            "arms": [{
                "arm_id": "slow_arm",
                "stages": [{"id": "fit", "role": "fit", "argv": [sys.executable, "slow.py"], "timeout_s": 0.2}],
            }],
        }, workspace=ws)
        aid = rep["slow_arm"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[aid], timeout_s=15.0)
        snap = client.status(study_id="to-study", detail="full")
        st_row = next(s for s in snap["stages"] if s["attempt_id"] == aid)
        _chk(st_row["external_checkpoint"].get("timed_out") is True, f"timed_out lost: {st_row}")

        # 3. Verify 16 KiB tqdm / it/s / [step/total] log-tail parser + last_log_age_s
        log_f = tmp_path / "tqdm.log"
        log_f.write_text(
            "warmup...\nEpoch 1:  45%|████▌     | 450/1000 [00:30<00:38, 12.5it/s, train_loss=0.4321]\n" + ("x" * 6000),
            encoding="utf-8",
        )
        fake_st = d.StageRun("a", "fit", 1, "fit", "inv-tqdm", d.StageState.RUNNING, d.StageSpec("fit", "fit", ("echo",)))
        prog = runtime.stage_files.read_live_progress(fake_st, log_path=log_f)
        _chk(prog is not None, "Expected 16 KiB log-tail parser to find progress past 6 KiB trailing noise")
        _chk(prog["step"] == 450 and prog["total_steps"] == 1000, f"Bad step parse: {prog}")
        _chk(abs(float(prog["loss"]) - 0.4321) < 1e-6, f"Bad loss parse: {prog}")
        _chk(abs(float(prog["steps_per_sec"]) - 12.5) < 1e-6, f"Bad it/s parse: {prog}")
        _chk("last_log_age_s" in prog and prog["eta_s"] is not None, f"Missing age/eta: {prog}")


def test_v25_group_b_cli_state_dir_bugfix_readonly_doctor_unified_study_flag_and_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_state = tmp_path / "real_state"
    wrong_state = tmp_path / "wrong_env_state"
    ws = tmp_path / "ws"
    ws.mkdir()
    wrong_state.mkdir()

    # Build a real state dir with multiple contracts to also test `ll start` contract reporting & warning collapse
    entries = []
    for idx in range(4):
        e = _make_eval_entry(
            ws, contract_id=f"c_{idx}", endpoint=f"m_{idx}",
            script_name=f"ev_{idx}.py",
            script_body=f"import json, os\njson.dump({{'m_{idx}': 0.5}}, open(os.environ['LOOPLAB_METRICS_PATH'], 'w'))\n",
        )
        # Trigger inferential_tier normalization warning on all 4 to test warning filtering & collapse
        e["inferential_tier"] = "CONFIRMATORY_WAVE"
        entries.append(e)
    _write_evaluators(ws, entries)

    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(real_state))
    with build_local_runtime(real_state, volatile_demo=True, workspace=ws) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        # Register only c_0 -> skipped_project_contracts should list c_1..c_3 and warnings for skipped filtered!
        rc_st, out_st = _run_cli(
            ["start", "s-cli", "--preset", "classic-ml-fast", "--contract", "c_0", "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc_st == 0, f"start failed: {out_st}")
        st_body = json.loads(out_st)
        _chk(st_body["registered_contracts"] == ["c_0"], f"Bad registered_contracts: {st_body}")
        _chk(st_body["skipped_project_contracts"] == ["c_1", "c_2", "c_3"], f"Bad skipped contracts: {st_body}")
        _chk(len(st_body.get("warnings", [])) == 1, f"Expected only 1 warning for c_0, got: {st_body.get('warnings')}")

        # Test unified --study and --study-id + --table vs default JSON
        rc_json, out_json = _run_cli(["status", "--study", "s-cli"], client=client)
        _chk(rc_json == 0 and json.loads(out_json)["study"] == "s-cli", f"Default status must stay JSON: {out_json}")
        rc_full, out_full = _run_cli(["status", "--study", "s-cli", "--detail", "full"], client=client)
        _chk(rc_full == 0 and json.loads(out_full)["studies"][0]["study_id"] == "s-cli", "Full status JSON failed")
        rc_tbl, out_tbl = _run_cli(["status", "--study", "s-cli", "--table"], client=client)
        _chk(rc_tbl == 0 and "STUDIES" in out_tbl and "s-cli" in out_tbl, f"Expected status table: {out_tbl}")

    # Point LOOPLAB_STATE_DIR at wrong_state and lock down real_state permissions to read-only (0o555 dir, 0o444 files)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(wrong_state))
    for p in real_state.iterdir():
        if p.name.endswith(("-wal", "-shm")):
            p.unlink()
    before_files = sorted(p.name for p in real_state.iterdir())
    for p in real_state.iterdir():
        if p.is_file():
            p.chmod(0o444)
    real_state.chmod(0o555)
    try:
        # Both `ll --state-dir <real_state> doctor` and `ll doctor --state-dir <real_state>` must inspect real_state RO!
        for argv in (
            ["--state-dir", str(real_state), "doctor", "--workspace", str(ws), "--json"],
            ["doctor", "--state-dir", str(real_state), "--workspace", str(ws), "--json"],
        ):
            rc_doc, out_doc = _run_cli(argv)
            _chk(rc_doc == 0, f"Read-only doctor failed for {argv}: {out_doc}")
            doc_body = json.loads(out_doc)
            _chk(Path(doc_body["state_dir"]).resolve() == real_state.resolve(), f"--state-dir bug regressed: {doc_body}")
            sql_chk = next(c for c in doc_body["checks"] if c["check"] == "sqlite_state")
            _chk(sql_chk["ok"] is True and sql_chk["checked"] >= 1, f"SQLite RO check failed: {sql_chk}")
        after_files = sorted(p.name for p in real_state.iterdir())
        _chk(after_files == before_files, f"Doctor mutated read-only state_dir files: {before_files} -> {after_files}")
    finally:
        real_state.chmod(0o755)
        for p in real_state.iterdir():
            if p.is_file():
                p.chmod(0o644)


def test_v25_group_b_live_ui_readonly_loopback_telemetry_incremental_logs_and_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 0. Verify JavaScript syntax of static_ui.HTML with node --check if available, plus zero innerHTML
    _chk("innerHTML" not in HTML, "static_ui.HTML must never use innerHTML")
    node_bin = shutil.which("node")
    if node_bin:
        script_part = HTML.split("<script>", 1)[1].split("</script>", 1)[0]
        js_file = tmp_path / "ui_check.js"
        js_file.write_text(script_part, encoding="utf-8")
        proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, check=False)
        _chk(proc.returncode == 0, f"static_ui.py JS syntax error: {proc.stderr}")

    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    (ws / "run_arm.py").write_text(
        "import json, os\n"
        "arm = os.environ['ARM_TAG']\n"
        "print(f'[step 50/50] loss=0.2100 s/step=0.020 arm={arm}', flush=True)\n"
        "m = {'score': 0.80, 'lat_ms': 10.0} if arm == 'ctrl' else {'score': 0.86}\n"
        "json.dump(m, open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'pred.json'), 'w'))\n",
        encoding="utf-8",
    )
    ev = _make_eval_entry(
        ws, contract_id="c_ui", endpoint="score", script_name="eval_ui.py",
        script_body=(
            "import json, os\n"
            "d = json.load(open(os.environ['LOOPLAB_INPUT_PREDICTIONS']))\n"
            "json.dump(d, open(os.environ['LOOPLAB_METRICS_PATH'], 'w'))\n"
        ),
    )
    _write_evaluators(ws, [ev])

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.03
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(
            ["start", "ui-study", "--preset", "classic-ml-fast", "--contract", "c_ui", "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc == 0, "start failed")
        reps = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V25,
            "study_id": "ui-study",
            "eval_contract_id": "c_ui",
            "arms": [
                {
                    "arm_id": "ctrl",
                    "env": {"ARM_TAG": "ctrl"},
                    "stages": [
                        {"id": "fit", "role": "fit", "argv": [sys.executable, "run_arm.py"],
                         "outputs": {"predictions": "pred.json"}},
                        {"id": "score", "role": "score", "needs": ["fit"],
                         "inputs": {"predictions": "stage:fit/predictions"}, "evaluator_ref": "contract:c_ui"},
                    ],
                },
                {
                    "arm_id": "cand",
                    "env": {"ARM_TAG": "cand"},
                    "stages": [
                        {"id": "fit", "role": "fit", "argv": [sys.executable, "run_arm.py"],
                         "outputs": {"predictions": "pred.json"}},
                        {"id": "score", "role": "score", "needs": ["fit"],
                         "inputs": {"predictions": "stage:fit/predictions"}, "evaluator_ref": "contract:c_ui"},
                    ],
                },
            ],
        }, workspace=ws)
        ctrl_aid = reps["ctrl"].body["response"]["attempt"]["attempt_id"]
        cand_aid = reps["cand"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[ctrl_aid, cand_aid], timeout_s=15.0)

        # Configure auth exactly as `ll ui --ui-readonly-loopback` does in v2.5.0
        readonly_ctx = d.AccessContext(
            "loopback-viewer", runtime.namespace_id, "loopback-ro", "worker",
            capabilities=("read", "read:attempt_evidence"),
        )
        auth = http_server.HeaderAuth(owners={"tok-own": runtime.owner}, readonly_loopback_access=readonly_ctx)
        app = runtime.create_web_app(auth=auth)
        with TestClient(app) as http:
            h_res = http.get("/api/health")
            _chk(h_res.status_code == 200 and h_res.json()["version"] == looplab.__version__, "Version mismatch")

            tel_res = http.get("/api/telemetry")
            _chk(tel_res.status_code == 200, f"/api/telemetry must allow readonly loopback, got {tel_res.status_code}")

            ov_res = http.get("/api/overview?study_id=ui-study")
            _chk(ov_res.status_code == 200, f"/api/overview failed: {ov_res.status_code}")
            ov = ov_res.json()
            _chk("active_runs" in ov and ov["comparison_matrix"] is not None, "Missing active_runs or comparison_matrix")
            cand_row = next(r for r in ov["comparison_matrix"]["rows"] if r["attempt_id"] == cand_aid)
            # cand did NOT report lat_ms -> value MUST be None (null), never 0.0!
            _chk(cand_row["metrics"]["lat_ms"]["value"] is None, f"Null metric corrupted to 0: {cand_row}")

            det_res = http.get(f"/api/attempts/{cand_aid}")
            _chk(det_res.status_code == 200, f"Attempt detail failed in readonly loopback: {det_res.status_code}")

            log0 = http.get(f"/api/attempts/{cand_aid}/logs?stage_id=fit&offset=0")
            _chk(log0.status_code == 200, f"Attempt logs endpoint failed: {log0.status_code}")
            b0 = log0.json()
            _chk("arm=cand" in b0["text"] and b0["next_offset"] > 0, f"Expected fit log text: {b0}")
            log1 = http.get(f"/api/attempts/{cand_aid}/logs?stage_id=fit&offset={b0['next_offset']}")
            _chk(log1.status_code == 200 and log1.json()["text"] == "", "Incremental offset at EOF must return empty chunk")

            cmp_res = http.get(f"/api/compare?study_id=ui-study&vs={ctrl_aid}")
            _chk(cmp_res.status_code == 200 and cmp_res.json()["anchor"]["attempt_id"] == ctrl_aid, "/api/compare failed")

            # Mutations must STILL fail-closed with 401/403 on readonly loopback!
            _chk(http.post("/v1/submit", json={}).status_code in {401, 403}, "Readonly loopback must block mutations")


def test_v25_group_c_post_finish_verdicts_knowledge_fts_gates_templates_snapshot_include_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml

    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    # Create git repo with .gitignore ignoring build/*.bin to test snapshot_include!
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    (ws / ".gitignore").write_text("build/\n", encoding="utf-8")
    (ws / "build").mkdir()
    (ws / "build" / "helper_kernel.bin").write_bytes(b"COMPILED_BINARY_PAYLOAD_V25")

    (ws / "train_tpl.py").write_text(
        "import argparse, json, os\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--lr', type=float, required=True)\n"
        "p.add_argument('--fast-mode', action='store_true')\n"
        "p.add_argument('--legacy-flag', default=None)\n"
        "p.add_argument('--tag', default='none')\n"
        "a = p.parse_args()\n"
        "assert os.path.isfile('build/helper_kernel.bin'), 'snapshot_include binary missing from stage work!'\n"
        "score = float(os.environ['TARGET_SCORE'])\n"
        "extra = os.environ.get('INCLUDE_GUARD_METRIC') == '1'\n"
        "pred = {'recall@20': score, 'fast': a.fast_mode, 'tag': a.tag}\n"
        "if extra:\n"
        "    pred['latency_ms'] = float(os.environ.get('TARGET_LAT', '9.5'))\n"
        "json.dump(pred, open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'pred.json'), 'w'))\n"
        "ext = {\n"
        "    'schema': 'looplab.domain-extension/v1',\n"
        "    'namespace': 'custom_diagnostics',\n"
        "    'payload': {'fast_mode': a.fast_mode, 'tag': a.tag, 'bin_bytes': os.path.getsize('build/helper_kernel.bin')},\n"
        "}\n"
        "json.dump(ext, open(os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'diag_ext.json'), 'w'))\n",
        encoding="utf-8",
    )
    ev = _make_eval_entry(
        ws, contract_id="eval_core", endpoint="recall@20", script_name="eval_core.py",
        script_body=(
            "import json, os\n"
            "d = json.load(open(os.environ['LOOPLAB_INPUT_PREDICTIONS']))\n"
            "m = {'recall@20': d['recall@20']}\n"
            "if 'latency_ms' in d:\n"
            "    m['latency_ms'] = d['latency_ms']\n"
            "json.dump(m, open(os.environ['LOOPLAB_METRICS_PATH'], 'w'))\n"
        ),
    )
    _write_evaluators(ws, [ev])

    # Write .looplab/templates/base_dag.yaml and .looplab/gates.yaml
    tpl_dir = ws / ".looplab" / "templates"
    tpl_dir.mkdir(parents=True, exist_ok=True)
    (tpl_dir / "base_dag.yaml").write_text(yaml.safe_dump({
        "schema_version": RECIPE_SCHEMA_V25,
        "eval_contract_id": "eval_core",
        "snapshot_include": ["build/helper_kernel.bin"],
        "vars": {"base_lr": "0.001", "run_tag": "default_tag"},
        "common": {
            "stages": [
                {
                    "id": "fit",
                    "role": "fit",
                    "argv": [sys.executable, "train_tpl.py", "--lr", "{base_lr}", "--legacy-flag", "old"],
                    "outputs": {"predictions": "pred.json", "diag": "diag_ext.json"},
                },
                {
                    "id": "score",
                    "role": "score",
                    "needs": ["fit"],
                    "inputs": {"predictions": "stage:fit/predictions"},
                    "evaluator_ref": "contract:eval_core",
                },
            ],
        },
    }, sort_keys=False), encoding="utf-8")

    (ws / ".looplab" / "gates.yaml").write_text(yaml.safe_dump({
        "schema_version": "looplab.gates/v1",
        "gates": {
            "release_gate_v1": {
                "require_valid_measurement": True,
                "clauses": [
                    {
                        "id": "primary_gain",
                        "predicate": 'deltas["recall@20"] >= 0.02',
                        "required_metrics": ["recall@20"],
                        "require_baseline": True,
                    },
                    {
                        "id": "sla_cap",
                        "predicate": 'metrics["latency_ms"] <= 12.0',
                        "required_metrics": ["latency_ms"],
                    },
                ],
            },
        },
    }, sort_keys=False), encoding="utf-8")

    # Unit check on override_argv_flags bool True/False & None
    patched_argv, _ = override_argv_flags(
        ("python", "train.py", "--lr", "1e-3", "--drop-me", "abc", "--old-switch"),
        {"--lr": 5e-4, "--fast-mode": True, "--old-switch": False, "--drop-me": None},
    )
    _chk(
        patched_argv == ("python", "train.py", "--lr", "0.0005", "--fast-mode"),
        f"Unexpected bool/None argv override result: {patched_argv}",
    )

    # Unit check on unresolved template variable fail-closed & env absolute path linter
    bad_unresolved = {
        "extends": "base_dag",
        "study_id": "s1",
        "arms": [{"arm_id": "a1", "stage_overrides": {"fit": {"argv_append": ["--tag", "{missing_var}"]}}}],
    }
    with pytest.raises(ValueError, match="Unresolved template variable"):
        preview_multi_arm(bad_unresolved, workspace=ws)

    bad_env_abs = {
        "extends": "base_dag",
        "study_id": "s1",
        "arms": [{"arm_id": "a1", "env": {"PYTHONPATH": str(ws / "subpkg")}}],
    }
    prev_env = preview_multi_arm(bad_env_abs, workspace=ws)
    _chk(not prev_env["ready"] and prev_env["errors"][0]["code"] == "SNAPSHOT_ABSOLUTE_PATH", f"Env lint missed: {prev_env}")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        runtime.supervisor._interval = 0.03
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        # --- STUDY 1 (Anchor Study, finished BEFORE verdict & knowledge!) ---
        rc, _ = _run_cli(
            ["start", "study-anchor", "--preset", "classic-ml-fast", "--contract", "eval_core",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc == 0, "Failed to start study-anchor")
        r_anchor_recipe = tmp_path / "anchor_recipe.yaml"
        r_anchor_recipe.write_text(yaml.safe_dump({
            "extends": "base_dag",
            "study_id": "study-anchor",
            "vars": {"run_tag": "anchor_v1"},
            "arms": [{
                "arm_id": "ctrl_anchor",
                "overrides": {"--fast-mode": True, "--legacy-flag": None},
                "argv_append": ["--tag", "{run_tag}"],
                "env": {"TARGET_SCORE": "0.400", "INCLUDE_GUARD_METRIC": "1", "TARGET_LAT": "10.2"},
            }],
        }, sort_keys=False), encoding="utf-8")
        loaded_anchor_rec = load_recipe_file(r_anchor_recipe, workspace=ws)
        prev_ok = preview_multi_arm(loaded_anchor_rec, workspace=ws, client=client)
        _chk(prev_ok["ready"] and "arm_diffs" in prev_ok and prev_ok["snapshot_include"] == ["build/helper_kernel.bin"],
             f"Preview failed: {prev_ok}")

        rep_s1 = submit_multi_arm(client, loaded_anchor_rec, workspace=ws)
        anchor_aid = rep_s1["ctrl_anchor"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[anchor_aid], timeout_s=15.0)

        # --require-verdicts must refuse finish while scientific_assessment is PENDING!
        rc_reqv, _ = _run_cli(
            ["finish", "study-anchor", "--intent", "complete", "--summary", "Try early", "--require-verdicts", "--json"],
            client=client,
        )
        _chk(rc_reqv != 0, "Expected --require-verdicts to refuse finish when attempt verdict is PENDING")

        # Finish study-anchor normally -> reaches COMPLETED
        rc_f1, _ = _run_cli(
            ["finish", "study-anchor", "--intent", "complete", "--summary", "Anchor complete", "--json"],
            client=client,
        )
        _chk(rc_f1 == 0, "Finish study-anchor failed")
        client.wait(targets=["study-anchor"], timeout_s=10.0)
        _chk(
            client.status(study_id="study-anchor", detail="full")["studies"][0]["state"] == "COMPLETED",
            "study-anchor must be COMPLETED",
        )

        # Post-finish SubmitVerdict, Problem, and Lesson on COMPLETED study-anchor MUST SUCCEED!
        rc_pv, out_pv = _run_cli(
            ["verdict", anchor_aid, "--study", "study-anchor", "--decision", "GO", "--impl", "CLEAN",
             "--summary", "Verified baseline calibration anchor", "--json"],
            client=client,
        )
        _chk(rc_pv == 0, f"Post-finish verdict failed on COMPLETED study: {out_pv}")

        rc_prob, out_prob = _run_cli(
            ["knowledge", "problem", "prob-tail-drift", "--study", "study-anchor", "--severity", "high",
             "--criteria", "Keep latency_ms <= 12.0 while lifting recall@20 by +0.02", "--json"],
            client=client,
        )
        _chk(rc_prob == 0, f"Post-finish knowledge problem failed: {out_prob}")

        rc_les, out_les = _run_cli(
            ["knowledge", "lesson", "lesson-calibration-anchor", "--study", "study-anchor",
             "--direction", "SUPPORTED", "--attempt", anchor_aid,
             "--summary", "Temperature calibration stabilizes tail recall without latency penalty", "--json"],
            client=client,
        )
        _chk(rc_les == 0, f"Post-finish knowledge lesson failed: {out_les}")

        # Meanwhile SubmitExperiment on COMPLETED study-anchor MUST STILL FAIL-CLOSED!
        rc_closed, _ = _run_cli(
            ["submit", "study-anchor", "--cmd", "echo illegal", "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc_closed != 0, "COMPLETED study must still refuse new SubmitExperiment!")

        # Sync knowledge & verify FTS5 search finds summary_text across Lesson, Problem, and Attempt!
        runtime.sync_knowledge(runtime.owner)
        rc_kq, out_kq = _run_cli(
            ["knowledge", "query", "Temperature calibration", "--kind", "Lesson", "--json"],
            client=client,
        )
        _chk(rc_kq == 0, f"knowledge query failed: {out_kq}")
        kq_body = json.loads(out_kq)
        _chk(kq_body["count"] >= 1 and "Temperature calibration" in kq_body["items"][0]["summary_text"],
             f"FTS5 search missed lesson summary_text: {kq_body}")

        # --- STUDY 2 (Candidate arms compared cross-study against study-anchor:ctrl_anchor!) ---
        rc2, _ = _run_cli(
            ["start", "study-wave2", "--preset", "classic-ml-fast", "--contract", "eval_core",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc2 == 0, "Failed to start study-wave2")
        wave2_recipe = {
            "extends": "base_dag",
            "study_id": "study-wave2",
            "arms": [
                {
                    "arm_id": "cand_pass",
                    "overrides": {"--fast-mode": True, "--legacy-flag": None},
                    "argv_append": ["--tag", "winner"],
                    "env": {"TARGET_SCORE": "0.435", "INCLUDE_GUARD_METRIC": "1", "TARGET_LAT": "11.1"},
                },
                {
                    "arm_id": "cand_missing",
                    "overrides": {"--fast-mode": False, "--legacy-flag": None},
                    "env": {"TARGET_SCORE": "0.450", "INCLUDE_GUARD_METRIC": "0"},
                },
                {
                    "arm_id": "cand_fail",
                    "overrides": {"--fast-mode": True, "--legacy-flag": None},
                    "env": {"TARGET_SCORE": "0.405", "INCLUDE_GUARD_METRIC": "1", "TARGET_LAT": "14.8"},
                },
            ],
        }
        reps_w2 = submit_multi_arm(client, wave2_recipe, workspace=ws)
        pass_aid = reps_w2["cand_pass"].body["response"]["attempt"]["attempt_id"]
        miss_aid = reps_w2["cand_missing"].body["response"]["attempt"]["attempt_id"]
        fail_aid = reps_w2["cand_fail"].body["response"]["attempt"]["attempt_id"]
        client.wait(targets=[pass_aid, miss_aid, fail_aid], timeout_s=20.0)

        # Cross-study `ll compare --study study-wave2 --vs study-anchor:ctrl_anchor --gate release_gate_v1`
        rc_cmp, out_cmp = _run_cli(
            ["compare", "--study", "study-wave2", "--vs", "study-anchor:ctrl_anchor",
             "--gate", "release_gate_v1", "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc_cmp == 0, f"Cross-study compare failed: {out_cmp}")
        cmp_data = json.loads(out_cmp)
        statuses = {r["arm_name"]: r["gate_evaluation"]["status"] for r in cmp_data["rows"]}
        _chk(
            statuses == {"cand_pass": "PASS", "cand_missing": "MISSING", "cand_fail": "FAIL"},
            f"Unexpected 3-valued gate statuses: {statuses}",
        )

        # `ll verdict evaluate cand_missing --record` MUST refuse MISSING gate!
        rc_vm, _ = _run_cli(
            ["verdict", "evaluate", miss_aid, "--study", "study-wave2", "--vs", "study-anchor:ctrl_anchor",
             "--gate", "release_gate_v1", "--workspace", str(ws), "--record", "--json"],
            client=client,
        )
        _chk(rc_vm != 0, "verdict evaluate --record must refuse MISSING gate status!")

        # `ll verdict evaluate cand_pass --record` records GO + cites gate_receipt SHA-256 in attempt.evidence_refs!
        rc_vp, out_vp = _run_cli(
            ["verdict", "evaluate", pass_aid, "--study", "study-wave2", "--vs", "study-anchor:ctrl_anchor",
             "--gate", "release_gate_v1", "--workspace", str(ws), "--record", "--json"],
            client=client,
        )
        _chk(rc_vp == 0, f"verdict evaluate --record failed on PASS arm: {out_vp}")
        vp_body = json.loads(out_vp)
        _chk(vp_body["recorded_verdict"] is True and vp_body["decision"] == "GO", f"Bad recorded verdict: {vp_body}")
        snap_after_v = client.status(study_id="study-wave2", detail="full")
        pass_att = next(a for a in snap_after_v["attempts"] if a["attempt_id"] == pass_aid)
        _chk(
            pass_att["scientific_assessment"] == "GO" and vp_body["gate_receipt_ref"] in pass_att["evidence_refs"],
            f"Gate receipt ref not attached to attempt.evidence_refs: {pass_att}",
        )

        # Verify report bundle auto-collected domain_extensions (looplab.domain-extension/v1) + stage_outputs + export!
        md_out = tmp_path / "exported_report.md"
        rc_exp, out_exp = _run_cli(
            ["report", "export", pass_aid, "--study", "study-wave2", "--vs", "study-anchor:ctrl_anchor",
             "--gate", "release_gate_v1", "--workspace", str(ws), "--out", str(md_out), "--json"],
            client=client,
        )
        _chk(rc_exp == 0 and md_out.is_file(), f"report export failed: {out_exp}")
        exp_body = json.loads(out_exp)
        _chk("release_gate_v1" in exp_body["markdown"] and "+0.0350" in exp_body["markdown"],
             f"Markdown export missing gate or cross-study delta: {exp_body['markdown']}")

        rc_bun, out_bun = _run_cli(
            ["report", "bundle", pass_aid, "--study", "study-wave2", "--vs", "study-anchor:ctrl_anchor", "--json"],
            client=client,
        )
        _chk(rc_bun == 0, f"report bundle failed: {out_bun}")
        bundle = json.loads(out_bun)["bundle"]
        _chk(
            bundle["domain_extensions"].get("custom_diagnostics", {}).get("tag") == "winner",
            f"looplab.domain-extension/v1 not auto-merged into domain_extensions: {bundle['domain_extensions']}",
        )
        _chk("fit" in bundle["stage_outputs"] and "fit/diag" in bundle["receipt_refs"],
             f"Missing stage_outputs in report bundle: {bundle}")

        # Verify MCP helpers (looplab_compare, looplab_verdict_evaluate, looplab_knowledge_query)
        mcp = MCPServer(client, include_helpers=True)
        tools_res = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_res["result"]["tools"]}
        _chk(
            {"looplab_compare", "looplab_verdict_evaluate", "looplab_knowledge_query"} <= tool_names,
            f"Missing new v2.5 MCP helper tools: {tool_names}",
        )
        mcp_cmp = mcp.handle({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {
                "name": "looplab_compare",
                "arguments": {
                    "study_id": "study-wave2",
                    "vs": "study-anchor:ctrl_anchor",
                    "gate": "release_gate_v1",
                    "workspace": str(ws),
                },
            },
        })
        _chk(not mcp_cmp["result"]["isError"], f"MCP looplab_compare failed: {mcp_cmp}")

    # Direct unit test on evaluate_gate_spec None -> MISSING
    direct_missing = evaluate_gate_spec(
        {"gate_id": "g_null", "clauses": [{"id": "c1", "predicate": "metrics.score >= 0.5"}]},
        candidate_metrics={"score": None},
    )
    _chk(direct_missing["status"] == "MISSING", f"None metric must yield MISSING, got {direct_missing}")
