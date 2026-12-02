"""Paired CPU value benchmark: ``looplab wrap`` sidecar vs direct ``bash``/subprocess execution.

Implements the preregistered paired counterfactual and harness-revision benchmark contract
(OPEN-86-18, ``docs/audit/research-acceleration.md``, ``docs/audit/harness-revision-benchmark.md``):
1. Runs an identical multi-step CPU pipeline across paired tasks under controlled fault injection
   (lost reply, concurrent retry, and orchestrator restart recovery).
2. Separately attributes wall-clock intervals into ``dispatch_s`` (admission + spawn),
   ``compute_s`` (child execution), ``storage_s`` (quarantine + receipt persistence) and
   ``status_s`` (compact status projection read), computing p50/p95 latencies and duplicate work.
3. Enforces honest acceleration and revision-adoption claims: any ``UNKNOWN`` (``None``) spend or
   GPU-hour figure, mismatched scorer/protocol digest, or quality below the preregistered
   non-inferiority margin forces ``acceleration_claim_allowed = False`` and ``keep_current``.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from looplab.core.gate_contract import canonical_digest
from looplab.core.runtime_build import runtime_build_info
from looplab.harness.external_attempts import _receipt_path, wrap_command
from looplab.harness.status_projection import attempt_status, compare_attempts


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    idx = min(len(ordered) - 1, max(0, math.ceil((q / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 6)


def _mean_sem(values: list[float]) -> dict:
    if not values:
        return {"mean": None, "sem": None, "n_tasks": 0}
    n = len(values)
    mean = sum(values) / n
    if n < 2:
        return {"mean": round(mean, 6), "sem": 0.0, "n_tasks": n}
    var = sum((x - mean) ** 2 for x in values) / (n - 1)
    sem = math.sqrt(var / n)
    return {"mean": round(mean, 6), "sem": round(sem, 6), "n_tasks": n}


def evaluate_acceleration_claim(
    current_arm: dict,
    candidate_arm: dict,
    *,
    non_inferiority_margin: float = 0.0,
    min_speedup_ratio: float = 1.02,
    max_p95_dispatch_s: float = 10.0,
    max_p95_status_s: float = 1.0,
) -> dict:
    """Evaluate paired harness arms without conflating speed with unknown spend or unequal quality."""
    if not isinstance(current_arm, dict) or not isinstance(candidate_arm, dict):
        raise ValueError("both current_arm and candidate_arm must be objects")
    if (type(min_speedup_ratio) not in (int, float) or isinstance(min_speedup_ratio, bool)
            or not math.isfinite(min_speedup_ratio) or min_speedup_ratio <= 1.0):
        raise ValueError("min_speedup_ratio must be a finite number strictly greater than 1.0")

    cur_proto = current_arm.get("protocol_digest")
    cand_proto = candidate_arm.get("protocol_digest")
    cur_scorer = current_arm.get("scorer_digest")
    cand_scorer = candidate_arm.get("scorer_digest")
    cur_worker = current_arm.get("worker_digest")
    cand_worker = candidate_arm.get("worker_digest")
    scorer_distinct_from_worker = bool(
        (cur_worker is None or cur_scorer != cur_worker)
        and (cand_worker is None or cand_scorer != cand_worker)
    )
    protocol_comparable = bool(
        cur_proto and cand_proto and cur_proto == cand_proto
        and cur_scorer and cand_scorer and cur_scorer == cand_scorer
        and scorer_distinct_from_worker
    )

    cur_spend = current_arm.get("external_spend_usd")
    cand_spend = candidate_arm.get("external_spend_usd")
    cur_gpu = current_arm.get("gpu_hours")
    cand_gpu = candidate_arm.get("gpu_hours")

    def _known_nonneg(v) -> bool:
        return type(v) in (int, float) and not isinstance(v, bool) and math.isfinite(v) and v >= 0.0

    costs_complete = all(_known_nonneg(x) for x in (cur_spend, cand_spend, cur_gpu, cand_gpu))

    def _coverage_ok(arm: dict) -> bool:
        if "scored_tasks" not in arm and "expected_tasks" not in arm:
            return True
        st = arm.get("scored_tasks")
        et = arm.get("expected_tasks")
        return type(st) is int and type(et) is int and et > 0 and st == et

    cur_q = current_arm.get("verified_quality")
    cand_q = candidate_arm.get("verified_quality")
    quality_known = (
        type(cur_q) in (int, float) and not isinstance(cur_q, bool) and math.isfinite(cur_q)
        and type(cand_q) in (int, float) and not isinstance(cand_q, bool) and math.isfinite(cand_q)
        and _coverage_ok(current_arm)
        and _coverage_ok(candidate_arm)
    )
    quality_non_inferior = bool(
        protocol_comparable and quality_known and float(cand_q) >= float(cur_q) - float(non_inferiority_margin)
    )

    p95_dispatch = candidate_arm.get("p95_dispatch_s", float("inf"))
    p95_status = candidate_arm.get("p95_status_s", float("inf"))
    cand_dups = candidate_arm.get("duplicate_executions", 1)
    latency_targets_met = (
        _known_nonneg(p95_dispatch) and p95_dispatch <= max_p95_dispatch_s
        and _known_nonneg(p95_status) and p95_status <= max_p95_status_s
        and cand_dups == 0
    )

    cur_wall = current_arm.get("total_wall_s")
    cand_wall = candidate_arm.get("total_wall_s")
    observed_wall_ratio = (
        round(float(cur_wall) / float(cand_wall), 4)
        if _known_nonneg(cur_wall) and _known_nonneg(cand_wall) and float(cand_wall) > 0
        else None
    )
    effective_min_ratio = float(min_speedup_ratio)
    speedup_verified = bool(
        observed_wall_ratio is not None
        and observed_wall_ratio > 1.0
        and observed_wall_ratio >= effective_min_ratio
    )

    reasons = []
    if not protocol_comparable:
        reasons.append("incomparable_protocol_or_scorer")
    if not costs_complete:
        reasons.append("unknown_external_or_gpu_spend")
    if not quality_non_inferior:
        reasons.append("quality_unverified_or_inferior")
    if not latency_targets_met:
        reasons.append("sidecar_latency_or_duplicate_target_missed")
    if not speedup_verified:
        reasons.append("insufficient_wall_time_speedup")

    claim_allowed = len(reasons) == 0

    return {
        "version": 1,
        "current_revision_id": current_arm.get("revision_id", "direct-bash-v1"),
        "candidate_revision_id": candidate_arm.get("revision_id", "looplab-wrap-sidecar-v1"),
        "protocol_comparable": protocol_comparable,
        "costs_complete": costs_complete,
        "quality_non_inferior": quality_non_inferior,
        "latency_targets_met": latency_targets_met,
        "speedup_verified": speedup_verified,
        "min_speedup_ratio": effective_min_ratio,
        "acceleration_claim_allowed": claim_allowed,
        "verified_speedup_ratio": observed_wall_ratio if claim_allowed else None,
        "observed_wall_ratio_unclaimed": observed_wall_ratio,
        "withheld_reasons": reasons,
        "owner_approval_required": True,
        "auto_adopted": False,
        "adoption_decision": "recommend_adopt_candidate" if claim_allowed else "keep_current",
    }


def _score_arm_outputs(scorer_script: Path, outputs_dir: Path, task_count: int) -> dict:
    """Execute the frozen scorer subprocess over an arm's task artifacts."""
    if not scorer_script.is_file():
        return {"ok": False, "verified_quality": None, "scored_tasks": 0, "error": "scorer_missing"}
    try:
        proc = subprocess.run(
            [sys.executable, str(scorer_script), str(outputs_dir), str(task_count)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env={**os.environ, "CUDA_VISIBLE_DEVICES": ""},
            timeout=15.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "verified_quality": None, "scored_tasks": 0, "error": str(exc)}
    if proc.returncode != 0:
        return {
            "ok": False,
            "verified_quality": None,
            "scored_tasks": 0,
            "error": (proc.stderr or proc.stdout or "scorer_exit_nonzero").strip()[:240],
        }
    try:
        payload = json.loads((proc.stdout or "").strip())
    except ValueError:
        return {"ok": False, "verified_quality": None, "scored_tasks": 0, "error": "scorer_bad_json"}
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return {"ok": False, "verified_quality": None, "scored_tasks": 0, "error": "scorer_rejected"}
    scored = payload.get("scored_tasks")
    mean_q = payload.get("mean_quality")
    if (type(scored) is not int or scored != task_count
            or type(mean_q) not in (int, float) or isinstance(mean_q, bool) or not math.isfinite(mean_q)):
        return {
            "ok": False,
            "verified_quality": None,
            "scored_tasks": scored if type(scored) is int else 0,
            "error": "scorer_incomplete_coverage",
        }
    return {
        "ok": True,
        "verified_quality": round(float(mean_q), 6),
        "scored_tasks": scored,
        "per_task_scores": payload.get("per_task_scores"),
    }


def run_paired_sidecar_benchmark(
    work_dir: Path,
    *,
    task_count: int = 4,
    step_sleep_s: float = 0.50,
    scorer_script: Path | None = None,
    min_speedup_ratio: float = 1.02,
) -> dict:
    """Execute matched CPU tasks across direct bash and ``looplab wrap`` under symmetric fault injection."""
    if task_count < 2:
        raise ValueError("paired benchmark requires at least 2 tasks")
    base = Path(work_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)
    invocation_id = f"inv-{int(time.time() * 1000)}-{os.getpid()}-{os.urandom(4).hex()}"
    inv_dir = base / "invocations" / invocation_id
    inv_dir.mkdir(parents=True, exist_ok=True)

    worker_script = inv_dir / "pipeline_step.py"
    worker_script.write_text(
        "import json, os, pathlib, sys, time\n"
        "ledger, out_dir, task_id, idx, sleep_s = (\n"
        "    sys.argv[1], pathlib.Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), float(sys.argv[5])\n"
        ")\n"
        "time.sleep(sleep_s)\n"
        "out_dir.mkdir(parents=True, exist_ok=True)\n"
        "pred = round(0.80 + 0.02 * idx, 6)\n"
        "tmp = out_dir / f'.{task_id}.{os.getpid()}.tmp'\n"
        "tmp.write_text(json.dumps({'task_id': task_id, 'task_index': idx, 'prediction': pred}), encoding='utf-8')\n"
        "os.replace(tmp, out_dir / f'{task_id}.json')\n"
        "with open(ledger, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'task_id': task_id, 'pid': os.getpid()}) + '\\n')\n"
        "print(json.dumps({'task_id': task_id, 'prediction': pred}))\n",
        encoding="utf-8",
    )
    worker_digest = canonical_digest(worker_script.read_text(encoding="utf-8"))

    if scorer_script is None:
        effective_scorer = inv_dir / "frozen_scorer.py"
        effective_scorer.write_text(
            "import json, pathlib, sys\n"
            "out_dir = pathlib.Path(sys.argv[1])\n"
            "task_count = int(sys.argv[2])\n"
            "scores = {}\n"
            "for idx in range(task_count):\n"
            "    tid = f'task-{idx:02d}'\n"
            "    p = out_dir / f'{tid}.json'\n"
            "    if not p.is_file():\n"
            "        print(json.dumps({'ok': False, 'scored_tasks': len(scores), 'reason': f'missing {tid}'}))\n"
            "        sys.exit(2)\n"
            "    row = json.loads(p.read_text(encoding='utf-8'))\n"
            "    target = round(0.80 + 0.02 * idx, 6)\n"
            "    err = abs(float(row['prediction']) - target)\n"
            "    scores[tid] = round(max(0.0, 1.0 - err), 6)\n"
            "mean_q = sum(scores.values()) / float(task_count)\n"
            "print(json.dumps({'ok': True, 'scored_tasks': len(scores), 'mean_quality': mean_q, 'per_task_scores': scores}))\n",
            encoding="utf-8",
        )
    else:
        effective_scorer = Path(scorer_script)

    scorer_digest = (
        canonical_digest(effective_scorer.read_text(encoding="utf-8"))
        if effective_scorer.is_file()
        else None
    )

    recovery_driver = inv_dir / "cold_restart_driver.py"
    recovery_driver.write_text(
        "import json, os, pathlib, subprocess, sys\n"
        "mode = sys.argv[1]\n"
        "if mode in ('bash', 'subprocess'):\n"
        "    payload, cwd = sys.argv[2], sys.argv[3]\n"
        "    cmd = ['bash', '-c', payload] if mode == 'bash' else json.loads(payload)\n"
        "    subprocess.run(cmd, cwd=cwd,\n"
        "                   env={**os.environ, 'CUDA_VISIBLE_DEVICES': ''},\n"
        "                   capture_output=True, text=True, check=True)\n"
        "    print(json.dumps({'replayed': False, 'spawned': True}))\n"
        "elif mode == 'wrap':\n"
        "    from looplab.harness.external_attempts import wrap_command\n"
        "    payload = json.loads(sys.argv[2])\n"
        "    res = wrap_command(\n"
        "        name=payload['name'],\n"
        "        argv=payload['argv'],\n"
        "        run_root=pathlib.Path(payload['run_root']),\n"
        "        gpus='auto:0',\n"
        "        idempotency_key=payload['idempotency_key'],\n"
        "        cwd=pathlib.Path(payload['cwd']),\n"
        "    )\n"
        "    print(json.dumps({'replayed': bool(res.get('replayed')), 'spawned': bool(res.get('spawned')), 'status': res.get('status')}))\n",
        encoding="utf-8",
    )

    fault_schedule = {
        "task-00": "concurrent_duplicate_retry_race_2x",
        "task-01": "lost_reply_sequential_retry",
        **({"task-02": "cold_subprocess_orchestrator_restart"} if task_count >= 3 else {}),
    }
    baseline_mode = "subprocess" if os.name == "nt" else "bash"
    protocol_digest = canonical_digest({
        "suite": "paired-cpu-fault-v2",
        "task_count": task_count,
        "fault_schedule": fault_schedule,
        **({"baseline_execution": baseline_mode} if baseline_mode != "bash" else {}),
    })
    build_info = runtime_build_info()
    repo_root = str(Path(__file__).resolve().parents[2])
    clean_env = {
        **os.environ,
        "CUDA_VISIBLE_DEVICES": "",
        "PYTHONPATH": (
            f"{repo_root}{os.pathsep}{os.environ['PYTHONPATH']}"
            if os.environ.get("PYTHONPATH")
            else repo_root
        ),
    }

    # Arm 1: Direct bash/subprocess execution under the exact registered symmetric fault schedule.
    bash_ledger = inv_dir / "bash_executions.jsonl"
    bash_out_dir = inv_dir / "bash_outputs"
    bash_task_walls: list[float] = []
    bash_wall_start = time.monotonic()
    for idx in range(task_count):
        tid = f"task-{idx:02d}"
        t0 = time.monotonic()
        baseline_argv = [
            sys.executable, str(worker_script), str(bash_ledger), str(bash_out_dir),
            tid, str(idx), str(step_sleep_s),
        ]
        cmd_payload = json.dumps(baseline_argv) if baseline_mode == "subprocess" else shlex.join(baseline_argv)
        cmd = baseline_argv if baseline_mode == "subprocess" else ["bash", "-c", cmd_payload]
        if idx == 0:
            # Fault 1 (symmetric): two concurrent callers race under duplicate retry.
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(
                    lambda _: subprocess.run(
                        cmd, cwd=str(inv_dir), env=clean_env,
                        capture_output=True, text=True, check=True,
                    ),
                    range(2),
                ))
        elif idx == 1:
            # Fault 2 (symmetric): lost reply after completion triggers sequential caller retry.
            subprocess.run(cmd, cwd=str(inv_dir), env=clean_env,
                           capture_output=True, text=True, check=True)
            subprocess.run(cmd, cwd=str(inv_dir), env=clean_env,
                           capture_output=True, text=True, check=True)
        elif idx == 2:
            # Fault 3 (symmetric): initial run completes, then cold orchestrator subprocess restarts.
            subprocess.run(cmd, cwd=str(inv_dir), env=clean_env,
                           capture_output=True, text=True, check=True)
            subprocess.run(
                [sys.executable, str(recovery_driver), baseline_mode, cmd_payload, str(inv_dir)],
                cwd=str(inv_dir),
                env=clean_env,
                capture_output=True,
                text=True,
                check=True,
            )
        else:
            subprocess.run(cmd, cwd=str(inv_dir), env=clean_env,
                           capture_output=True, text=True, check=True)
        bash_task_walls.append(time.monotonic() - t0)
    bash_core_wall = time.monotonic() - bash_wall_start
    bash_rows = [json.loads(line) for line in bash_ledger.read_text(encoding="utf-8").splitlines()]
    bash_duplicates = len(bash_rows) - len({r["task_id"] for r in bash_rows})

    # Arm 2: LoopLab wrap sidecar under the exact same symmetric fault schedule & core timing window.
    wrap_ledger = inv_dir / "wrap_executions.jsonl"
    wrap_out_dir = inv_dir / "wrap_outputs"
    wrap_runs = inv_dir / "wrap_runs"
    dispatch_samples: list[float] = []
    compute_samples: list[float] = []
    storage_samples: list[float] = []
    wrap_task_walls: list[float] = []
    receipt_paths: list[Path] = []

    wrap_wall_start = time.monotonic()
    for idx in range(task_count):
        tid = f"task-{idx:02d}"
        idem_key = f"{invocation_id}-paired-{tid}"
        argv = [
            sys.executable,
            str(worker_script),
            str(wrap_ledger),
            str(wrap_out_dir),
            tid,
            str(idx),
            str(step_sleep_s),
        ]
        t_submit = time.time()
        t_mono = time.monotonic()

        if idx == 0:
            # Fault 1 (symmetric): two concurrent callers race under the same idempotency_key.
            with ThreadPoolExecutor(max_workers=2) as pool:
                r_a, r_b = list(pool.map(
                    lambda _: wrap_command(
                        name=tid, argv=argv, run_root=wrap_runs, gpus="auto:0",
                        idempotency_key=idem_key, cwd=inv_dir,
                    ),
                    range(2),
                ))
            primary = r_a if r_a.get("spawned") else r_b
        elif idx == 1:
            # Fault 2 (symmetric): lost reply after completion triggers sequential caller retry.
            primary = wrap_command(
                name=tid, argv=argv, run_root=wrap_runs, gpus="auto:0",
                idempotency_key=idem_key, cwd=inv_dir,
            )
            seq_replay = wrap_command(
                name=tid, argv=argv, run_root=wrap_runs, gpus="auto:0",
                idempotency_key=idem_key, cwd=inv_dir,
            )
            assert seq_replay["replayed"] is True and seq_replay["spawned"] is False
        elif idx == 2:
            # Fault 3 (symmetric): initial run completes, then cold orchestrator subprocess restarts.
            primary = wrap_command(
                name=tid, argv=argv, run_root=wrap_runs, gpus="auto:0",
                idempotency_key=idem_key, cwd=inv_dir,
            )
            cold_payload = json.dumps({
                "name": tid,
                "argv": argv,
                "run_root": str(wrap_runs),
                "idempotency_key": idem_key,
                "cwd": str(inv_dir),
            })
            cold_proc = subprocess.run(
                [sys.executable, str(recovery_driver), "wrap", cold_payload],
                cwd=str(inv_dir),
                env=clean_env,
                capture_output=True,
                text=True,
                check=True,
            )
            replayed = json.loads(cold_proc.stdout.strip())
            assert replayed["replayed"] is True and replayed["spawned"] is False
        else:
            primary = wrap_command(
                name=tid, argv=argv, run_root=wrap_runs, gpus="auto:0",
                idempotency_key=idem_key, cwd=inv_dir,
            )

        t_done_wall = time.time()
        wrap_task_walls.append(time.monotonic() - t_mono)

        spawned_at = float(primary.get("spawned_at") or t_submit)
        finished_at = float(primary.get("finished_at") or spawned_at)
        dispatch_samples.append(max(0.0, spawned_at - t_submit))
        compute_samples.append(max(0.0, finished_at - spawned_at))
        storage_samples.append(max(0.0, t_done_wall - finished_at))
        receipt_paths.append(_receipt_path(wrap_runs.resolve(), tid, idem_key))

    wrap_core_wall = time.monotonic() - wrap_wall_start

    # Observability reads (status / compare) are measured in their own dedicated window so they do not
    # asymmetrically distort the core execution window vs direct bash.
    status_samples: list[float] = []
    obs_start = time.monotonic()
    for r_path in receipt_paths:
        s0 = time.monotonic()
        st = attempt_status(r_path)
        status_samples.append(time.monotonic() - s0)
        assert st["status"] == "succeeded"
    s_cmp = time.monotonic()
    cmp_payload = compare_attempts(receipt_paths)
    status_samples.append(time.monotonic() - s_cmp)
    assert cmp_payload["omitted"] == 0
    observability_overhead_s = time.monotonic() - obs_start

    wrap_rows = [json.loads(line) for line in wrap_ledger.read_text(encoding="utf-8").splitlines()]
    wrap_duplicates = len(wrap_rows) - len({r["task_id"] for r in wrap_rows})

    bash_score = _score_arm_outputs(effective_scorer, bash_out_dir, task_count)
    wrap_score = _score_arm_outputs(effective_scorer, wrap_out_dir, task_count)

    current_summary = {
        "revision_id": f"direct-{baseline_mode}-v1",
        "execution_mode": baseline_mode,
        "invocation_id": invocation_id,
        "protocol_digest": protocol_digest,
        "scorer_digest": scorer_digest,
        "worker_digest": worker_digest,
        "verified_quality": bash_score["verified_quality"],
        "scored_tasks": bash_score["scored_tasks"],
        "expected_tasks": task_count,
        "scorer_status": "ok" if bash_score["ok"] else bash_score.get("error", "failed"),
        "external_spend_usd": 0.0,
        "gpu_hours": 0.0,
        "total_wall_s": round(bash_core_wall, 6),
        "observability_overhead_s": 0.0,
        "task_wall_s": _mean_sem(bash_task_walls),
        "total_executions": len(bash_rows),
        "duplicate_executions": bash_duplicates,
        "receipt_completeness": 0.0,
    }
    candidate_summary = {
        "revision_id": f"looplab-wrap-{build_info['package_sha256'][:12]}",
        "invocation_id": invocation_id,
        "package_sha256": build_info["package_sha256"],
        "protocol_digest": protocol_digest,
        "scorer_digest": scorer_digest,
        "worker_digest": worker_digest,
        "verified_quality": wrap_score["verified_quality"],
        "scored_tasks": wrap_score["scored_tasks"],
        "expected_tasks": task_count,
        "scorer_status": "ok" if wrap_score["ok"] else wrap_score.get("error", "failed"),
        "external_spend_usd": 0.0,
        "gpu_hours": 0.0,
        "total_wall_s": round(wrap_core_wall, 6),
        "observability_overhead_s": round(observability_overhead_s, 6),
        "total_wall_with_observability_s": round(wrap_core_wall + observability_overhead_s, 6),
        "task_wall_s": _mean_sem(wrap_task_walls),
        "total_executions": len(wrap_rows),
        "duplicate_executions": wrap_duplicates,
        "receipt_completeness": 1.0,
        "p50_dispatch_s": _percentile(dispatch_samples, 50),
        "p95_dispatch_s": _percentile(dispatch_samples, 95),
        "p50_compute_s": _percentile(compute_samples, 50),
        "p95_compute_s": _percentile(compute_samples, 95),
        "p50_storage_s": _percentile(storage_samples, 50),
        "p95_storage_s": _percentile(storage_samples, 95),
        "p50_status_s": _percentile(status_samples, 50),
        "p95_status_s": _percentile(status_samples, 95),
    }
    verdict = evaluate_acceleration_claim(
        current_summary, candidate_summary, min_speedup_ratio=min_speedup_ratio
    )
    return {
        "version": 1,
        "invocation_id": invocation_id,
        "fault_schedule": fault_schedule,
        "task_count": task_count,
        "baseline_execution": baseline_mode,
        "current": current_summary,
        "candidate": candidate_summary,
        "verdict": verdict,
    }


