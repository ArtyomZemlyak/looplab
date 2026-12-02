"""Acceptance tests for attempt-bound per-GPU telemetry and reservation GPU-hours (OPEN-86-14)."""
from __future__ import annotations

import pytest

from looplab.events.eventstore import EventStore
from looplab.events.replay import fold
from looplab.events.run_generation import run_generation_token
from looplab.harness.gpu_telemetry import (
    AttemptGpuTelemetryCollector,
    integrate_device_reservations,
)
from looplab.harness.telemetry import project


def test_gpu_hours_integrate_device_reservations_and_sustained_low_sm_emits_warning_without_kill(
        tmp_path):
    devices = ["GPU-uuid-0", "GPU-uuid-1", "GPU-uuid-2", "GPU-uuid-3"]
    collector = AttemptGpuTelemetryCollector(
        attempt_id="att-ddp-4gpu",
        phase="fit",
        devices=devices,
        low_sm_threshold_pct=25.0,
        sustained_window_samples=3,
    )

    # Queue wait [100.0 -> 400.0] = 300s (must NOT be billed as GPU-hours).
    # Actual 4-GPU reservation [400.0 -> 1300.0] = 900s * 4 GPUs = 3600 GPU-seconds = 1.0 GPU-hour.
    collector.record_reservation(queued_at=100.0, acquired_at=400.0, released_at=1300.0)

    readings = [
        # Sample 1: GPU-0..2 healthy (88%), GPU-3 low (12%)
        {
            "GPU-uuid-0": {"sm_pct": 88.0, "mem_pct": 64.0, "vram_used_mib": 118000, "vram_total_mib": 143771, "sec_per_step": 0.42},
            "GPU-uuid-1": {"sm_pct": 87.0, "mem_pct": 63.0, "vram_used_mib": 117500, "vram_total_mib": 143771, "sec_per_step": 0.42},
            "GPU-uuid-2": {"sm_pct": 89.0, "mem_pct": 65.0, "vram_used_mib": 118200, "vram_total_mib": 143771, "sec_per_step": 0.42},
            "GPU-uuid-3": {"sm_pct": 12.0, "mem_pct": 10.0, "vram_used_mib": 22000, "vram_total_mib": 143771, "sec_per_step": 1.85},
        },
        # Sample 2: transient sampler timeout — must be counted as missed_samples, NEVER as 0% SM!
        RuntimeError("transient NVML query timeout"),
        # Sample 3: GPU-0..2 healthy, GPU-3 still low (14%)
        {
            "GPU-uuid-0": {"sm_pct": 90.0, "mem_pct": 66.0, "vram_used_mib": 119000, "vram_total_mib": 143771, "sec_per_step": 0.41},
            "GPU-uuid-1": {"sm_pct": 88.0, "mem_pct": 64.0, "vram_used_mib": 118000, "vram_total_mib": 143771, "sec_per_step": 0.41},
            "GPU-uuid-2": {"sm_pct": 91.0, "mem_pct": 67.0, "vram_used_mib": 119100, "vram_total_mib": 143771, "sec_per_step": 0.41},
            "GPU-uuid-3": {"sm_pct": 14.0, "mem_pct": 11.0, "vram_used_mib": 22100, "vram_total_mib": 143771, "sec_per_step": 1.90},
        },
        # Sample 4: GPU-0 missing dict entry (single-card miss), GPU-3 second post-miss low sample (10%)
        {
            "GPU-uuid-1": {"sm_pct": 86.0, "mem_pct": 62.0, "vram_used_mib": 118000, "vram_total_mib": 143771, "sec_per_step": 0.42},
            "GPU-uuid-2": {"sm_pct": 88.0, "mem_pct": 64.0, "vram_used_mib": 118500, "vram_total_mib": 143771, "sec_per_step": 0.42},
            "GPU-uuid-3": {"sm_pct": 10.0, "mem_pct": 9.0, "vram_used_mib": 22100, "vram_total_mib": 143771, "sec_per_step": 1.95},
        },
        # Sample 5: GPU-3 third uninterrupted low sample after Sample 2 miss (11%) -> sustained_low_sm!
        {
            "GPU-uuid-0": {"sm_pct": 90.0, "mem_pct": 65.0, "vram_used_mib": 118800, "vram_total_mib": 143771, "sec_per_step": 0.41},
            "GPU-uuid-1": {"sm_pct": 89.0, "mem_pct": 64.0, "vram_used_mib": 118100, "vram_total_mib": 143771, "sec_per_step": 0.41},
            "GPU-uuid-2": {"sm_pct": 90.0, "mem_pct": 66.0, "vram_used_mib": 118900, "vram_total_mib": 143771, "sec_per_step": 0.41},
            "GPU-uuid-3": {"sm_pct": 11.0, "mem_pct": 9.5, "vram_used_mib": 22100, "vram_total_mib": 143771, "sec_per_step": 1.92},
        },
    ]

    for idx, item in enumerate(readings):
        def _probe(_devs, current=item):
            if isinstance(current, Exception):
                raise current
            return current

        collector.poll_once(_probe, timestamp=410.0 + idx * 60.0)

    summary = collector.summarize()
    assert summary["gpu_hours"] == pytest.approx(1.0)
    assert summary["queue_wait_seconds"] == pytest.approx(300.0)
    assert summary["kill_issued"] is False
    assert summary["probe_failures"] == 1
    assert summary["poll_ticks"] == 5

    # GPU-0 had 3 valid samples (88.0, 90.0, 90.0) and 2 misses (global timeout + missing entry);
    # misses never dragged mean_sm_pct down toward 0%!
    gpu0 = summary["per_device"]["GPU-uuid-0"]
    assert gpu0["sample_count"] == 3
    assert gpu0["missed_samples"] == 2
    assert gpu0["mean_sm_pct"] == pytest.approx(89.333, abs=1e-3)
    assert gpu0["sustained_low_sm"] is False

    # GPU-3 had 1 low sample before the miss and 3 consecutive low-SM samples after (14%, 10%, 11%) -> advisory warning without kill!
    gpu3 = summary["per_device"]["GPU-uuid-3"]
    assert gpu3["sample_count"] == 4
    assert gpu3["missed_samples"] == 1
    assert gpu3["max_consecutive_low_samples"] == 3
    assert gpu3["sustained_low_sm"] is True
    assert len(summary["underutilization_warnings"]) == 1
    warn = summary["underutilization_warnings"][0]
    assert warn["device_uuid"] == "GPU-uuid-3"
    assert warn["kill_issued"] is False

    # Native telemetry projection preserves None when unmeasured, and integrates reservations when supplied.
    store = EventStore(tmp_path / "events.jsonl")
    store.append("run_started", {"direction": "max", "run_id": "tel-run", "run_uid": "u-1"})
    events = store.read_all()
    state = fold(events)
    gen = run_generation_token(events)

    unmeasured = project(events, state, gen)
    assert unmeasured["native"]["gpu_hours"] == {
        "value": None,
        "coverage": "not_derived_from_wall_seconds",
    }

    measured = project(events, state, gen, gpu_reservations=[{
        "devices": ["GPU-uuid-0", "GPU-uuid-1"],
        "queued_at": 10.0,
        "acquired_at": 70.0,
        "released_at": 1870.0,
    }])
    assert measured["native"]["gpu_hours"]["value"] == pytest.approx(1.0)
    assert measured["native"]["gpu_hours"]["queue_wait_seconds"] == pytest.approx(60.0)

    # Negative validation: released_at < acquired_at is rejected fail-closed.
    with pytest.raises(ValueError, match="invalid device reservation"):
        integrate_device_reservations([{
            "devices": ["GPU-uuid-0"],
            "queued_at": 10.0,
            "acquired_at": 50.0,
            "released_at": 40.0,
        }])


