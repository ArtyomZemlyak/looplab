"""CPU acceptance for the paired wave and its six recovery branches."""
import json
import sys
from pathlib import Path

import pytest

from looplab.core.artifact_manifest import file_sha256
from looplab.harness.sidecar_benchmark import run_wave_topology_benchmark

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux lease subreaper")


@pytest.fixture(scope="module")
def wave(tmp_path_factory):
    result = run_wave_topology_benchmark(tmp_path_factory.mktemp("wave"))
    return json.loads(json.dumps(result, allow_nan=False))


def test_healthy_pairs_execute_the_same_topology_in_alternating_order(wave):
    first, second = wave["healthy"]["pairs"]
    assert first["execution_order"] == ["direct", "looplab"]
    assert second["execution_order"] == ["looplab", "direct"]
    assert wave["physical_gpu_hours"] == 0
    assert wave["healthy"]["orchestration_overhead_s"]["n_tasks"] == 2
    for pair in (first, second):
        assert pair["orchestration_overhead_s"] == pair["looplab"]["wall_s"] - pair["direct"]["wall_s"]
        for arm in (pair["direct"], pair["looplab"]):
            assert len(arm["stage_executions"]) == 76
            assert set(arm["stage_executions"].values()) == {1}
            assert arm["gate"]["gate_verdict"] == "PASS"
            assert len(arm["gate"]["conditions"]) == 60
        assert pair["direct"]["gate"] == pair["looplab"]["gate"]


def test_sigkill_quarantines_live_ranks_then_adopts(wave):
    pair = wave["faults"]["dead_cli_owner"]
    result = pair["looplab"]
    killed, = [e for e in result["events"] if e["event"] == "owner_killed"]
    exited, = [e for e in result["events"] if e["event"] == "owner_adopted_exit"]
    assert killed["lease_quarantined"] and killed["adopted_status"] == "running"
    assert exited["status"] == "exited" and exited["seq"] > killed["seq"]
    assert result["stage_executions"]["fit-a"] == 1
    assert pair["simulated_gpu_hours_saved"] == pytest.approx(6.75)
    assert pair["simulated_gpu_hours_saved"] > 0
    assert pair["prevented_duplicate_fits"] == pair["direct"]["duplicate_fits"] > 0


def test_retry_runs_only_failed_scorer_among_fit_and_score_stages(wave):
    pair = wave["faults"]["failed_5th_scorer"]
    candidate = pair["looplab"]
    names = {name for name in candidate["stage_statuses"] if name.startswith(("fit-", "score-"))}
    assert [name for name in names if candidate["initial_stage_statuses"][name] != "succeeded"] == [
        "score-a-4"]
    assert {name: candidate["retry_executions"][name] for name in names
            if name in candidate["retry_executions"]} == {"score-a-4": 1}
    reused = candidate["reused_artifacts"]
    assert set(reused) & names == names - {"score-a-4"}
    index = next(i for i, fault in enumerate(wave["faults"], 2) if fault == "failed_5th_scorer")
    worktree = Path(wave["invocation_dir"]) / f"{index}-looplab"
    for name in names - {"score-a-4"}:
        artifact, = reused[name]
        assert artifact["sha256"] == file_sha256(worktree / artifact["path"])
    assert pair["prevented_duplicate_fits"] == 2
    assert pair["simulated_gpu_hours_saved"] == pytest.approx((2 * 2 * 6000 + 9 * 60) / 3600)


def test_midrun_abort_preserves_healthy_sibling_and_blocks_paired_analysis(wave):
    result = wave["faults"]["midrun_5750_abort"]["looplab"]
    statuses = result["stage_statuses"]
    assert statuses["fit-a"] == "failed" and statuses["fit-b"] == "succeeded"
    for cut in range(5):
        assert statuses[f"score-a-{cut}"] == "blocked"
        assert statuses[f"score-b-{cut}"] == "succeeded"
    assert statuses["gate"] == statuses["archive"] == statuses["publish"] == "blocked"
    fits = {e["stage"]: (e["ranks"], e["step"]) for e in result["events"]
            if e["event"] == "fit_barrier"}
    assert fits == {"fit-a": (2, 5750), "fit-b": (2, 5750)}
    verdicts = {e["stage"]: e["verdict"] for e in result["events"] if e["event"] == "fit_verdict"}
    assert verdicts == {"fit-a": "emergency_abort", "fit-b": "continue"}


def test_missing_remote_receipt_retains_local_archive(wave):
    archive = wave["faults"]["fuse_stall"]["looplab"]["archive"]
    assert archive == {"local_verified": True, "mount_verified": "unknown", "remote_verified": "unknown",
                       "cleanup_allowed": False, "local_retained": True}


def test_lost_put_resumes_without_second_put_to_committed_page(wave):
    pair = wave["faults"]["partial_confluence_put"]
    publish = pair["looplab"]["publish"]
    assert publish["initial_status"] == "PARTIAL_RECOVERY_REQUIRED"
    assert publish["status"] == "VERIFIED"
    assert publish["puts"] == ["1", "2", "3"]
    assert publish["reads"].count("1") >= 2
    assert publish["versions"] == {"1": 2, "2": 2, "3": 2}
    assert pair["direct"]["publish"]["puts"] == ["1", "1", "2", "3"]
    assert pair["direct"]["publish"]["body_sha256"] == publish["body_sha256"]


def test_missed_wakeup_restarts_at_same_durable_action(wave):
    result = wave["faults"]["missed_agent_wakeup"]["looplab"]["client"]
    assert result["unfinished_action_key"]
    assert type(result["event_id"]) is int and result["event_id"] >= 0
    assert result["dispatches"] == 1 and result["duplicate_dispatches"] == 0


def test_fault_matrix_proves_no_duplicate_fits_and_release_before_cpu_stages(wave):
    pairs = [*wave["healthy"]["pairs"], *wave["faults"].values()]
    assert len(wave["faults"]) == 6
    for pair in pairs:
        assert pair["looplab"]["duplicate_fits"] == 0
        for arm in (pair["direct"], pair["looplab"]):
            events = arm["events"]
            last_release = max(e["seq"] for e in events if e["event"] in {"fit_release", "score_release"})
            active_cpu = [e for e in events if e["event"] in {"cpu_start", "page-put", "page-read"}]
            for start in [*active_cpu, events[-1]]:
                proof = events[start["seq"] - 2]
                assert proof["event"] == "all_devices_free" and proof["stage"] == start["stage"]
                assert set(proof["devices"]) == {f"GPU-wave-{i}" for i in range(4)}
                assert last_release < proof["seq"] < start["seq"]
            if arm["stage_statuses"]["gate"] == "succeeded":
                bootstraps = [e for e in active_cpu if e["stage"].startswith("bootstrap-")]
                assert len(bootstraps) == 60
                assert {e["stage"] for e in active_cpu} >= {"archive", "publish"}
            else:
                assert active_cpu == []


@pytest.mark.parametrize(("kwargs", "pattern"), [
    ({"faults": "dead_cli_owner"}, "faults"),
    ({"faults": None}, "faults"),
    ({"faults": ("dead_cli_owner", "dead_cli_owner")}, "faults"),
    ({"healthy_pairs": True}, "healthy_pairs"),
    ({"fit_step_s": True}, "durations"),
])
def test_wave_benchmark_validates_arguments_before_spawning(tmp_path, kwargs, pattern):
    with pytest.raises(ValueError, match=pattern):
        run_wave_topology_benchmark(tmp_path, **kwargs)