# The fixture subprocess is deliberately stdlib-only, including under the detached supervisor.
_WAVE_WORKER = """
import json
import os
from pathlib import Path
import subprocess
import sys
import time

assert os.environ.get("CUDA_VISIBLE_DEVICES") == ""
mode, *args = sys.argv[1:]
if mode == "rank":
    own, decision, loss = args
    tmp = Path(own + ".tmp")
    tmp.write_text(loss)
    tmp.replace(own)
    deadline = time.monotonic() + 15
    while not Path(decision).exists():
        if time.monotonic() >= deadline:
            sys.exit(2)
        time.sleep(0.01)
    Path(own + "-done").touch()
    sys.exit(0 if Path(decision).read_text() == "continue" else 3)
if mode == "fit":
    directory, loss = args
    ranks = [subprocess.Popen([sys.executable, "-I", "-S", __file__, "rank",
                               f"{directory}/rank{rank}", f"{directory}/decision", loss],
                              start_new_session=True) for rank in range(2)]
    sys.exit(max(rank.wait() for rank in ranks))
if mode == "score":
    fit, output, cut, fail = args
    if fail == "1":
        sys.exit(4)
    model = json.loads(Path(fit).read_text())
    values = [(i + int(cut)) / 16 + model["offset"] * (1 + i % 3) for i in range(8)]
    Path(output).write_text(json.dumps(values))
"""

