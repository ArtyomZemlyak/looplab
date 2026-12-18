"""Bounded accelerator telemetry sampling and efficiency diagnostics."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import subprocess


def profile_gpu(
    *, samples: int = 5, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[str, str]:
    """Sample bounded `nvidia-smi dmon` utilization and per-device VRAM usage."""
    if not 1 <= samples <= 60:
        raise ValueError("GPU profiling sample count must be between 1 and 60")
    dmon = run(
        ["nvidia-smi", "dmon", "-s", "um", "-c", str(samples)],
        text=True, capture_output=True, timeout=samples + 10, check=True,
    ).stdout
    devices = run(
        ["nvidia-smi", "--query-gpu=index,uuid,memory.used,memory.total", "--format=csv,noheader,nounits"],
        text=True, capture_output=True, timeout=10, check=True,
    ).stdout
    return dmon, devices


def parse_gpu_telemetry(dmon_text: str, devices_text: str) -> dict[str, object]:
    """Parse raw `nvidia-smi dmon` and device CSV into structured SM%, mem%, and VRAM metrics."""
    samples: list[dict[str, int]] = []
    for line in dmon_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) >= 3 and all(token.isdigit() for token in parts[:3]):
            samples.append({"gpu": int(parts[0]), "sm_pct": int(parts[1]), "mem_pct": int(parts[2])})
    devices: list[dict[str, object]] = []
    for line in devices_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        cols = [col.strip() for col in stripped.split(",")]
        if len(cols) != 4 or not cols[0].isdigit() or not cols[2].isdigit() or not cols[3].isdigit():
            raise ValueError("Malformed nvidia-smi device query output")
        devices.append({
            "index": int(cols[0]),
            "uuid": cols[1],
            "vram_used_mib": int(cols[2]),
            "vram_total_mib": int(cols[3]),
        })
    if not devices:
        raise ValueError("GPU telemetry requires at least one reported device")
    sm_values = sorted(row["sm_pct"] for row in samples)
    if sm_values:
        mid = len(sm_values) // 2
        median_sm = sm_values[mid] if len(sm_values) % 2 else (sm_values[mid - 1] + sm_values[mid]) / 2.0
        p25_sm = sm_values[max(0, (len(sm_values) - 1) // 4)]
    else:
        median_sm = 0.0
        p25_sm = 0
    return {
        "samples": samples,
        "devices": devices,
        "max_sm_pct": max(sm_values, default=0),
        "median_sm_pct": median_sm,
        "p25_sm_pct": p25_sm,
        "max_mem_pct": max((row["mem_pct"] for row in samples), default=0),
        "max_vram_used_mib": max(int(row["vram_used_mib"]) for row in devices),
        "vram_total_mib": sum(int(row["vram_total_mib"]) for row in devices),
    }


def profile_gpu_json(
    *, samples: int = 5, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, object]:
    """Collect and parse bounded GPU utilization + VRAM telemetry into JSON evidence."""
    dmon, devices = profile_gpu(samples=samples, run=run)
    return parse_gpu_telemetry(dmon, devices)


def assess_gpu_efficiency(
    telemetry: Mapping[str, object], *, min_sm_pct: int = 40, min_vram_ratio: float = 0.15,
) -> dict[str, object]:
    """Separate 'healthy' execution from 'optimal' hardware saturation."""
    max_sm = int(telemetry.get("max_sm_pct", 0))
    samples = telemetry.get("samples", ())
    sm_values = sorted(
        int(row["sm_pct"]) for row in samples if isinstance(row, Mapping) and "sm_pct" in row
    ) if isinstance(samples, (list, tuple)) else []
    if "median_sm_pct" in telemetry:
        median_sm = float(telemetry["median_sm_pct"])
    elif sm_values:
        mid = len(sm_values) // 2
        median_sm = float(sm_values[mid] if len(sm_values) % 2 else (sm_values[mid - 1] + sm_values[mid]) / 2.0)
    else:
        median_sm = float(max_sm)
    low_sm_ratio = (
        sum(1 for val in sm_values if val < min_sm_pct) / len(sm_values)
        if sm_values else (1.0 if median_sm < min_sm_pct else 0.0)
    )
    devices = telemetry.get("devices", ())
    per_device_total = max(
        (int(row["vram_total_mib"]) for row in devices if isinstance(row, Mapping) and row.get("vram_total_mib")),
        default=0,
    )
    max_used = int(telemetry.get("max_vram_used_mib", 0))
    vram_ratio = (max_used / per_device_total) if per_device_total > 0 else 0.0
    warnings: list[str] = []
    if median_sm < min_sm_pct:
        warnings.append(
            f"Low sustained SM saturation (median {median_sm:.1f}% < {min_sm_pct}%, "
            f"peak {max_sm}%, {low_sm_ratio:.0%} samples below threshold): "
            "inspect CPU dataloader, GIL, or sync barriers"
        )
    if per_device_total > 0 and vram_ratio < min_vram_ratio:
        warnings.append(
            f"Underutilized VRAM ({vram_ratio:.1%} < {min_vram_ratio:.1%}): increase micro-batch or sequence packing"
        )
    return {
        "optimal": not warnings,
        "max_sm_pct": max_sm,
        "median_sm_pct": round(median_sm, 2),
        "low_sm_sample_ratio": round(low_sm_ratio, 4),
        "peak_device_vram_ratio": round(vram_ratio, 4),
        "warnings": warnings,
    }
