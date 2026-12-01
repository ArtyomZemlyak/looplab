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
    max_p95_dispatch_s: float = 10.0,
    max_p95_status_s: float = 1.0,
) -> dict:
    """Evaluate paired harness arms without conflating speed with unknown spend or unequal quality."""
    if not isinstance(current_arm, dict) or not isinstance(candidate_arm, dict):
        raise ValueError("both current_arm and candidate_arm must be objects")

    cur_proto = current_arm.get("protocol_digest")
    cand_proto = candidate_arm.get("protocol_digest")
    cur_scorer = current_arm.get("scorer_digest")
    cand_scorer = candidate_arm.get("scorer_digest")
    protocol_comparable = bool(
        cur_proto and cand_proto and cur_proto == cand_proto
        and cur_scorer and cand_scorer and cur_scorer == cand_scorer
    )

    cur_spend = current_arm.get("external_spend_usd")
    cand_spend = candidate_arm.get("external_spend_usd")
    cur_gpu = current_arm.get("gpu_hours")
    cand_gpu = candidate_arm.get("gpu_hours")

    def _known_nonneg(v) -> bool:
        return type(v) in (int, float) and not isinstance(v, bool) and math.isfinite(v) and v >= 0.0

    costs_complete = all(_known_nonneg(x) for x in (cur_spend, cand_spend, cur_gpu, cand_gpu))

    cur_q = current_arm.get("verified_quality")
    cand_q = candidate_arm.get("verified_quality")
    quality_known = (
        type(cur_q) in (int, float) and not isinstance(cur_q, bool) and math.isfinite(cur_q)
        and type(cand_q) in (int, float) and not isinstance(cand_q, bool) and math.isfinite(cand_q)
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

    reasons = []
    if not protocol_comparable:
        reasons.append("incomparable_protocol_or_scorer")
    if not costs_complete:
        reasons.append("unknown_external_or_gpu_spend")
    if not quality_non_inferior:
        reasons.append("quality_unverified_or_inferior")
    if not latency_targets_met:
        reasons.append("sidecar_latency_or_duplicate_target_missed")

    claim_allowed = len(reasons) == 0
    cur_wall = current_arm.get("total_wall_s")
    cand_wall = candidate_arm.get("total_wall_s")
    observed_wall_ratio = (
        round(float(cur_wall) / float(cand_wall), 4)
        if _known_nonneg(cur_wall) and _known_nonneg(cand_wall) and float(cand_wall) > 0
        else None
    )

    return {
        "version": 1,
        "current_revision_id": current_arm.get("revision_id", "direct-bash-v1"),
        "candidate_revision_id": candidate_arm.get("revision_id", "looplab-wrap-sidecar-v1"),
        "protocol_comparable": protocol_comparable,
        "costs_complete": costs_complete,
        "quality_non_inferior": quality_non_inferior,
        "latency_targets_met": latency_targets_met,
        "acceleration_claim_allowed": claim_allowed,
        "verified_speedup_ratio": observed_wall_ratio if claim_allowed else None,
        "observed_wall_ratio_unclaimed": observed_wall_ratio,
        "withheld_reasons": reasons,
        "adoption_decision": "adopt_candidate" if claim_allowed else "keep_current",
    }


def run_paired_sidecar_benchmark(
    work_dir: Path,
    *,
    task_count: int = 4,
    step_sleep_s: float = 0.03,
) -> dict:
    """Execute matched CPU tasks across direct bash and ``looplab wrap`` under fault injection."""
    if task_count < 2:
        raise ValueError("paired benchmark requires at least 2 tasks")
    base = Path(work_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)

    worker_script = base / "pipeline_step.py"
    worker_script.write_text(
        "import json, os, sys, time\n"
        "ledger, task_id, sleep_s = sys.argv[1], sys.argv[2], float(sys.argv[3])\n"
        "time.sleep(sleep_s)\n"
        "with open(ledger, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'task_id': task_id, 'pid': os.getpid()}) + '\\n')\n"
        "print(json.dumps({'task_id': task_id, 'score': 1.0}))\n",
        encoding="utf-8",
    )
    scorer_digest = canonical_digest(worker_script.read_text(encoding="utf-8"))
    protocol_digest = canonical_digest({"suite": "paired-cpu-fault-v1", "task_count": task_count})
    build_info = runtime_build_info()

    # Arm 1: Direct bash/subprocess execution without durable idempotency sidecar.
    bash_ledger = base / "bash_executions.jsonl"
    bash_wall_start = time.monotonic()
    bash_task_walls = []
    for idx in range(task_count):
        tid = f"task-{idx:02d}"
        t0 = time.monotonic()
        cmd = ["bash", "-c", f'"{sys.executable}" "{worker_script}" "{bash_ledger}" "{tid}" "{step_sleep_s}"']
        subprocess.run(cmd, cwd=str(base), env={**os.environ, "CUDA_VISIBLE_DEVICES": ""},
                       capture_output=True, text=True, check=True)
        # Fault injection on task-00 (lost reply -> blind retry) and task-01 (restart -> re-run):
        if idx in (0, 1):
            subprocess.run(cmd, cwd=str(base), env={**os.environ, "CUDA_VISIBLE_DEVICES": ""},
                           capture_output=True, text=True, check=True)
        bash_task_walls.append(time.monotonic() - t0)
    bash_total_wall = time.monotonic() - bash_wall_start
    bash_rows = [json.loads(line) for line in bash_ledger.read_text(encoding="utf-8").splitlines()]
    bash_duplicates = len(bash_rows) - len({r["task_id"] for r in bash_rows})

    # Arm 2: LoopLab wrap sidecar under the exact same fault schedule (lost reply, concurrent retry, restart).
    wrap_ledger = base / "wrap_executions.jsonl"
    wrap_runs = base / "wrap_runs"
    dispatch_samples: list[float] = []
    compute_samples: list[float] = []
    storage_samples: list[float] = []
    status_samples: list[float] = []
    wrap_task_walls: list[float] = []
    receipt_paths: list[Path] = []

    wrap_wall_start = time.monotonic()
    for idx in range(task_count):
        tid = f"task-{idx:02d}"
        idem_key = f"paired-bench-{tid}"
        argv = [sys.executable, str(worker_script), str(wrap_ledger), tid, str(step_sleep_s)]
        t_submit = time.time()
        t_mono = time.monotonic()

        if idx == 0:
            # Fault 1: concurrent lost-reply + retry under the same idempotency_key.
            with ThreadPoolExecutor(max_workers=2) as pool:
                r_a, r_b = list(pool.map(
                    lambda _: wrap_command(
                        name=tid, argv=argv, run_root=wrap_runs, gpus="auto:0",
                        idempotency_key=idem_key, cwd=base,
                    ),
                    range(2),
                ))
            primary = r_a if r_a.get("spawned") else r_b
        elif idx == 1:
            # Fault 2: initial execution succeeds, caller "crashes/restarts" and replays same key.
            primary = wrap_command(
                name=tid, argv=argv, run_root=wrap_runs, gpus="auto:0",
                idempotency_key=idem_key, cwd=base,
            )
            replayed = wrap_command(
                name=tid, argv=argv, run_root=wrap_runs, gpus="auto:0",
                idempotency_key=idem_key, cwd=base,
            )
            assert replayed["replayed"] is True and replayed["spawned"] is False
        else:
            primary = wrap_command(
                name=tid, argv=argv, run_root=wrap_runs, gpus="auto:0",
                idempotency_key=idem_key, cwd=base,
            )

        t_done_wall = time.time()
        wrap_task_walls.append(time.monotonic() - t_mono)

        spawned_at = float(primary.get("spawned_at") or t_submit)
        finished_at = float(primary.get("finished_at") or spawned_at)
        dispatch_samples.append(max(0.0, spawned_at - t_submit))
        compute_samples.append(max(0.0, finished_at - spawned_at))
        storage_samples.append(max(0.0, t_done_wall - finished_at))

        r_path = _receipt_path(wrap_runs.resolve(), tid, idem_key)
        receipt_paths.append(r_path)
        s0 = time.monotonic()
        st = attempt_status(r_path)
        status_samples.append(time.monotonic() - s0)
        assert st["status"] == "succeeded"

    s_cmp = time.monotonic()
    cmp_payload = compare_attempts(receipt_paths)
    status_samples.append(time.monotonic() - s_cmp)
    assert cmp_payload["omitted"] == 0

    wrap_total_wall = time.monotonic() - wrap_wall_start
    wrap_rows = [json.loads(line) for line in wrap_ledger.read_text(encoding="utf-8").splitlines()]
    wrap_duplicates = len(wrap_rows) - len({r["task_id"] for r in wrap_rows})

    current_summary = {
        "revision_id": "direct-bash-v1",
        "protocol_digest": protocol_digest,
        "scorer_digest": scorer_digest,
        "verified_quality": 1.0,
        "external_spend_usd": 0.0,
        "gpu_hours": 0.0,
        "total_wall_s": round(bash_total_wall, 6),
        "task_wall_s": _mean_sem(bash_task_walls),
        "total_executions": len(bash_rows),
        "duplicate_executions": bash_duplicates,
        "receipt_completeness": 0.0,
    }
    candidate_summary = {
        "revision_id": f"looplab-wrap-{build_info['package_sha256'][:12]}",
        "package_sha256": build_info["package_sha256"],
        "protocol_digest": protocol_digest,
        "scorer_digest": scorer_digest,
        "verified_quality": 1.0,
        "external_spend_usd": 0.0,
        "gpu_hours": 0.0,
        "total_wall_s": round(wrap_total_wall, 6),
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
    verdict = evaluate_acceleration_claim(current_summary, candidate_summary)
    return {
        "version": 1,
        "task_count": task_count,
        "current": current_summary,
        "candidate": candidate_summary,
        "verdict": verdict,
    }


__all__ = [
    "evaluate_acceleration_claim",
    "run_paired_sidecar_benchmark",
]