_WAVE_FAULTS = (
    "dead_cli_owner", "failed_5th_scorer", "midrun_5750_abort", "fuse_stall",
    "partial_confluence_put", "missed_agent_wakeup",
)
_WAVE_STOP_STEP = 5750
_WAVE_FIT_STEPS = 6000
_WAVE_MAX_RANK_LOSS = 2
_WAVE_INVENTORY = [{"index": i, "uuid": f"GPU-wave-{i}"} for i in range(4)]
_WAVE_OWNER = """
import os
from pathlib import Path
import subprocess
import sys

from looplab.engine.resources import PerDeviceGpuAllocator
from looplab.runtime import lease_supervisor

root, script, directory = sys.argv[1:]
allocator = PerDeviceGpuAllocator(Path(root) / "devices", inventory=INVENTORY)
with allocator.acquire(devices=[0, 1], fair=False, attempt_id="fit-a", incarnation=1) as lease:
    proc = lease_supervisor.launch(
        lease, [sys.executable, "-I", "-S", script, "fit", directory, "1"],
        {"cwd": root, "start_new_session": True}, os.environ, subprocess.Popen,
    )
    sys.exit(proc.wait())
""".replace("inventory=INVENTORY", f"inventory={_WAVE_INVENTORY!r}")


def _wave_wait(read):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        value = read()
        if value:
            return value
        time.sleep(0.01)
    raise TimeoutError("wave fixture did not reach its synchronization point")


