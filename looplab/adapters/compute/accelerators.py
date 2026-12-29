"""Discover compute inventory and bind leased accelerators to a child process."""

from __future__ import annotations

import csv
import json
from math import ceil
import os
from pathlib import Path
import subprocess
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

import psutil

from looplab.protocol.dto import JSONMap, PoolRef, ResourceSpec


class AcceleratorVendor(StrEnum):
    CPU = "CPU"
    NVIDIA_GPU = "NVIDIA_GPU"
    AMD_ROCM = "AMD_ROCM"
    GOOGLE_TPU = "GOOGLE_TPU"


RESERVED_ACCELERATOR_FLAGS = frozenset({
    "--gpu-indices", "--cuda-visible-devices", "--hip-visible-devices", "--tpu-visible-chips",
})


def normalize_vendor(vendor: str | None) -> AcceleratorVendor | None:
    if vendor is None:
        return None
    name = vendor.upper().replace("-", "_")
    aliases = {"NVIDIA": AcceleratorVendor.NVIDIA_GPU, "CUDA": AcceleratorVendor.NVIDIA_GPU,
               "AMD": AcceleratorVendor.AMD_ROCM, "ROCM": AcceleratorVendor.AMD_ROCM,
               "TPU": AcceleratorVendor.GOOGLE_TPU}
    return aliases[name] if name in aliases else AcceleratorVendor(name)


@dataclass(frozen=True, slots=True)
class AcceleratorDevice:
    resource_id: str
    vendor: AcceleratorVendor
    model: str
    binding_id: str
    memory_mib: int = 0
    node: str = "local"
    group: str = "local"
    tpu_slice: str | None = None
    slurm_partition: str | None = None
    externally_busy: bool = False
    external_pids: tuple[int, ...] = ()
    gpu_index: int | None = None

    @property
    def spec(self) -> ResourceSpec:
        return ResourceSpec(
            cpu_cores=0, accelerator_vendor=self.vendor, accelerator_model=self.model,
            accelerator_count=1, accelerator_memory_mib=self.memory_mib,
            tpu_slice=self.tpu_slice, slurm_partition=self.slurm_partition, exclusive=True,
        )


def _cgroup_paths() -> tuple[Path, ...]:
    candidates: list[Path] = []
    with suppress(OSError):
        for line in Path("/proc/self/cgroup").read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3 and parts[2].startswith("/"):
                rel = parts[2].lstrip("/")
                base = Path("/sys/fs/cgroup")
                candidates.append(base / rel if rel else base)
    candidates.append(Path("/sys/fs/cgroup"))
    seen: set[Path] = set()
    ordered: list[Path] = []
    for path in candidates:
        if path not in seen:
            seen.add(path)
            ordered.append(path)
    return tuple(ordered)


def _cgroup_cpu_limit() -> int | None:
    limits: list[int] = []
    for root in _cgroup_paths():
        with suppress(OSError, ValueError):
            cpu_max = (root / "cpu.max").read_text(encoding="utf-8").strip().split()
            if len(cpu_max) == 2 and cpu_max[0] != "max":
                quota, period = int(cpu_max[0]), int(cpu_max[1])
                if quota > 0 and period > 0:
                    limits.append(max(1, ceil(quota / period)))
    v1_root = Path("/sys/fs/cgroup/cpu")
    with suppress(OSError, ValueError):
        quota = int((v1_root / "cpu.cfs_quota_us").read_text(encoding="utf-8").strip())
        period = int((v1_root / "cpu.cfs_period_us").read_text(encoding="utf-8").strip())
        if quota > 0 and period > 0:
            limits.append(max(1, ceil(quota / period)))
    return min(limits) if limits else None


