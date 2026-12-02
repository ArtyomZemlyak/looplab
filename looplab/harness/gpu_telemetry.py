"""Attempt-bound per-GPU utilization telemetry and device-reservation GPU-hour accounting.

Rules enforced here (OPEN-86-14):
1. ``gpu_hours`` is strictly the integral of verified physical device reservations
   ``sum((released_at - acquired_at) * device_count / 3600.0)`` — queue wait before lease acquisition
   is tracked separately as ``queue_wait_seconds`` and never billed as GPU usage, while unmeasured
   external runs preserve ``gpu_hours = None``.
2. Samples are bound to ``(attempt_id, phase, device_uuid)``. Transient sampler misses or timeouts
   increment ``missed_samples`` and are NEVER recorded as synthetic 0% utilization.
3. Sustained low SM% during a ``fit`` phase emits a structured ``underutilization_warnings`` entry
   for operator/executor optimization without ever issuing an automatic kill signal to a healthy fit.
"""
from __future__ import annotations

import math
import os
import subprocess
import threading
from typing import Callable


def _valid_pct(val) -> float | None:
    if type(val) in (int, float) and not isinstance(val, bool) and math.isfinite(val) and 0.0 <= val <= 100.0:
        return float(val)
    return None


def _valid_nonneg(val) -> float | None:
    if type(val) in (int, float) and not isinstance(val, bool) and math.isfinite(val) and val >= 0.0:
        return float(val)
    return None


def integrate_device_reservations(reservations: list[dict] | None) -> dict:
    """Integrate actual physical device ownership intervals separately from queue wait time."""
    if reservations is None:
        return {
            "gpu_hours": None,
            "device_seconds": None,
            "queue_wait_seconds": None,
            "coverage": "not_derived_from_wall_seconds",
        }
    if not isinstance(reservations, list):
        raise ValueError("reservations must be a list of interval objects or None")
    total_device_seconds = 0.0
    total_queue_wait = 0.0
    for row in reservations:
        if not isinstance(row, dict):
            raise ValueError("reservation entry must be an object")
        devices = row.get("devices")
        acquired = row.get("acquired_at")
        released = row.get("released_at")
        queued = row.get("queued_at", acquired)
        if (not isinstance(devices, list)
                or any(not isinstance(d, str) or not d.strip() for d in devices)
                or type(acquired) not in (int, float) or isinstance(acquired, bool)
                or type(released) not in (int, float) or isinstance(released, bool)
                or type(queued) not in (int, float) or isinstance(queued, bool)
                or not (math.isfinite(acquired) and math.isfinite(released) and math.isfinite(queued))
                or released < acquired or acquired < queued):
            raise ValueError("invalid device reservation interval or timestamps")
        unique_devices = len(set(devices))
        total_device_seconds += (float(released) - float(acquired)) * unique_devices
        total_queue_wait += float(acquired) - float(queued)
    return {
        "gpu_hours": total_device_seconds / 3600.0,
        "device_seconds": total_device_seconds,
        "queue_wait_seconds": total_queue_wait,
        "coverage": "device_reservation_integral",
    }


def nvidia_smi_gpu_sampler(devices: list[str], *, timeout_s: float = 2.0) -> dict[str, dict] | None:
    """Query read-only per-UUID utilization via ``nvidia-smi`` when GPUs are permitted.

    Strictly respects ``CUDA_VISIBLE_DEVICES=""`` (returns ``{}`` immediately without touching
    any GPU binary or driver when host environment disables GPU visibility).
    """
    if not devices:
        return {}
    if os.environ.get("CUDA_VISIBLE_DEVICES") == "":
        return {}
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=uuid,utilization.gpu,utilization.memory,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=max(0.2, float(timeout_s)),
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    wanted = set(devices)
    out: dict[str, dict] = {}
    for raw_line in (proc.stdout or "").splitlines():
        parts = [p.strip() for p in raw_line.split(",")]
        if len(parts) < 5:
            continue
        uuid = parts[0]
        if uuid not in wanted:
            continue
        try:
            sm_pct = float(parts[1])
        except ValueError:
            sm_pct = None
        try:
            mem_pct = float(parts[2])
        except ValueError:
            mem_pct = None
        try:
            vram_used = float(parts[3])
        except ValueError:
            vram_used = None
        try:
            vram_total = float(parts[4])
        except ValueError:
            vram_total = None
        out[uuid] = {
            "sm_pct": sm_pct,
            "mem_pct": mem_pct,
            "vram_used_mib": vram_used,
            "vram_total_mib": vram_total,
        }
    return out