def _wave_manifest(script: Path) -> dict:
    stages = []

    def add(name, role, needs=(), args=()):
        stages.append({"id": name, "role": role, "needs": list(needs),
                       "outputs": [f"{name}.json"],
                       "argv": [sys.executable, "-I", "-S", str(script), role, *args],
                       "resources": {"cpu_cores": 1}})

    add("preflight", "prepare")
    scores = []
    for arm in "ab":
        fit = f"fit-{arm}"
        add(fit, "fit", ["preflight"])
        for cut in range(5):
            name = f"score-{arm}-{cut}"
            add(name, "score", [fit], [f"{fit}.json", f"{name}.json", str(cut)])
            scores.append(name)
    bootstraps = [f"bootstrap-{i:02}" for i in range(60)]
    for name in bootstraps:
        add(name, "bootstrap", scores)
    add("gate", "gate", bootstraps)
    add("archive", "archive", ["gate"])
    add("publish", "publish", ["archive"])
    return {"version": 1, "stages": stages, "resources": {"cpu_cores": 2},
            "inputs": {"dataset_schema": "fixture-v1", "dataset_cutoff": "fixed",
                       "checkpoint": None}}


def _wave_preflight(inputs, script):
    from looplab.core.admission_registry import ActivityGateReceipt, DataGateReceipt, sign_receipt
    from looplab.core.artifact_manifest import file_sha256

    digest = file_sha256(script)
    expected = {"validator_sha256": digest, "source_sha256": digest,
                "config_sha256": canonical_digest({"barrier_step": _WAVE_STOP_STEP,
                                                   "max_loss": _WAVE_MAX_RANK_LOSS}),
                "batch_sha256": canonical_digest(inputs), "expected_channels": ["fixture"]}
    key = os.urandom(32)
    for check in (ActivityGateReceipt, DataGateReceipt):
        receipt = {**expected, "kind": check.kind, "version": 1, "passed": True,
                   "cuda_visible_devices": os.environ["CUDA_VISIBLE_DEVICES"],
                   "negative_self_tests": {"changed_batch": True},
                   "checks": [{"channel": "fixture", "passed": True,
                               "gradient": 1, "ablation_delta": 1}]}
        receipt["signature"] = sign_receipt(receipt, key)
        check(receipt).verify(expected=expected, key=key)
        try:
            check(receipt).verify(expected={**expected, "batch_sha256": "0" * 64}, key=key)
        except ValueError:
            continue
        raise ValueError(f"{check.kind} accepted an unrelated dataset")
    return expected