def _cgroup_ram_mib() -> int | None:
    limits: list[int] = []
    for root in _cgroup_paths():
        with suppress(OSError, ValueError):
            raw = (root / "memory.max").read_text(encoding="utf-8").strip()
            if raw and raw != "max":
                val = int(raw)
                if 0 < val < 2**60:
                    limits.append(max(1, val // 2**20))
    with suppress(OSError, ValueError):
        raw_v1 = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes").read_text(encoding="utf-8").strip()
        if raw_v1:
            val_v1 = int(raw_v1)
            if 0 < val_v1 < 2**60:
                limits.append(max(1, val_v1 // 2**20))
    return min(limits) if limits else None


@dataclass(frozen=True, slots=True)
class CPUProvider:
    core_count: int | None = None
    ram_mib: int | None = None
    node: str = "local"
    slurm_partition: str | None = None

    def resources(self) -> tuple[JSONMap, ...]:
        if self.core_count is not None:
            cores: tuple[int, ...] = tuple(range(self.core_count))
        else:
            own = psutil.Process()
            affinity = tuple(own.cpu_affinity()) if hasattr(own, "cpu_affinity") else (
                tuple(range(os.cpu_count() or 1))
            )
            quota = _cgroup_cpu_limit()
            cores = affinity[:quota] if quota is not None and quota < len(affinity) else affinity
        host_ram = psutil.virtual_memory().total // 2**20
        cgroup_ram = _cgroup_ram_mib()
        effective_ram = min(host_ram, cgroup_ram) if cgroup_ram is not None else host_ram
        ram = self.ram_mib if self.ram_mib is not None else effective_ram
        return tuple({"id": f"cpu:{self.node}:{index}", "kind": "cpu", "vendor": AcceleratorVendor.CPU,
                      "node": self.node, "ram_mib": ram, "slurm_partition": self.slurm_partition}
                     for index in cores)


class DeviceProvider(Protocol):
    def devices(self) -> tuple[AcceleratorDevice, ...]: ...


class InventoryProvider(Protocol):
    def resources(self, pool: PoolRef) -> tuple[JSONMap, ...]: ...


def _query(argv: Sequence[str], *, missing: str | None = "") -> str | None:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        return missing
    return result.stdout


class NvidiaGPUProvider:
    def devices(self) -> tuple[AcceleratorDevice, ...]:
        mask = os.environ.get("CUDA_VISIBLE_DEVICES")
        container_mask = os.environ.get("NVIDIA_VISIBLE_DEVICES")
        # A stale container launcher setting can survive after devices are mounted.
        if container_mask == "void" and mask != "":
            container_mask = None
        if mask == "" or container_mask in {"", "none", "void"}:
            return ()
        output = _query(("nvidia-smi", "--query-gpu=index,uuid,name,memory.total",
                         "--format=csv,noheader,nounits"))
        if not output:
            return ()
        occupied = _query(("nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader"),
                          missing=None)
        if occupied is None:
            return ()  # Absence of occupancy evidence is not evidence of availability.
        busy: dict[str, set[int]] = {}
        for fields in csv.reader(occupied.splitlines(), skipinitialspace=True):
            if not fields:
                continue
            if len(fields) not in (1, 2) or not fields[0].strip().startswith(("GPU-", "MIG-")):
                return ()
            pids = busy.setdefault(fields[0].strip(), set())
            if len(fields) == 2:
                if not fields[1].strip().isdigit():
                    return ()
                pids.add(int(fields[1]))
        all_rows: list[tuple[str, str, str, int]] = []
        for row in csv.reader(output.splitlines(), skipinitialspace=True):
            if len(row) != 4:
                continue
            index, uid, model, memory = (field.strip() for field in row)
            if not uid.startswith("GPU-") or not memory.isdigit():
                continue
            all_rows.append((index, uid, model, int(memory)))

        def _parse_ordered_mask(raw: str | None) -> list[str] | None:
            if raw is None or raw == "all":
                return None
            tokens: list[str] = []
            for item in raw.split(","):
                tok = item.strip()
                if not tok or tok.startswith("-"):
                    break  # CUDA stops parsing at the first negative/invalid token (e.g. '0,-1,3' -> ['0'])
                tokens.append(tok)
            return tokens

        c_mask = _parse_ordered_mask(container_mask)
        cuda_mask = _parse_ordered_mask(mask)

        # In container runtimes (nvidia-container-toolkit), nvidia-smi already sees only the
        # mounted subset remapped to 0..K-1 while NVIDIA_VISIBLE_DEVICES retains host indices.
        # Only apply c_mask when its tokens match the visible nvidia-smi rows (UUIDs or unremapped host view).
        selected = all_rows
        if c_mask is not None:
            known_keys = {key for r in selected for key in (r[0], r[1])}
            if not (all(tok.isascii() and tok.isdecimal() for tok in c_mask)
                    and any(tok not in known_keys for tok in c_mask)):
                by_host_key = {idx: r for pos, r in enumerate(selected) for idx in (str(pos), r[0], r[1])}
                next_sel: list[tuple[str, str, str, int]] = []
                seen_uids: set[str] = set()
                for tok in c_mask:
                    r = by_host_key.get(tok)
                    if r is None:
                        break
                    if r[1] not in seen_uids:
                        next_sel.append(r)
                        seen_uids.add(r[1])
                selected = next_sel

        if cuda_mask is not None:
            # CUDA_VISIBLE_DEVICES indexes into the currently visible ordinal list (0..len-1) or by UUID.
            by_visible_key: dict[str, tuple[str, str, str, int]] = {}
            for pos, r in enumerate(selected):
                by_visible_key[r[1]] = r
                by_visible_key[str(pos)] = r
            next_sel = []
            seen_uids = set()
            for tok in cuda_mask:
                r = by_visible_key.get(tok)
                if r is None:
                    break  # CUDA stops at the first unknown token
                if r[1] not in seen_uids:
                    next_sel.append(r)
                    seen_uids.add(r[1])
            selected = next_sel

        devices = [
            AcceleratorDevice(f"nvidia:{uid}", AcceleratorVendor.NVIDIA_GPU, model, uid, memory,
                              gpu_index=int(_index) if _index.isdecimal() else None,
                              externally_busy=uid in busy, external_pids=tuple(sorted(busy.get(uid, ()))))
            for _index, uid, model, memory in selected
        ]
        return tuple(devices)


class AMDRocmProvider:
    def devices(self) -> tuple[AcceleratorDevice, ...]:
        output = _query(("rocm-smi", "--showuniqueid", "--showproductname",
                         "--showmeminfo", "vram", "--json"))
        if not output:
            return ()
        try:
            data = json.loads(output)
        except ValueError:
            return ()
        if not isinstance(data, dict):
            return ()
        devices = []
        for card, fields in sorted(data.items()):
            if not card.startswith("card") or not card[4:].isdigit() or not isinstance(fields, dict):
                continue
            uid = fields.get("Unique ID")
            if not isinstance(uid, str) or not uid:
                continue
            raw_memory = str(fields.get("VRAM Total Memory (B)", "0"))
            memory = int(raw_memory) // 2**20 if raw_memory.isdecimal() else 0
            model = fields.get("Card Series") or fields.get("Card Model") or "ROCm"
            devices.append(AcceleratorDevice(f"rocm:{uid}", AcceleratorVendor.AMD_ROCM,
                                             model, card[4:], memory))
        return tuple(devices)


@dataclass(frozen=True, slots=True)
class GoogleTPUProvider:
    """Describe a provisioned TPU slice using its runtime's chip identifiers."""

    model: str
    slice_id: str
    coordinates: tuple[str, ...]
    memory_mib: int = 0
    node: str = "local"

    def devices(self) -> tuple[AcceleratorDevice, ...]:
        return tuple(AcceleratorDevice(f"tpu:{self.slice_id}:{coordinate}",
                                       AcceleratorVendor.GOOGLE_TPU, self.model, coordinate,
                                       self.memory_mib, self.node, self.slice_id, self.slice_id)
                     for coordinate in self.coordinates)


class LocalInventoryProvider:
    def __init__(
        self, cpu: CPUProvider | None = None, accelerators: Sequence[DeviceProvider] | None = None,
    ) -> None:
        self.cpu = cpu if cpu is not None else CPUProvider()
        self.accelerators = tuple(accelerators) if accelerators is not None else (
            NvidiaGPUProvider(), AMDRocmProvider(),
        )

    def resources(self, pool: PoolRef) -> tuple[JSONMap, ...]:
        del pool
        return (*self.cpu.resources(), *(
            {"id": device.resource_id, "kind": "accelerator", "vendor": device.vendor,
             "model": device.model, "binding_id": device.binding_id, "memory_mib": device.memory_mib,
             "node": device.node, "group": device.group, "tpu_slice": device.tpu_slice,
             "slurm_partition": device.slurm_partition, "externally_busy": device.externally_busy,
             "external_pids": device.external_pids, "gpu_index": device.gpu_index}
            for provider in self.accelerators for device in provider.devices()
        ))


class SimulatedAcceleratorProvider(LocalInventoryProvider):
    """Provide deterministic inventories without any vendor tools or hardware."""

    def __init__(
        self, vendor: AcceleratorVendor | str = AcceleratorVendor.NVIDIA_GPU, count: int = 4,
        *, model: str | None = None, memory_mib: int | None = None,
        group_sizes: Sequence[int] | None = None, cpu_cores: int = 16, ram_mib: int = 65536,
        tpu_slice: str = "slice-0", slurm_partition: str | None = None,
        cpu_only_bindings: bool = False,
    ) -> None:
        vendor = normalize_vendor(vendor)
        if vendor is None or count < 0:
            raise ValueError("A simulator requires a vendor and a nonnegative device count")
        defaults = {
            AcceleratorVendor.NVIDIA_GPU: ("SIM-GPU-80G", 80 * 1024, "nvidia"),
            AcceleratorVendor.AMD_ROCM: ("MI300X", 192 * 1024, "rocm"),
            AcceleratorVendor.GOOGLE_TPU: ("v5e", 16 * 1024, "tpu"),
            AcceleratorVendor.CPU: ("CPU", 0, "cpu"),
        }
        default_model, default_memory, prefix = defaults[vendor]
        if vendor == AcceleratorVendor.CPU:
            count = 0
        groups = tuple(group_sizes) if group_sizes is not None else ((count,) if count else ())
        if any(size < 1 for size in groups) or sum(groups) != count:
            raise ValueError("Group sizes must partition the simulated devices")
        devices = []
        for group, size in enumerate(groups):
            for _ in range(size):
                index = len(devices)
                is_tpu = vendor == AcceleratorVendor.GOOGLE_TPU
                devices.append(AcceleratorDevice(
                    f"{prefix}:sim-{index:04d}", vendor, model or default_model,
                    "" if cpu_only_bindings else str(index),
                    default_memory if memory_mib is None else memory_mib, group=f"group-{group}",
                    gpu_index=index if vendor == AcceleratorVendor.NVIDIA_GPU else None,
                    tpu_slice=tpu_slice if is_tpu else None, slurm_partition=slurm_partition,
                ))
        self._devices = tuple(devices)
        super().__init__(CPUProvider(cpu_cores, ram_mib, slurm_partition=slurm_partition), (self,))

    def devices(self) -> tuple[AcceleratorDevice, ...]:
        return self._devices


def accelerator_environment(
    devices: Sequence[Mapping[str, object]], base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build child visibility from leases without modifying the parent environment."""
    env = dict(os.environ if base is None else base)
    by_vendor = {vendor: [] for vendor in AcceleratorVendor if vendor != AcceleratorVendor.CPU}
    for device in devices:
        vendor = normalize_vendor(str(device["vendor"]))
        binding = str(device.get("binding_id", ""))
        if binding:
            by_vendor[vendor].append(binding)
    nvidia = ",".join(by_vendor[AcceleratorVendor.NVIDIA_GPU])
    rocm = ",".join(by_vendor[AcceleratorVendor.AMD_ROCM])
    env.update(CUDA_VISIBLE_DEVICES=nvidia, NVIDIA_VISIBLE_DEVICES=nvidia or "void",
               ROCR_VISIBLE_DEVICES=rocm, HIP_VISIBLE_DEVICES="",
               TPU_VISIBLE_CHIPS=",".join(by_vendor[AcceleratorVendor.GOOGLE_TPU]))
    env.pop("GPU_DEVICE_ORDINAL", None)
    if rocm:
        # ROCr establishes the device set before HIP enumerates it.
        env.pop("HIP_VISIBLE_DEVICES")
        env.pop("CUDA_VISIBLE_DEVICES")
    return env


class GPUTelemetry:
    """On-demand sampling with one bounded background refresh and no polling daemon."""

    def __init__(self, *, ttl_s=30.0, clock=None, sampler=None, wait_s=0.30) -> None:
        from math import isfinite
        from threading import Event, Lock
        from time import monotonic

        if not isfinite(ttl_s) or ttl_s <= 0:
            raise ValueError("Telemetry TTL must be positive")
        self.ttl_s = float(ttl_s)
        if not isfinite(wait_s) or not 0 <= wait_s <= 0.30:
            raise ValueError("Telemetry wait must be between zero and 300 milliseconds")
        self.wait_s = wait_s
        self.clock = clock or monotonic
        self.sampler = sampler or self._read
        self._finished = Event()
        self._finished.set()
        self._last_success = None
        self._error = None
        self._reserved = set()
        self._unknown_occupancy = False
        self._lock = Lock()
        self._samples = {}
        self._idle_since = {}
        self._refreshing = False
        self._last_attempt = None

    @staticmethod
    def _read() -> list[dict]:
        from math import isfinite

        devices = {device.binding_id: device for device in NvidiaGPUProvider().devices()}
        if not devices:
            return []
        raw = _query((
            "nvidia-smi",
            "--query-gpu=uuid,utilization.gpu,utilization.memory,memory.used,memory.total,power.draw,temperature.gpu",
            "--format=csv,noheader,nounits",
        ), missing=None)
        if raw is None:
            raise OSError("GPU telemetry unavailable")
        result = []
        for fields in csv.reader(raw.splitlines(), skipinitialspace=True):
            if len(fields) not in (6, 7):
                continue
            uid = fields[0].strip()
            device = devices.get(uid)
            if device is None:
                continue
            try:
                sm, mem, used, total = map(float, fields[1:5])
                raw_power = fields[5].strip()
                power = None if raw_power in {"[N/A]", "N/A", "[Not Supported]", ""} else float(raw_power)
                temp: float | None = None
                if len(fields) >= 7:
                    raw_temp = fields[6].strip()
                    if raw_temp not in {"[N/A]", "N/A", "[Not Supported]", ""}:
                        temp = float(raw_temp)
            except ValueError:
                continue
            if (not all(map(isfinite, (sm, mem, used, total)))
                or not 0 <= sm <= 100 or not 0 <= mem <= 100
                or not 0 <= used <= total or total <= 0
                or power is not None and (not isfinite(power) or power < 0)
                or temp is not None and not isfinite(temp)):
                continue
            entry: dict[str, object] = {
                "id": device.resource_id, "uuid": uid,
                "sm_util_pct": sm, "util_gpu_pct": sm,
                "mem_util_pct": mem, "util_mem_pct": mem,
                "vram_used_mib": used, "mem_used_mib": used,
                "vram_total_mib": total, "mem_total_mib": total,
                "power_w": power,
                "free": not device.externally_busy,
                "externally_busy": bool(device.externally_busy),
            }
            if temp is not None:
                entry["temperature_c"] = temp
            model_val = getattr(device, "model", None)
            if model_val:
                entry["model"] = str(model_val)
            idx_val = getattr(device, "gpu_index", None)
            if type(idx_val) is int:
                entry["gpu_index"] = idx_val
            ext_pids = getattr(device, "external_pids", None)
            if isinstance(ext_pids, (list, tuple)):
                entry["external_pids"] = [int(p) for p in ext_pids]
            result.append(entry)
        if devices and not result:
            raise OSError("No valid GPU telemetry rows")
        return result

    def record(self, samples, *, sampled_at=None, reserved=()) -> None:
        """Record a complete successful sample. Missing devices break idle continuity."""
        from math import isfinite

        now = self.clock() if sampled_at is None else sampled_at
        if not isfinite(now):
            raise ValueError("Invalid telemetry timestamp")
        reserved = set(reserved)
        with self._lock:
            next_samples, idle = {}, {}
            for source in samples:
                row = dict(source)
                key = row["id"]
                if not isinstance(key, str) or not key or key in next_samples:
                    raise ValueError("Invalid telemetry device ID")
                required = ("sm_util_pct", "mem_util_pct", "vram_used_mib", "vram_total_mib")
                if any(type(row.get(k)) not in (int, float) or not isfinite(row[k]) for k in required):
                    raise ValueError("Incomplete telemetry sample")
                if (not 0 <= row["sm_util_pct"] <= 100 or not 0 <= row["mem_util_pct"] <= 100
                    or not 0 <= row["vram_used_mib"] <= row["vram_total_mib"]
                    or row["vram_total_mib"] <= 0):
                    raise ValueError("Invalid telemetry sample")
                power = row.get("power_w")
                if power is not None and (
                    type(power) not in (int, float) or not isfinite(power) or power < 0
                ):
                    raise ValueError("Invalid power reading")
                row["power_w"] = power
                row["free"] = (
                    row.get("free") is True and key not in reserved and key not in self._reserved
                    and not self._unknown_occupancy
                )
                previous = self._samples.get(key)
                if row["free"] and row["sm_util_pct"] == 0:
                    continuous = previous and 0 <= now - previous["sampled_at"] <= self.ttl_s
                    idle[key] = self._idle_since.get(key, now) if continuous else now
                row["sampled_at"] = now
                next_samples[key] = row
            self._samples, self._idle_since = next_samples, idle
            self._last_success = now
            self._error = None

    def _refresh(self) -> None:
        try:
            self.record(self.sampler())
        except Exception as error:  # noqa: BLE001 — Driver failures must clear stale availability.
            with self._lock:
                self._idle_since.clear()
                self._samples.clear()
                self._last_success = None
                self._error = type(error).__name__
        finally:
            with self._lock:
                self._refreshing = False
                self._finished.set()

    def snapshot(
        self, *, refresh: bool = True, reserved=(), occupied=(), unknown_occupancy: bool = False,
    ) -> dict[str, object]:
        from threading import Thread

        now = self.clock()
        unavailable = set(reserved) | set(occupied)
        launch = False
        with self._lock:
            self._reserved = unavailable
            self._unknown_occupancy = bool(unknown_occupancy)
            if unknown_occupancy:
                self._idle_since.clear()
            for identity in unavailable:
                self._idle_since.pop(identity, None)
            stale = self._last_success is None or not 0 <= now - self._last_success <= self.ttl_s
            due = self._last_attempt is None or now - self._last_attempt >= min(2.0, self.ttl_s / 2)
            if refresh and not self._refreshing and due:
                self._refreshing = True
                self._last_attempt = now
                self._finished.clear()
                launch = True
            wait = refresh and stale and self._refreshing
        if launch:
            try:
                Thread(target=self._refresh, name="looplab-gpu-sample", daemon=True).start()
            except RuntimeError:
                with self._lock:
                    self._refreshing = False
                    self._finished.set()
                    self._idle_since.clear()
                    self._error = "ThreadUnavailable"
        if wait:
            self._finished.wait(self.wait_s)
        now = self.clock()
        with self._lock:
            rows = []
            for key, sample in sorted(self._samples.items()):
                row = dict(sample)
                age = now - row["sampled_at"]
                expired = age < 0 or age > self.ttl_s
                row["age_s"] = max(0, age)
                row["status"] = "UNKNOWN" if expired else "OK"
                if expired or key in unavailable or unknown_occupancy:
                    row["free"] = False
                    self._idle_since.pop(key, None)
                row["free_idle_s"] = (
                    max(0, row["sampled_at"] - self._idle_since[key])
                    if key in self._idle_since and row["free"] else 0
                )
                rows.append(row)
            recent = self._last_success is not None and 0 <= now - self._last_success <= self.ttl_s
            status = "UNKNOWN"
            if recent:
                status = "OK" if rows else "NO_GPU"
            result = {"status": status, "devices": rows, "ttl_s": self.ttl_s}
            if self._error:
                result["diagnostic"] = self._error
            return result