class AttemptGpuTelemetryCollector:
    """Lightweight attempt- and phase-bound per-UUID GPU utilization collector."""

    def __init__(
        self,
        *,
        attempt_id: str,
        phase: str = "fit",
        devices: list[str],
        low_sm_threshold_pct: float = 25.0,
        sustained_window_samples: int = 3,
        expected_cadence_s: float = 60.0,
        max_sample_gap_s: float | None = None,
    ):
        if not isinstance(attempt_id, str) or not attempt_id.strip():
            raise ValueError("attempt_id must be a non-empty string")
        if not isinstance(phase, str) or not phase.strip():
            raise ValueError("phase must be a non-empty string")
        if not isinstance(devices, list) or not devices or any(not isinstance(d, str) or not d for d in devices):
            raise ValueError("AttemptGpuTelemetryCollector requires at least one physical device UUID")
        if sustained_window_samples < 1:
            raise ValueError("sustained_window_samples must be >= 1")
        if (type(expected_cadence_s) not in (int, float) or isinstance(expected_cadence_s, bool)
                or not math.isfinite(expected_cadence_s) or expected_cadence_s <= 0):
            raise ValueError("expected_cadence_s must be a positive finite number")
        effective_max_gap = float(expected_cadence_s) * 2.0 if max_sample_gap_s is None else float(max_sample_gap_s)
        if not math.isfinite(effective_max_gap) or effective_max_gap <= 0:
            raise ValueError("max_sample_gap_s must be a positive finite number")
        self.attempt_id = attempt_id.strip()
        self.phase = phase.strip()
        self.devices = list(dict.fromkeys(devices))
        self.low_sm_threshold_pct = float(low_sm_threshold_pct)
        self.sustained_window_samples = int(sustained_window_samples)
        self.expected_cadence_s = float(expected_cadence_s)
        self.max_sample_gap_s = effective_max_gap
        self._lock = threading.Lock()
        self._poll_ticks: int = 0
        self._samples_by_uuid: dict[str, list[dict]] = {u: [] for u in self.devices}
        self._events_by_uuid: dict[str, list[dict]] = {u: [] for u in self.devices}
        self._missed_by_uuid: dict[str, int] = {u: 0 for u in self.devices}
        self._probe_failures: int = 0
        self._reservations: list[dict] = []

    def record_reservation(self, *, queued_at: float, acquired_at: float, released_at: float,
                           devices: list[str] | None = None) -> None:
        with self._lock:
            self._reservations.append({
                "devices": list(self.devices if devices is None else devices),
                "queued_at": float(queued_at),
                "acquired_at": float(acquired_at),
                "released_at": float(released_at),
            })

    def poll_once(self, sampler: Callable[[list[str]], dict[str, dict] | None], *, timestamp: float) -> None:
        """Collect one sample tick from ``sampler(devices)``; probe failures count as misses, never 0%."""
        ts = float(timestamp)
        try:
            reading = sampler(list(self.devices))
        except Exception:  # noqa: BLE001 — hardware telemetry failure is advisory and never aborts fit
            with self._lock:
                self._poll_ticks += 1
                self._probe_failures += 1
                for uuid in self.devices:
                    self._missed_by_uuid[uuid] += 1
                    self._events_by_uuid[uuid].append({"kind": "miss", "timestamp": ts})
            return
        if not isinstance(reading, dict):
            with self._lock:
                self._poll_ticks += 1
                self._probe_failures += 1
                for uuid in self.devices:
                    self._missed_by_uuid[uuid] += 1
                    self._events_by_uuid[uuid].append({"kind": "miss", "timestamp": ts})
            return
        with self._lock:
            self._poll_ticks += 1
            for uuid in self.devices:
                item = reading.get(uuid)
                if not isinstance(item, dict):
                    self._missed_by_uuid[uuid] += 1
                    self._events_by_uuid[uuid].append({"kind": "miss", "timestamp": ts})
                    continue
                sm = _valid_pct(item.get("sm_pct"))
                mem = _valid_pct(item.get("mem_pct"))
                vram_used = _valid_nonneg(item.get("vram_used_mib"))
                vram_total = _valid_nonneg(item.get("vram_total_mib"))
                sec_per_step = _valid_nonneg(item.get("sec_per_step"))
                if sm is None:
                    # Missing SM% is a missed sample, never coerced to 0.0%, and breaks low-SM streak.
                    self._missed_by_uuid[uuid] += 1
                    self._events_by_uuid[uuid].append({"kind": "miss", "timestamp": ts})
                    continue
                sample_row = {
                    "timestamp": ts,
                    "sm_pct": sm,
                    "mem_pct": mem,
                    "vram_used_mib": vram_used,
                    "vram_total_mib": vram_total,
                    "sec_per_step": sec_per_step,
                }
                self._samples_by_uuid[uuid].append(sample_row)
                self._events_by_uuid[uuid].append({"kind": "sample", "timestamp": ts, "sm_pct": sm})

    def summarize(self) -> dict:
        """Produce compact per-UUID telemetry summary, reservation GPU-hours and non-lethal warnings."""
        with self._lock:
            reservations_snapshot = list(self._reservations)
            poll_ticks = self._poll_ticks
            probe_failures = self._probe_failures
            samples_snapshot = {u: list(self._samples_by_uuid[u]) for u in self.devices}
            events_snapshot = {u: list(self._events_by_uuid[u]) for u in self.devices}
            missed_snapshot = dict(self._missed_by_uuid)

        accounting = integrate_device_reservations(reservations_snapshot if reservations_snapshot else None)
        per_device = {}
        warnings = []
        for uuid in self.devices:
            samples = samples_snapshot[uuid]
            events = events_snapshot[uuid]
            missed = missed_snapshot[uuid]
            coverage_ratio = round(len(samples) / poll_ticks, 4) if poll_ticks > 0 else 0.0
            if not samples:
                per_device[uuid] = {
                    "sample_count": 0,
                    "missed_samples": missed,
                    "sample_coverage_ratio": coverage_ratio,
                    "expired_gaps": 0,
                    "max_consecutive_low_samples": 0,
                    "mean_sm_pct": None,
                    "min_sm_pct": None,
                    "max_sm_pct": None,
                    "mean_mem_pct": None,
                    "peak_vram_used_mib": None,
                    "vram_total_mib": None,
                    "mean_sec_per_step": None,
                    "sustained_low_sm": False,
                }
                continue
            sm_vals = [s["sm_pct"] for s in samples]
            mem_vals = [s["mem_pct"] for s in samples if s["mem_pct"] is not None]
            vram_vals = [s["vram_used_mib"] for s in samples if s["vram_used_mib"] is not None]
            totals = [s["vram_total_mib"] for s in samples if s["vram_total_mib"] is not None]
            step_vals = [s["sec_per_step"] for s in samples if s["sec_per_step"] is not None]

            streak = 0
            max_low_streak = 0
            expired_gaps = 0
            prev_sample_ts: float | None = None
            for ev in events:
                if ev["kind"] != "sample":
                    streak = 0
                    prev_sample_ts = None
                    continue
                ts = ev["timestamp"]
                if prev_sample_ts is not None and (
                    ts < prev_sample_ts or (ts - prev_sample_ts) > self.max_sample_gap_s
                ):
                    expired_gaps += 1
                    streak = 0
                prev_sample_ts = ts
                if ev["sm_pct"] < self.low_sm_threshold_pct:
                    streak += 1
                    max_low_streak = max(max_low_streak, streak)
                else:
                    streak = 0

            sustained_low = (self.phase == "fit" and max_low_streak >= self.sustained_window_samples)
            summary_row = {
                "sample_count": len(samples),
                "missed_samples": missed,
                "sample_coverage_ratio": coverage_ratio,
                "expired_gaps": expired_gaps,
                "max_consecutive_low_samples": max_low_streak,
                "mean_sm_pct": round(sum(sm_vals) / len(sm_vals), 3),
                "min_sm_pct": min(sm_vals),
                "max_sm_pct": max(sm_vals),
                "mean_mem_pct": round(sum(mem_vals) / len(mem_vals), 3) if mem_vals else None,
                "peak_vram_used_mib": max(vram_vals) if vram_vals else None,
                "vram_total_mib": max(totals) if totals else None,
                "mean_sec_per_step": round(sum(step_vals) / len(step_vals), 6) if step_vals else None,
                "sustained_low_sm": sustained_low,
            }
            per_device[uuid] = summary_row
            if sustained_low:
                warnings.append({
                    "code": "sustained_low_sm_utilization",
                    "device_uuid": uuid,
                    "attempt_id": self.attempt_id,
                    "phase": self.phase,
                    "consecutive_low_samples": max_low_streak,
                    "threshold_sm_pct": self.low_sm_threshold_pct,
                    "mean_sm_pct": summary_row["mean_sm_pct"],
                    "peak_vram_used_mib": summary_row["peak_vram_used_mib"],
                    "vram_total_mib": summary_row["vram_total_mib"],
                    "kill_issued": False,
                    "action": "advisory_only_inspect_batch_or_data_pipeline",
                })
        return {
            "version": 1,
            "attempt_id": self.attempt_id,
            "phase": self.phase,
            "job_role": self.phase,
            "devices": list(self.devices),
            "expected_cadence_s": self.expected_cadence_s,
            "max_sample_gap_s": self.max_sample_gap_s,
            "poll_ticks": poll_ticks,
            "probe_failures": probe_failures,
            "gpu_hours": accounting["gpu_hours"],
            "device_seconds": accounting["device_seconds"],
            "queue_wait_seconds": accounting["queue_wait_seconds"],
            "accounting_coverage": accounting["coverage"],
            "per_device": per_device,
            "underutilization_warnings": warnings,
            "kill_issued": False,
        }


__all__ = [
    "AttemptGpuTelemetryCollector",
    "integrate_device_reservations",
    "nvidia_smi_gpu_sampler",
]