def _wave_fit(root, script, allocator, name, attempt, fault, integrated, record, rendezvous):
    import signal
    from contextlib import nullcontext

    from looplab.core.atomicio import atomic_write_text
    from looplab.harness.midrun_switch import decide_midrun

    arm = name[-1]
    devices = [0, 1] if arm == "a" else [2, 3]
    barrier = root / f"{name}-attempt-{attempt}"
    barrier.mkdir()
    key = {"devices": devices, "fair": False, "attempt_id": name, "incarnation": 1}
    loses_owner = fault == "dead_cli_owner" and arm == "a" and attempt == 1
    broken = fault == "midrun_5750_abort" and arm == "a"
    decision = barrier / "decision"
    command = [sys.executable, "-I", "-S", str(script), "fit", str(barrier),
               "3" if broken else "1"]
    owner_lease = (nullcontext() if loses_owner and integrated else
                   _wave_wait(lambda: allocator.acquire(devices=devices, fair=False)))
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": ""}
    with owner_lease:
        if loses_owner and integrated:
            command = [sys.executable, "-c", _WAVE_OWNER, str(root), str(script), str(barrier)]
        with subprocess.Popen(command, cwd=root, env=env) as owner:
            try:
                ranks = [barrier / f"rank{i}" for i in range(2)]
                _wave_wait(lambda: all(path.is_file() for path in ranks))
                record("fit_barrier", name, ranks=2, step=_WAVE_STOP_STEP, devices=devices)
                rendezvous.wait(timeout=10)
                if loses_owner:
                    owner.kill()
                    if owner.wait(timeout=5) != -signal.SIGKILL:
                        raise ValueError("fixture owner was not killed")
                    if integrated:
                        probe = allocator.acquire(devices=devices, fair=False)
                        if probe is not None:
                            probe.release()
                            raise ValueError("orphaned ranks did not retain the lease")
                        adopted = allocator.acquire(**key)
                        if not adopted.adopted or adopted.observation["status"] != "running":
                            raise ValueError("expected adoption of live ranks")
                        record("owner_killed", name, lease_quarantined=True,
                               adopted_status=adopted.observation["status"])
                    else:
                        record("owner_killed", name)
                metrics = {str(i): {"loss": int(path.read_text())} for i, path in enumerate(ranks)}

                def failure_rule(rows):
                    return any(rank["loss"] > 2 for rank in rows.values())

                verdict = "emergency_abort" if failure_rule(metrics) else "continue"
                if integrated:
                    subject = {"attempt_id": name, "incarnation": str(attempt),
                               "arm_id": arm, "step": _WAVE_STOP_STEP}
                    checkpoint = {"version": 1, **subject, "rank_metrics": metrics}
                    saved = decide_midrun(root / "barriers", checkpoint, {**subject, "verdict": verdict},
                                          workspace=root, emergency_rule=failure_rule, expected_ranks=2)
                    verdict = saved["verdict"]
                atomic_write_text(decision, verdict)
                if loses_owner:
                    if not integrated:
                        # The direct script lost its parent receipt and replays this fit.
                        _wave_wait(lambda: all((barrier / f"rank{i}-done").exists() for i in range(2)))
                    else:
                        settled = _wave_wait(lambda: (
                            obs if (obs := allocator.acquire(**key).observation)["status"] == "exited"
                            else None))
                    if not all((barrier / f"rank{i}-done").exists() for i in range(2)):
                        raise ValueError("adopted worker failed")
                    if integrated:
                        record("owner_adopted_exit", name, status=settled["status"])
                else:
                    code = owner.wait(timeout=10)
                    if code != (3 if broken else 0):
                        raise ValueError(f"unexpected fit exit: {code}")
            finally:
                # The detached ranks have a deadline as a final backstop if the owner dies.
                if not decision.exists():
                    atomic_write_text(decision, "emergency_abort")
                if owner.poll() is None:
                    owner.kill()
    record("fit_release", name, devices=devices)
    if loses_owner and not integrated:
        return 5
    record("fit_verdict", name, verdict=verdict)
    if verdict == "continue":
        (root / f"{name}.json").write_text(json.dumps({"offset": int(arm == "b") / 8}))
    return 3 if broken else 0