def test_missing_or_expired_telemetry_ticks_break_low_sm_streak_and_wrap_runs_periodic_sampler(
        tmp_path, monkeypatch):
    import sys
    from looplab.harness.external_attempts import wrap_command
    from looplab.harness.gpu_telemetry import nvidia_smi_gpu_sampler

    # 1. C5-08: `low -> missing -> low -> low` MUST break the streak on the missing tick (< 3).
    col_miss = AttemptGpuTelemetryCollector(
        attempt_id="att-miss-gap",
        phase="fit",
        devices=["GPU-uuid-0"],
        low_sm_threshold_pct=25.0,
        sustained_window_samples=3,
        expected_cadence_s=10.0,
        max_sample_gap_s=25.0,
    )
    col_miss.poll_once(lambda _: {"GPU-uuid-0": {"sm_pct": 12.0}}, timestamp=10.0)
    col_miss.poll_once(lambda _: {}, timestamp=20.0)  # missing tick breaks streak!
    col_miss.poll_once(lambda _: {"GPU-uuid-0": {"sm_pct": 11.0}}, timestamp=30.0)
    col_miss.poll_once(lambda _: {"GPU-uuid-0": {"sm_pct": 10.0}}, timestamp=40.0)
    sum_miss = col_miss.summarize()
    assert sum_miss["per_device"]["GPU-uuid-0"]["max_consecutive_low_samples"] == 2
    assert sum_miss["per_device"]["GPU-uuid-0"]["sustained_low_sm"] is False
    assert sum_miss["underutilization_warnings"] == []

    # 2. C5-08: `low (t=0) -> low (t=10) -> expired gap -> low (t=100)` MUST break streak too!
    col_gap = AttemptGpuTelemetryCollector(
        attempt_id="att-expired-gap",
        phase="fit",
        devices=["GPU-uuid-0"],
        low_sm_threshold_pct=25.0,
        sustained_window_samples=3,
        expected_cadence_s=10.0,
        max_sample_gap_s=25.0,
    )
    col_gap.poll_once(lambda _: {"GPU-uuid-0": {"sm_pct": 12.0}}, timestamp=0.0)
    col_gap.poll_once(lambda _: {"GPU-uuid-0": {"sm_pct": 11.0}}, timestamp=10.0)
    col_gap.poll_once(lambda _: {"GPU-uuid-0": {"sm_pct": 10.0}}, timestamp=100.0)  # 90s > 25s!
    sum_gap = col_gap.summarize()
    assert sum_gap["per_device"]["GPU-uuid-0"]["expired_gaps"] == 1
    assert sum_gap["per_device"]["GPU-uuid-0"]["max_consecutive_low_samples"] == 2
    assert sum_gap["per_device"]["GPU-uuid-0"]["sustained_low_sm"] is False

    # 3. Under CUDA_VISIBLE_DEVICES="", production `nvidia_smi_gpu_sampler` touches zero GPU state.
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    assert nvidia_smi_gpu_sampler(["GPU-fake-0"]) == {}

    # 4. P1-09: `wrap_command` runs periodic bounded telemetry ticks during `run_argv` and emits
    #    advisory sustained-low SM warning without auto-killing the fit!
    class _FakeLease:
        physical_ids = ["GPU-fake-0"]
        cuda_visible_devices = ""
        released = False

        def release(self):
            self.released = True

    lease_obj = _FakeLease()

    class _FakeAllocator:
        inventory = ["GPU-fake-0"]

        def __init__(self, _root):
            pass

        def acquire(self, **_req):
            return lease_obj

        def cancel_pending(self):
            pass

    ticks_seen: list[int] = []

    def _fake_periodic_sampler(devs):
        ticks_seen.append(len(ticks_seen) + 1)
        return {d: {"sm_pct": 9.0, "mem_pct": 12.0, "vram_used_mib": 16000, "vram_total_mib": 143771} for d in devs}

    receipt = wrap_command(
        name="periodic-fit",
        argv=[sys.executable, "-c", "import time; time.sleep(0.16); print('fit-ok')"],
        run_root=tmp_path / "runs",
        gpus="auto:1",
        profile="gpu-smoke",
        stage="fit",
        allocator_factory=_FakeAllocator,
        gpu_sampler=_fake_periodic_sampler,
        telemetry_interval_s=0.03,
        cwd=tmp_path,
    )
    assert receipt["status"] == "succeeded"
    assert receipt["exit_code"] == 0
    assert lease_obj.released is True
    tel = receipt["gpu_telemetry"]
    assert tel["job_role"] == "fit"
    assert tel["poll_ticks"] >= 4
    assert tel["kill_issued"] is False
    assert tel["per_device"]["GPU-fake-0"]["sustained_low_sm"] is True
    assert tel["per_device"]["GPU-fake-0"]["sample_coverage_ratio"] == pytest.approx(1.0)
    assert len(tel["underutilization_warnings"]) == 1
    assert tel["underutilization_warnings"][0]["kill_issued"] is False
