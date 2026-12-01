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
        # Sample 4: GPU-0 missing dict entry (single-card miss), GPU-3 third low sample (10%)
        {
            "GPU-uuid-1": {"sm_pct": 86.0, "mem_pct": 62.0, "vram_used_mib": 118000, "vram_total_mib": 143771, "sec_per_step": 0.42},
            "GPU-uuid-2": {"sm_pct": 88.0, "mem_pct": 64.0, "vram_used_mib": 118500, "vram_total_mib": 143771, "sec_per_step": 0.42},
            "GPU-uuid-3": {"sm_pct": 10.0, "mem_pct": 9.0, "vram_used_mib": 22100, "vram_total_mib": 143771, "sec_per_step": 1.95},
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

    # GPU-0 had 2 valid samples (88.0 and 90.0) and 2 misses (global timeout + missing entry);
    # misses never dragged mean_sm_pct down toward 0%!
    gpu0 = summary["per_device"]["GPU-uuid-0"]
    assert gpu0["sample_count"] == 2
    assert gpu0["missed_samples"] == 2
    assert gpu0["mean_sm_pct"] == pytest.approx(89.0)
    assert gpu0["sustained_low_sm"] is False

    # GPU-3 had 3 consecutive low-SM samples (12%, 14%, 10%) -> advisory warning without kill!
    gpu3 = summary["per_device"]["GPU-uuid-3"]
    assert gpu3["sample_count"] == 3
    assert gpu3["missed_samples"] == 1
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