def _wave_doctor(root):
    """Run the actual doctor and outbox against an isolated loopback run."""
    import socket
    from threading import Thread

    import uvicorn

    from looplab.core.config import Settings
    from looplab.events.eventstore import EventStore
    from looplab.harness.client_doctor import run_client_doctor
    from looplab.serve.agent_events import read_outbox
    from looplab.serve.server import make_app

    runs = root / "doctor-runs"
    run = runs / "fixture"
    run.mkdir(parents=True)
    settings = Settings(backend="toy", external_harness=True, max_nodes=3,
                        deep_research_every=-1, concept_pivot=False, concept_run_base=False,
                        cross_run_concepts=False, track_hypotheses=False, report_every=0,
                        novelty_mode="llm",
                        memory_dir=str(root / "memory"))
    (run / "config.snapshot.json").write_text(settings.model_dump_json())
    (run / "task.snapshot.json").write_text(json.dumps({
        "id": "fixture", "goal": "minimize fixture loss", "direction": "min",
        "bounds": {"x": [-1, 1], "y": [-1, 1]}, "seed": 7, "step": 0.5,
    }))
    EventStore(run / "events.jsonl").append("run_started", {
        "run_id": run.name, "run_uid": "wave-fixture", "task_id": "fixture",
        "goal": "minimize fixture loss", "direction": "min",
    })
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        app = make_app(runs, bind_host="127.0.0.1")
        server = uvicorn.Server(
            uvicorn.Config(app, lifespan="off", log_config=None, access_log=False)
        )
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            _wave_wait(lambda: server.started)
            args = {"client": "codex", "run_id": run.name, "run_root": runs,
                    "server_url": f"http://127.0.0.1:{port}", "call_timeout_s": 5}
            first = run_client_doctor(**args)
            if first.get("unfinished_action_key") is None:
                raise RuntimeError(f"fixture doctor did not establish handoff: {first.get('code')}")
            # No notify hook runs. Lose the local observation after the durable handoff.
            cursor, = (runs / ".agent-events").glob("doctor-*.json")
            before = json.loads(cursor.read_bytes())
            cursor.write_text(json.dumps({**before, "cursor": -1, "signal_phase": None}))
            after = run_client_doctor(**args)
            restored = json.loads(cursor.read_bytes())
            dispatches = read_outbox(runs, run_id=run.name, kinds=["agent_handoff"])["events"]
        finally:
            server.should_exit = True
            thread.join(timeout=5)
    key = before["unfinished_action_key"]
    if not (key and key == first["unfinished_action_key"] == after["unfinished_action_key"]
            and before["cursor"] == restored["cursor"] == first["event_id"] == after["event_id"]
            and [event["action_id"] for event in dispatches] == [key]):
        raise ValueError("doctor replay did not recover exactly one addressed action")
    return {"unfinished_action_key": key, "event_id": restored["cursor"],
            "dispatches": len(dispatches), "duplicate_dispatches": len(dispatches) - 1}


