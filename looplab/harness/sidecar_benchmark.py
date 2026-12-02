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


__all__ = [
    "evaluate_acceleration_claim",
    "run_paired_sidecar_benchmark",
]
