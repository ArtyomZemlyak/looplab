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
import json
import os
import subprocess
import threading
from copy import deepcopy
from typing import Callable

from looplab.core.hardware import query_nvidia_smi
from looplab.core.node_evidence import open_untrusted_append, open_untrusted_regular


def attempt_telemetry_path(receipt):
    return receipt.with_suffix(f".telemetry.{_JSONL_EXTENSION}")


_JSONL_EXTENSION = "jsonl"


def _finite_number(value) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _valid_pct(value) -> float | None:
    number = _finite_number(value)
    return number if number is not None and 0 <= number <= 100 else None


def _valid_nonneg(value) -> float | None:
    number = _finite_number(value)
    return number if number is not None and number >= 0 else None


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
        acquired = _finite_number(row.get("acquired_at"))
        released = _finite_number(row.get("released_at"))
        queued = _finite_number(row.get("queued_at", acquired))
        if (not isinstance(devices, list)
                or any(not isinstance(d, str) or not d.strip() for d in devices)
                or any(value is None for value in (acquired, released, queued))
                or released < acquired or acquired < queued):
            raise ValueError("invalid device reservation interval or timestamps")
        unique_devices = len(set(devices))
        total_device_seconds += (float(released) - float(acquired)) * unique_devices
        total_queue_wait += float(acquired) - float(queued)
        if not math.isfinite(total_device_seconds) or not math.isfinite(total_queue_wait):
            raise ValueError("device reservation accounting overflow")
    return {
        "gpu_hours": total_device_seconds / 3600.0,
        "device_seconds": total_device_seconds,
        "queue_wait_seconds": total_queue_wait,
        "coverage": "device_reservation_integral",
    }


def nvidia_smi_gpu_sampler(devices: list[str], *, timeout_s: float = 2.0) -> dict[str, dict] | None:
    """Query read-only per-UUID utilization via ``core.hardware.query_nvidia_smi``.

    Strictly respects ``CUDA_VISIBLE_DEVICES=""`` (returns ``{}`` immediately without touching
    any GPU binary or driver when host environment disables GPU visibility).
    """
    if not devices:
        return {}
    if os.environ.get("CUDA_VISIBLE_DEVICES") == "":
        return {}
    try:
        rows = query_nvidia_smi(
            "uuid,utilization.gpu,utilization.memory,memory.used,memory.total",
            timeout=max(0.2, float(timeout_s)),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if rows is None:
        return None
    wanted = set(devices)
    out: dict[str, dict] = {}
    for parts in rows:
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


def tail_bytes(path, limit: int) -> bytes:
    """Read only a fixed-size suffix, even for long-running streams."""
    try:
        with open_untrusted_regular(path) as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - limit))
            return stream.read(limit)
    except OSError:
        return b""


def append_telemetry(path, row: dict) -> None:
    """Append one compact advisory observation without rewriting prior evidence."""
    try:
        with open_untrusted_append(path) as stream:
            stream.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")
    except OSError:
        # A telemetry sink becoming unavailable is advisory.
        return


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
        self._stats = {uuid: {
            "count": 0, "last": None, "streak": 0, "max_streak": 0, "gaps": 0,
            "sums": {}, "counts": {}, "peaks": {}, "min_sm": None,
        } for uuid in self.devices}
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

    def poll_once(self, sampler: Callable[[list[str]], dict[str, dict] | None], *, timestamp: float) -> dict:
        """Collect one sample tick from ``sampler(devices)``; probe failures count as misses, never 0%."""
        ts = _finite_number(timestamp)
        try:
            reading = sampler(list(self.devices)) if ts is not None else None
        except Exception:  # noqa: BLE001 — telemetry never aborts a fit
            reading = None
        with self._lock:
            self._poll_ticks += 1
            if not isinstance(reading, dict):
                self._probe_failures += 1
                reading = {}
            observed = {}
            for uuid, stats in self._stats.items():
                item = reading.get(uuid)
                sm = _valid_pct(item.get("sm_pct")) if isinstance(item, dict) else None
                if sm is None:
                    stats.update(last=None, streak=0)
                    continue
                prev = stats["last"]
                if prev is not None and (ts < prev or ts - prev > self.max_sample_gap_s):
                    stats["gaps"] += 1
                    stats["streak"] = 0
                stats["last"] = ts
                stats["count"] += 1
                stats["streak"] = stats["streak"] + 1 if sm < self.low_sm_threshold_pct else 0
                stats["max_streak"] = max(stats["max_streak"], stats["streak"])
                stats["min_sm"] = sm if stats["min_sm"] is None else min(sm, stats["min_sm"])
                sample_row = {
                    "timestamp": ts,
                    "sm_pct": sm,
                    "mem_pct": _valid_pct(item.get("mem_pct")),
                    "vram_used_mib": _valid_nonneg(item.get("vram_used_mib")),
                    "vram_total_mib": _valid_nonneg(item.get("vram_total_mib")),
                    "sec_per_step": _valid_nonneg(item.get("sec_per_step")),
                }
                for field, value in sample_row.items():
                    if field == "timestamp" or value is None:
                        continue
                    stats["sums"][field] = stats["sums"].get(field, 0) + value
                    stats["counts"][field] = stats["counts"].get(field, 0) + 1
                    stats["peaks"][field] = max(stats["peaks"].get(field, value), value)
                observed[uuid] = sample_row
            return {"timestamp": ts, "devices": observed}

    def summarize(self) -> dict:
        """Produce compact per-UUID telemetry summary, reservation GPU-hours and non-lethal warnings."""
        with self._lock:
            reservations_snapshot = list(self._reservations)
            poll_ticks = self._poll_ticks
            probe_failures = self._probe_failures
            stats_snapshot = deepcopy(self._stats)

        accounting = integrate_device_reservations(reservations_snapshot if reservations_snapshot else None)
        per_device = {}
        warnings = []
        for uuid, stats in stats_snapshot.items():
            def mean(field, places=3):
                count = stats["counts"].get(field, 0)
                if not count:
                    return None
                value = stats["sums"][field] / count
                return round(value, places) if math.isfinite(value) else None

            count = stats["count"]
            max_low_streak = stats["max_streak"]
            sustained_low = self.phase == "fit" and max_low_streak >= self.sustained_window_samples
            summary_row = {
                "sample_count": count,
                "missed_samples": poll_ticks - count,
                "sample_coverage_ratio": round(count / poll_ticks, 4) if poll_ticks else 0.0,
                "expired_gaps": stats["gaps"],
                "max_consecutive_low_samples": max_low_streak,
                "mean_sm_pct": mean("sm_pct"),
                "min_sm_pct": stats["min_sm"],
                "max_sm_pct": stats["peaks"].get("sm_pct"),
                "mean_mem_pct": mean("mem_pct"),
                "peak_vram_used_mib": stats["peaks"].get("vram_used_mib"),
                "vram_total_mib": stats["peaks"].get("vram_total_mib"),
                "mean_sec_per_step": mean("sec_per_step", 6),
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