def _wave_publish(root, fact_digest, fault, integrated, lease_free):
    from looplab.harness.report_delivery import Page, PublicationOutbox, Readback

    pages = [Page(str(i), str(i), 1, f"page {i}: {fact_digest}".encode()) for i in range(1, 4)]
    remote = {page.destination_id: Readback(1, b"old") for page in pages}
    puts, reads = [], []

    class Adapter:
        def read_page(self, destination_id):
            lease_free("page-read", destination_id)
            reads.append(destination_id)
            return remote[destination_id]

        def put_page(self, destination_id, base_version, body):
            lease_free("page-put", destination_id)
            if remote[destination_id].version != base_version:
                raise ValueError("fixture optimistic version conflict")
            puts.append(destination_id)
            remote[destination_id] = Readback(base_version + 1, body)
            if fault == "partial_confluence_put" and puts == ["1"]:
                raise TimeoutError("page committed, reply lost")

    adapter = Adapter()
    if integrated:
        intent = {"fact_manifest_sha256": fact_digest, "gate_ready_at": 1, "adapter": adapter}

        def deliver():
            return PublicationOutbox(root / "outbox", clock=lambda: 1).deliver(pages, **intent)

        first = result = deliver()
        if first["status"] == "PARTIAL_RECOVERY_REQUIRED":
            result = deliver()
        status = result["status"]
    else:
        def deliver_direct():
            for page in pages:
                before = adapter.read_page(page.destination_id)
                adapter.put_page(page.destination_id, before.version, page.body)
                if adapter.read_page(page.destination_id).body != page.body:
                    raise ValueError("fixture page readback mismatch")

        try:
            deliver_direct()
            first = {"status": "VERIFIED"}
        except TimeoutError:
            first = {"status": "PARTIAL_RECOVERY_REQUIRED"}
            deliver_direct()
        status = "VERIFIED"
    return {"initial_status": first["status"], "status": status, "puts": puts, "reads": reads,
            "versions": {key: value.version for key, value in remote.items()},
            "body_sha256": {key: hashlib.sha256(value.body).hexdigest()
                            for key, value in remote.items()}}


def _run_wave_arm(root, script, fault, integrated, fit_step_s, score_s):
    from collections import Counter
    from threading import Barrier, Lock

    from looplab.core.artifact_manifest import DirectoryManifest, file_sha256
    from looplab.core.gate_contract import cohort_digest, evaluate_gate_contract
    from looplab.engine.artifact_fence import allows_artifact_cleanup
    from looplab.engine.artifact_sync import verify_directory_durability
    from looplab.engine.resources import PerDeviceGpuAllocator
    from looplab.harness.stage_dag import run_stage_dag
    from looplab.trust.paired import cluster_bootstrap, holm, paired_mean_delta

    root.mkdir()
    manifest = _wave_manifest(script)
    stages = manifest["stages"]
    allocator = PerDeviceGpuAllocator(root / "devices", inventory=_WAVE_INVENTORY)
    counts, events, details = Counter(), [], {}
    event_lock, probe_lock = Lock(), Lock()
    rendezvous = Barrier(2)
    clusters = list(range(8))

    def record(event, stage, **payload):
        with event_lock:
            events.append({"seq": len(events) + 1, "event": event, "stage": stage, **payload})

    def lease_free(event, stage):
        with probe_lock:
            probe = allocator.acquire(devices=[0, 1, 2, 3], fair=False)
            if probe is None:
                raise ValueError(f"{stage} started before every fixture lease was released")
            with probe:
                record("all_devices_free", stage, devices=probe.physical_ids)
            record(event, stage)

    def read(name):
        return json.loads((root / f"{name}.json").read_bytes())

    def stage_runner(*, name, argv, stage, **kwargs):
        with event_lock:
            counts[name] += 1
            attempt = counts[name]
        code, result = 0, None
        if stage in {"bootstrap", "gate", "archive", "publish"}:
            lease_free("cpu_start", name)

        if stage == "prepare":
            result = _wave_preflight(manifest["inputs"], script)
            if fault == "missed_agent_wakeup":
                details["client"] = _wave_doctor(root) if integrated else {"observed_wakeup": False}
        elif stage == "fit":
            record("fit_start", name, attempt=attempt)
            code = _wave_fit(root, script, allocator, name, attempt, fault, integrated, record,
                             rendezvous)
        elif stage == "score":
            _, arm, cut = name.split("-")
            device = int(cut) % 2 + (2 if arm == "b" else 0)
            code_fail = fault == "failed_5th_scorer" and name == "score-a-4" and attempt == 1
            command = [*argv, str(int(code_fail))]
            with _wave_wait(lambda: allocator.acquire(devices=[device], fair=False)):
                record("score_start", name, device=device, attempt=attempt)
                if integrated:
                    code = wrap_command(name=name, argv=command, cwd=root,
                                        run_root=kwargs["run_root"], gpus="auto:0",
                                        idempotency_key=kwargs["idempotency_key"])["exit_code"]
                else:
                    code = subprocess.run(command, cwd=root, timeout=10).returncode
            record("score_release", name, device=device)
        elif stage == "bootstrap":
            index = int(name.split("-")[1])
            vectors = {key: read(f"score-{arm}-{index % 5}")
                       for key, arm in (("t", "b"), ("c", "a"))}
            result = {**paired_mean_delta(vectors["t"], vectors["c"], clusters),
                      **cluster_bootstrap("mean", vectors, clusters, replicates=100, seed=index)}
        elif stage == "gate":
            cohort = {"query_ids": [str(i) for i in clusters], "clusters": clusters}
            cohort["digest"] = cohort_digest(cohort)
            gt = canonical_digest({"cohorts": {"paired": cohort["digest"]}, "weights_digest": None})
            conditions = [{"id": item, "cohort": "paired", "min_delta": 0.1, "require_ci": True}
                          for item in next(row for row in stages if row["id"] == name)["needs"]]
            stats = {row["id"]: read(row["id"]) for row in conditions}
            contract = {"version": 1, "contract_id": "wave-fixture", "gt_digest": gt,
                        "cohorts": {"paired": cohort}, "conditions": conditions}
            evidence = {"gt_digest": gt, "cohorts": {"paired": {
                "digest": cohort["digest"], "conditions": stats}}}
            result = evaluate_gate_contract(contract, evidence, contrast=lambda *_: {},
                                            holm=holm, condition_contrast=lambda _, row, *args: row)
            if result["gate_verdict"] != "PASS":
                raise ValueError("paired fixture composite gate did not pass")
        elif stage == "archive":
            import shutil

            local, mount = root / "retained-local", root / "mounted-copy"
            local.mkdir()
            shutil.copyfile(root / "gate.json", local / "gate.json")
            shutil.copytree(local, mount)
            class MountFixture(DirectoryManifest):
                @classmethod
                def _scan(cls, directory, cancelled):
                    if fault == "fuse_stall" and directory == mount:
                        cancelled.wait(2)
                        raise TimeoutError("fixture mount read stalled")
                    return super()._scan(directory, cancelled)

            seal = MountFixture.capture(local)
            remote_receipts = {} if fault == "fuse_stall" else {seal.root_sha256: True}
            durability = verify_directory_durability(
                local, seal, mount=mount, timeout=0.25,
                verify_remote=lambda digest, *, timeout: remote_receipts.get(digest))
            eligible = allows_artifact_cleanup(durability)
            if eligible:
                shutil.rmtree(local)
            result = {**durability, "cleanup_allowed": eligible, "local_retained": local.exists()}
        elif stage == "publish":
            result = _wave_publish(root, file_sha256(root / "gate.json"), fault, integrated, lease_free)
        if result is not None:
            (root / f"{name}.json").write_text(json.dumps(result, sort_keys=True))
        return {"status": "succeeded" if code == 0 else "failed", "exit_code": code}

    def run_direct():
        completed = {}
        pending = list(stages)
        with ThreadPoolExecutor(max_workers=2) as pool:
            while ready := [row for row in pending if all(
                    completed.get(dep, {}).get("status") == "succeeded" for dep in row["needs"])]:
                jobs = [pool.submit(stage_runner, name=row["id"], argv=row["argv"], stage=row["role"])
                        for row in ready]
                for row, job in zip(ready, jobs):
                    pending.remove(row)
                    completed[row["id"]] = job.result()
        return {**completed, **{row["id"]: {"status": "blocked"} for row in pending}}

    def run_integrated():
        return run_stage_dag(manifest, root, root / "journal", parallel=2, runner=stage_runner)

    start = time.perf_counter()
    run = run_integrated if integrated else run_direct
    first = final = run()
    retry = fault == "failed_5th_scorer" or (fault == "dead_cli_owner" and not integrated)
    before_retry = counts.copy()
    if retry:
        expected_failure = "score-a-4" if fault == "failed_5th_scorer" else "fit-a"
        if first[expected_failure]["status"] != "failed":
            raise ValueError("fault did not fail its designated producer")
        final = run()
    lease_free("wave_settled", "wave")
    wall = time.perf_counter() - start
    abort = fault == "midrun_5750_abort"
    for row in stages:
        name = row["id"]
        expected = ("failed" if name == "fit-a" else "blocked") if abort and (
            name == "fit-a" or name.startswith(("score-a-", "bootstrap-"))
            or name in {"gate", "archive", "publish"}) else "succeeded"
        if final[name]["status"] != expected:
            raise ValueError(f"unexpected wave status for {name}: {final[name]}")
    for name in ("gate", "archive", "publish"):
        if final[name]["status"] == "succeeded":
            details[name] = read(name)
    fit_count = sum(counts[name] for name in ("fit-a", "fit-b"))
    synthetic_seconds = (2 * fit_step_s * (_WAVE_FIT_STEPS * fit_count
        - (_WAVE_FIT_STEPS - _WAVE_STOP_STEP) * int(abort))
        + score_s * sum(count for name, count in counts.items() if name.startswith("score-")))
    return {"wall_s": wall, "stage_statuses": {name: row["status"] for name, row in final.items()},
            "initial_stage_statuses": {name: row["status"] for name, row in first.items()},
            "stage_executions": dict(counts), "retry_executions": dict(counts - before_retry),
            "reused_artifacts": {name: row["artifacts"] for name, row in final.items()
                                 if row.get("reused")},
            "duplicate_fits": fit_count - 2, "simulated_gpu_hours": synthetic_seconds / 3600,
            "events": events, **details}


def run_wave_topology_benchmark(
    work_dir: Path, *, healthy_pairs: int = 2, faults: tuple[str, ...] = _WAVE_FAULTS,
    fit_step_s: float = 1.0, score_s: float = 60.0,
) -> dict:
    """Compare direct script replay to the R1 stack on isolated CPU fixtures (Linux).

    Direct retries replay the graph from its start. The R1 arm uses verified producer reuse.
    Fit steps and score durations are explicit cost-model inputs. No physical devices, mount
    or publication service are used. The doctor uses a temporary loopback server and real MCP.
    """
    import tempfile

    if os.environ.get("CUDA_VISIBLE_DEVICES") != "" or sys.platform != "linux":
        raise ValueError("wave topology requires Linux and CUDA_VISIBLE_DEVICES=''")
    if type(healthy_pairs) is not int or healthy_pairs < 1:
        raise ValueError("healthy_pairs must be a positive integer")
    if (not isinstance(faults, (tuple, list))
            or any(fault not in _WAVE_FAULTS for fault in faults)
            or len(set(faults)) != len(faults)):
        raise ValueError("faults must be unique names from the wave fault matrix")
    if any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0
           for value in (fit_step_s, score_s)):
        raise ValueError("simulated step and score durations must be finite and positive")

    base = Path(work_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)
    invocation = Path(tempfile.mkdtemp(prefix="wave-", dir=base))
    script = invocation / "worker.py"
    script.write_text(_WAVE_WORKER)
    healthy, failures = [], {}
    for index, fault in enumerate([None] * healthy_pairs + list(faults)):
        order = ["direct", "looplab"][::1 if index % 2 == 0 else -1]
        pair = {arm: _run_wave_arm(invocation / f"{index}-{arm}", script, fault,
                                  arm == "looplab", fit_step_s, score_s) for arm in order}
        direct, candidate = pair["direct"], pair["looplab"]
        if direct.get("gate") != candidate.get("gate") or candidate["duplicate_fits"]:
            raise ValueError("fixture evidence diverged or LoopLab duplicated a fit")
        row = {"execution_order": order, **pair}
        if fault is None:
            healthy.append({**row, "orchestration_overhead_s":
                            candidate["wall_s"] - direct["wall_s"]})
        else:
            failures[fault] = {
                **row, "prevented_duplicate_fits": direct["duplicate_fits"] - candidate["duplicate_fits"],
                "simulated_gpu_hours_saved": direct["simulated_gpu_hours"] - candidate["simulated_gpu_hours"],
            }
    return {"version": 1, "invocation_dir": str(invocation), "physical_gpu_hours": 0,
            "cost_model": {"fit_steps": _WAVE_FIT_STEPS, "barrier_step": _WAVE_STOP_STEP,
                           "fit_step_s": fit_step_s,
                           "score_s": score_s, "fit_devices": 2, "score_devices": 1},
            "healthy": {"pairs": healthy, "orchestration_overhead_s":
                        _mean_sem([row["orchestration_overhead_s"] for row in healthy])},
            "faults": failures}


__all__ = [
    "evaluate_acceleration_claim",
    "run_paired_sidecar_benchmark",
    "run_wave_topology_benchmark",
]
