"""Best-effort hardware / runtime-capability detection for HONEST prompt-building.

A task brief must not claim "CPU only, no GPU" on a GPU box, nor "only numpy/pandas/scikit-learn"
when `auto_install_deps` (deps.py) will pip-install torch/xgboost/etc. on first import. A wrong
brief makes the agent downgrade a neural-net idea (tree_dim/num_layers) into a tree model. This
module supplies the capability sentence those briefs should use — gated so it's only ever emitted
for tasks that actually support it (see `task_runtime_caps`).
"""
from __future__ import annotations

import ctypes
import inspect
import os
import shutil
import subprocess
import sys
import threading
import time

_GPUS_CACHE: "list[dict] | None" = None
# A FAILED inventory probe is not an answer (doc 69 69.23a). `nvidia-smi` present but erroring,
# timing out or printing nothing left `detect_gpus` caching `[]` for the whole process, and every
# prompt built from it said "0 GPUs (CPU only)" on a GPU box — `minionerec-backbones-v10`'s
# Strategist set `eval_parallel=2` "without oversubscribing 192 CPU-only cores" on four H200s, and
# the 4-GPU nodes then ran on one card each. So only a real inventory, or a box with no
# `nvidia-smi` at all, is cached; a failed probe is retried once this long has passed (monotonic),
# and reads as no GPUs until then. The driver's own "No devices were found" (exit 6) is an ANSWER
# too — a GPU-less box with the tooling installed — so it is cached, not re-probed every window
# (critic 2026-09-30), but for `_GPU_NO_DEVICES_TTL_S` rather than for the process: in the long-lived
# `looplab ui` server a device the driver had not enumerated yet at the first probe would otherwise
# read as absent until a restart (critic 2026-09-30). One probe at a time (`_GPU_PROBE_LOCK`):
# concurrent callers after a window expires wait for the one `nvidia-smi` instead of each paying up
# to its 5 s timeout.
_GPUS_FAILED_AT: "float | None" = None
_GPU_PROBE_RETRY_S = 60.0
# When the cached answer is the driver's "no devices" (monotonic), else None; and how long it stands.
_GPUS_NO_DEVICES_AT: "float | None" = None
_GPU_NO_DEVICES_TTL_S = 600.0
_GPU_PROBE_LOCK = threading.Lock()
# `nvidia-smi`'s exit status for "No devices were found": the driver answered, and there are none.
NVIDIA_SMI_NO_DEVICES = 6


def gpu_group_layout(groups, total: int) -> list[tuple[str, int, int]]:
    """Validate GPU partitions and normalize names for environment bindings."""
    if not isinstance(groups, (list, tuple)) or not groups:
        raise ValueError("gpu_groups must be a non-empty sequence")
    layout = []
    names = set()
    for group in groups:
        if not isinstance(group, dict) or set(group) != {"name", "count", "ranks"}:
            raise ValueError("each GPU group needs name, count and ranks")
        name, count, ranks = group["name"], group["count"], group["ranks"]
        if (not isinstance(name, str) or not name or not name.isascii()
                or not name.replace("-", "_").replace("_", "A").isalnum()):
            raise ValueError("invalid GPU group name")
        name = name.replace("-", "_").upper()
        if name in names:
            raise ValueError(f"duplicate GPU group binding: {name}")
        if type(count) is not int or count < 1 or type(ranks) is not int or ranks < 1:
            raise ValueError("GPU group count and ranks must be positive integers")
        names.add(name)
        layout.append((name, count, ranks))
    if sum(count for _, count, _ in layout) != total:
        raise ValueError("GPU group counts must sum to the requested GPU total")
    return layout


def detect_gpus() -> list[dict]:
    """All visible GPUs as [{index, name, mem_total_mib, mem_free_mib}], best-effort via nvidia-smi
    (no torch dependency — torch may be auto-installed later). Empty list when none/undetectable.
    Cached for the process once it is an ANSWER — an inventory, or no `nvidia-smi` on the box; the
    driver's "no devices" for `_GPU_NO_DEVICES_TTL_S`; a probe that failed is retried after
    `_GPU_PROBE_RETRY_S` (see `_GPUS_FAILED_AT`). This is the richer counterpart of `detect_gpu()`
    (which returns only the first GPU's name, kept for back-compat)."""
    global _GPUS_CACHE, _GPUS_FAILED_AT, _GPUS_NO_DEVICES_AT
    if _gpus_answer_stands():
        return _GPUS_CACHE
    with _GPU_PROBE_LOCK:
        # Re-checked under the lock: the caller that waited here behind a probe reads its answer.
        if _gpus_answer_stands():
            return _GPUS_CACHE
        if (_GPUS_FAILED_AT is not None
                and time.monotonic() - _GPUS_FAILED_AT < _GPU_PROBE_RETRY_S):
            return []
        gpus: list[dict] = []
        rows = None
        try:
            from looplab.core.parse import to_int
            rows = query_nvidia_smi("index,name,memory.total,memory.free", no_devices_empty=True)
            for parts in (rows or []):
                if len(parts) >= 4:
                    # A GPU name may itself contain a comma — the CSV split then yields >4 fields
                    # and fixed positions parts[2]/parts[3] read a name fragment / the wrong column.
                    # `index` is the FIRST field and the two memory numbers are the LAST two, so
                    # parse from the ends and rejoin the middle as the name.
                    gpus.append({"index": to_int(parts[0]), "name": ",".join(parts[1:-2]).strip(),
                                 "mem_total_mib": to_int(parts[-2]),
                                 "mem_free_mib": to_int(parts[-1])})
        except (OSError, ValueError, subprocess.SubprocessError):
            gpus, rows = [], None
        # AN ANSWER is cached: an inventory, the driver's "no devices" (`rows == []`), or no
        # tooling at all. Anything else — an error, a timeout, output nothing could parse — is a
        # failed probe, retried after the window.
        if gpus or rows == [] or not shutil.which("nvidia-smi"):
            _GPUS_CACHE = gpus
            _GPUS_FAILED_AT = None
            _GPUS_NO_DEVICES_AT = time.monotonic() if (not gpus and rows == []) else None
        else:
            _GPUS_FAILED_AT = time.monotonic()
        return gpus


def _gpus_answer_stands() -> bool:
    """Does the cached inventory still answer? Always, once it is one, except the driver's
    "no devices", which stands for `_GPU_NO_DEVICES_TTL_S` (see `_GPUS_NO_DEVICES_AT`)."""
    if _GPUS_CACHE is None:
        return False
    return (_GPUS_NO_DEVICES_AT is None
            or time.monotonic() - _GPUS_NO_DEVICES_AT < _GPU_NO_DEVICES_TTL_S)


def gpu_free_mib_uncached() -> "dict[int, int]":
    """Live per-GPU FREE VRAM as ``{index: mib}``, queried fresh on every call (deliberately NOT
    process-cached like ``detect_gpus``). ``detect_gpus`` caches ``mem_free_mib`` for the process
    lifetime — correct for the static identity/count, but WRONG for an admission envelope that must
    reflect memory consumed or freed since the server started. Best-effort: empty dict when nvidia-smi
    is unavailable, so a caller stays count-safe (falls back to the cached value / rejects nothing)."""
    from looplab.core.parse import to_int
    out: "dict[int, int]" = {}
    try:
        for parts in (query_nvidia_smi("index,memory.free") or []):
            if len(parts) >= 2:
                idx, free = to_int(parts[0]), to_int(parts[-1])
                if type(idx) is int and type(free) is int and free >= 0:
                    out[idx] = free
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    return out


class _CudaDriverError(RuntimeError):
    """The CUDA Driver API was absent, incomplete, or returned a non-success code."""


class _CudaUuid(ctypes.Structure):
    _fields_ = [("bytes", ctypes.c_ubyte * 16)]


def _cuda_symbol(library, names: tuple[str, ...], argtypes: list[object]):
    """Bind the first exported ABI-compatible CUDA symbol in ``names``."""
    for name in names:
        try:
            function = getattr(library, name)
        except AttributeError:
            continue
        function.restype = ctypes.c_int
        function.argtypes = argtypes
        return function
    raise _CudaDriverError(f"CUDA driver is missing required symbol {names[0]}")


class _CtypesCudaDriver:
    """Small Python-valued facade over the CUDA Driver API used by inventory discovery.

    The separate facade is intentional: tests can pass a tiny fake with these methods and exercise
    validation/order/identity without loading a real NVIDIA library.
    """

    def __init__(self, library):
        self._init = _cuda_symbol(library, ("cuInit",), [ctypes.c_uint])
        self._driver_version = _cuda_symbol(
            library, ("cuDriverGetVersion",), [ctypes.POINTER(ctypes.c_int)])
        self._device_count = _cuda_symbol(
            library, ("cuDeviceGetCount",), [ctypes.POINTER(ctypes.c_int)])
        self._device_get = _cuda_symbol(
            library, ("cuDeviceGet",), [ctypes.POINTER(ctypes.c_int), ctypes.c_int])
        self._device_name = _cuda_symbol(
            library, ("cuDeviceGetName",), [ctypes.c_char_p, ctypes.c_int, ctypes.c_int])
        self._device_total_mem = _cuda_symbol(
            library, ("cuDeviceTotalMem_v2", "cuDeviceTotalMem"),
            [ctypes.POINTER(ctypes.c_size_t), ctypes.c_int])
        self._device_uuid = _cuda_symbol(
            library, ("cuDeviceGetUuid_v2", "cuDeviceGetUuid"),
            [ctypes.POINTER(_CudaUuid), ctypes.c_int])
        # A rollout receipt binds both CUDA UUID and PCI identity.  Treating PCI as optional would
        # produce two hardware schemas (and make a later driver upgrade change receipt identity), so
        # an incomplete driver surface fails closed before calibration begins.
        self._device_pci_bus_id = _cuda_symbol(
            library, ("cuDeviceGetPCIBusId",),
            [ctypes.c_char_p, ctypes.c_int, ctypes.c_int])

    @classmethod
    def load(cls, *, platform_name: str | None = None):
        platform_name = sys.platform if platform_name is None else platform_name
        if platform_name == "win32":
            library = ctypes.WinDLL("nvcuda.dll")
        elif platform_name.startswith("linux"):
            library = ctypes.CDLL("libcuda.so.1")
        else:
            raise _CudaDriverError(f"unsupported CUDA driver platform: {platform_name}")
        return cls(library)

    @staticmethod
    def _check(result: int, operation: str) -> None:
        if int(result) != 0:
            raise _CudaDriverError(f"{operation} failed with CUDA result {int(result)}")

    def initialize(self) -> None:
        self._check(self._init(0), "cuInit")

    def driver_version(self) -> int:
        value = ctypes.c_int()
        self._check(self._driver_version(ctypes.byref(value)), "cuDriverGetVersion")
        return int(value.value)

    def device_count(self) -> int:
        value = ctypes.c_int()
        self._check(self._device_count(ctypes.byref(value)), "cuDeviceGetCount")
        return int(value.value)

    def device(self, ordinal: int) -> int:
        value = ctypes.c_int()
        self._check(self._device_get(ctypes.byref(value), ordinal), "cuDeviceGet")
        return int(value.value)

    def device_name(self, device: int) -> str:
        value = ctypes.create_string_buffer(256)
        self._check(self._device_name(value, len(value), device), "cuDeviceGetName")
        return value.value.decode("utf-8", errors="strict").strip()

    def device_total_memory(self, device: int) -> int:
        value = ctypes.c_size_t()
        self._check(self._device_total_mem(ctypes.byref(value), device), "cuDeviceTotalMem")
        return int(value.value)

    def device_uuid(self, device: int) -> bytes:
        value = _CudaUuid()
        self._check(self._device_uuid(ctypes.byref(value), device), "cuDeviceGetUuid")
        return bytes(value.bytes)

    def device_pci_bus_id(self, device: int) -> str:
        value = ctypes.create_string_buffer(64)
        self._check(
            self._device_pci_bus_id(value, len(value), device), "cuDeviceGetPCIBusId")
        return value.value.decode("ascii", errors="strict").strip().lower()


def _canonical_cuda_uuid(raw: object) -> str:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 16 or not any(raw):
        raise _CudaDriverError("CUDA device UUID is missing or malformed")
    encoded = bytes(raw).hex()
    return "GPU-" + "-".join((
        encoded[:8], encoded[8:12], encoded[12:16], encoded[16:20], encoded[20:]))


def _nvidia_driver_versions_by_uuid() -> dict[str, str]:
    """Display-driver versions keyed by exact UUID; physical indices are never joined."""
    rows = query_nvidia_smi("uuid,driver_version") or []
    if not isinstance(rows, list):
        return {}
    versions: dict[str, str] = {}
    for parts in rows:
        if not isinstance(parts, list) or len(parts) != 2:
            return {}
        raw_uuid, raw_version = parts
        uuid = raw_uuid.strip().lower() if isinstance(raw_uuid, str) else ""
        version = raw_version.strip() if isinstance(raw_version, str) else ""
        if (not uuid.startswith(("gpu-", "mig-")) or uuid in versions
                or not version or len(version) > 64
                or any(ord(char) < 32 or ord(char) > 126 for char in version)):
            return {}
        versions[uuid] = version
    return versions


def _cuda_driver_inventory(*, api=None, driver_version_query=None) -> list[dict]:
    """Return a calibration-grade, logical-visible inventory or raise on ambiguity."""
    api = _CtypesCudaDriver.load() if api is None else api
    driver_version_query = (
        _nvidia_driver_versions_by_uuid if driver_version_query is None else driver_version_query)
    api.initialize()
    cuda_driver_version = api.driver_version()
    device_count = api.device_count()
    if (type(cuda_driver_version) is not int or cuda_driver_version <= 0
            or type(device_count) is not int or not 0 <= device_count <= 1024):
        raise _CudaDriverError("CUDA driver returned an invalid version or device count")
    if device_count == 0:
        return []

    display_versions = driver_version_query()
    if not isinstance(display_versions, dict) or not display_versions:
        raise _CudaDriverError("display driver version is unavailable by CUDA UUID")

    inventory: list[dict] = []
    seen_uuids: set[str] = set()
    seen_pci: set[str] = set()
    for logical_index in range(device_count):
        device = api.device(logical_index)
        name = api.device_name(device)
        total_bytes = api.device_total_memory(device)
        uuid = _canonical_cuda_uuid(api.device_uuid(device))
        pci_bus_id = api.device_pci_bus_id(device)
        driver_version = display_versions.get(uuid.lower())
        if (type(device) is not int or not name or len(name) > 256
                or type(total_bytes) is not int or total_bytes < 1024 * 1024
                or uuid in seen_uuids or not isinstance(driver_version, str)
                or not driver_version):
            raise _CudaDriverError("CUDA device identity is incomplete or ambiguous")
        if (not isinstance(pci_bus_id, str) or not pci_bus_id or len(pci_bus_id) > 64
                or pci_bus_id in seen_pci):
            raise _CudaDriverError("CUDA PCI identity is missing, malformed, or ambiguous")
        seen_pci.add(pci_bus_id)
        seen_uuids.add(uuid)
        inventory.append({
            "index": logical_index,
            "uuid": uuid,
            "pci_bus_id": pci_bus_id,
            "name": name,
            "mem_total_mib": total_bytes // (1024 * 1024),
            "driver_version": driver_version,
            "cuda_driver_version": cuda_driver_version,
        })
    return inventory


def effective_gpu_inventory(*, _cuda_api=None, _driver_version_query=None) -> list[dict]:
    """Calibration-grade GPUs visible to this process in CUDA logical order.

    CUDA itself applies ``CUDA_VISIBLE_DEVICES`` before ``cuDeviceGetCount/cuDeviceGet``.  This
    function therefore never guesses that a numeric visibility selector is an ``nvidia-smi``
    physical index.  Every row has CUDA-owned UUID plus required PCI identity, and an exact UUID join
    supplies the display-driver version.  Any missing/ambiguous identity
    fails closed.  ``detect_gpus`` remains the cached, best-effort legacy physical inventory.

    Private keyword seams accept a fake CUDA facade/version query for hardware-free unit tests.
    """
    try:
        return _cuda_driver_inventory(
            api=_cuda_api, driver_version_query=_driver_version_query)
    except Exception:  # noqa: BLE001 -- this public capability boundary is deliberately fail-closed
        return []


def query_nvidia_smi(fields: str, *, timeout: float = 5.0, nounits: bool = True,
                     no_devices_empty: bool = False):
    """Run `nvidia-smi --query-gpu=<fields>` and return the comma-split, stripped rows, or None
    when there is no usable GPU signal (no binary / non-zero exit / empty output). The ONE
    launcher+CSV-splitter shared by the inventory here, the name probe below, and the live
    monitor in serve/routers/misc — callers keep their own field lists, timeouts, row shapes
    and exception posture (this raises subprocess/OS errors; callers catch per their contract).

    `no_devices_empty` answers the driver's "No devices were found" (`NVIDIA_SMI_NO_DEVICES`) with
    `[]` rather than None — an answer, not a missing signal — for the inventory, which caches an
    answer and retries a failure. Off for every other caller, whose None contract is unchanged."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    fmt = "csv,noheader,nounits" if nounits else "csv,noheader"
    out = subprocess.run([exe, f"--query-gpu={fields}", f"--format={fmt}"],
                         capture_output=True, text=True, timeout=timeout)
    if no_devices_empty and out.returncode == NVIDIA_SMI_NO_DEVICES:
        return []
    if out.returncode != 0 or not (out.stdout or "").strip():
        return None
    return [[c.strip() for c in line.split(",")] for line in out.stdout.strip().splitlines()]


def gpu_compute_pids(*, timeout: float = 30.0) -> "set[int] | None":
    """Pids holding a GPU compute context (`nvidia-smi --query-compute-apps=pid`), or None when the
    driver cannot be asked. Separate from `query_nvidia_smi` on purpose: there an EMPTY answer means
    "no GPU signal", here it means "no process is on a GPU" — the question the abandoned-lease check
    (`engine/resources.py::abandoned_gpu_host_lease_holder`) must never read as the other."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-compute-apps=pid", "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return {int(tok) for tok in (out.stdout or "").split() if tok.strip().isdecimal()}


# Where this process's CPU BANDWIDTH QUOTA is read from. Module attributes rather than default
# arguments, so a test can point the whole chain — `usable_cpu_count` and the sandbox launch that
# reads it — at a fake cgroup tree.
CGROUP_ROOT = "/sys/fs/cgroup"
PROC_SELF_CGROUP = "/proc/self/cgroup"
# Where a cgroup v1 box mounts the cpu controller when `/proc/self/cgroup` does not name it: the
# joined controller list is the directory, and `cpu` is the conventional alias of it.
_V1_CPU_DIRS = ("cpu", "cpu,cpuacct", "cpuacct,cpu")


def _read_pseudo_file(path: str) -> "str | None":
    """A small cgroup/proc pseudo-file as text, or None when it cannot be read (absent, no
    permission, not ASCII) — which the quota reader treats exactly like a file that says nothing."""
    try:
        with open(path, encoding="ascii") as fh:
            return fh.read(65536)
    except (OSError, ValueError):      # UnicodeDecodeError is a ValueError
        return None


def _cgroup_levels(base: str, rel: str) -> list[str]:
    """`base/<rel>`, then every ancestor of it up to `base` itself, innermost first.

    A process is throttled by the quota of EVERY cgroup on its path, not only its own (a pod-level
    limit sits on the pod's cgroup, a container's on the leaf), so the reader takes the tightest of
    them. Inside a container with its own cgroup namespace `rel` is `/` and `base` alone IS the
    container's cgroup. A path that climbs out of the mount (`..`: a cgroup outside this namespace)
    names nothing below `base`, which is then the only level read.
    """
    parts = [p for p in rel.strip().split("/") if p and p != "."]
    if ".." in parts:
        parts = []
    return [os.path.join(base, *parts[:n]) for n in range(len(parts), -1, -1)]


def _ceil_div(quota: int, period: int) -> int:
    return -(-quota // period)


def _v2_cpu_max_cpus(text: str) -> "int | None":
    """cgroup v2 `cpu.max` (`<quota> <period>`, quota `max` = no limit) as whole CPUs rounded UP,
    None for no limit. Anything else raises ValueError."""
    fields = text.split()
    if len(fields) != 2 or int(fields[1]) <= 0:
        raise ValueError(f"not a cpu.max value: {text!r}")
    if fields[0] == "max":
        return None
    quota = int(fields[0])
    if quota <= 0:
        raise ValueError(f"not a cpu.max quota: {text!r}")
    return _ceil_div(quota, int(fields[1]))


def _v1_cfs_cpus(quota_text: str, period_text: str) -> "int | None":
    """cgroup v1 `cpu.cfs_quota_us` / `cpu.cfs_period_us` (quota -1 = no limit) as whole CPUs rounded
    UP, None for no limit. Anything else raises ValueError."""
    quota, period = int(quota_text.strip()), int(period_text.strip())
    if period <= 0 or quota == 0 or quota < -1:
        raise ValueError(f"not a CFS quota/period pair: {quota_text!r} / {period_text!r}")
    return None if quota == -1 else _ceil_div(quota, period)


def cgroup_cpu_limit(*, cgroup_root: "str | None" = None,
                     proc_cgroup: "str | None" = None) -> "int | None":
    """Whole CPUs this process's cgroup CFS bandwidth quota allows (quota / period, rounded UP), or
    None when there is no quota — or it cannot be read, which callers must treat the same way.

    cgroup v2 first: `cpu.max` of the cgroup `/proc/self/cgroup` names (`0::/<path>`) and of each
    ancestor up to the mount root, so a namespaced container (`0::/`) reads `<root>/cpu.max`, its
    own. Only when NO level answers — a v1 or hybrid box, where the cpu controller is not on the
    unified hierarchy — is v1 read the same way, under the cpu controller's mount:
    `cpu.cfs_quota_us` / `cpu.cfs_period_us`, quota -1 = no limit. The tightest limited level wins;
    a level that is absent or unparseable says nothing. `cgroup_root` / `proc_cgroup` override the
    module paths. Reads a few bytes of pseudo-files per call and caches nothing, so a pod resized
    in place is seen by the next launch.
    """
    root = CGROUP_ROOT if cgroup_root is None else cgroup_root
    proc = PROC_SELF_CGROUP if proc_cgroup is None else proc_cgroup
    v2_rel, v1_rel, v1_dirs = "", "", list(_V1_CPU_DIRS)
    for line in (_read_pseudo_file(proc) or "").splitlines():
        hierarchy, _, rest = line.partition(":")
        controllers, sep, path = rest.partition(":")
        if not sep:
            continue
        if hierarchy == "0" and not controllers:
            v2_rel = path
        elif "cpu" in controllers.split(","):
            v1_rel = path
            v1_dirs.insert(0, controllers)

    answered, limits = False, []
    for level in _cgroup_levels(root, v2_rel):
        text = _read_pseudo_file(os.path.join(level, "cpu.max"))
        if text is None:
            continue
        try:
            cpus = _v2_cpu_max_cpus(text)
        except ValueError:
            continue
        answered = True
        if cpus is not None:
            limits.append(cpus)
    if not answered:
        for mount in dict.fromkeys(v1_dirs):
            for level in _cgroup_levels(os.path.join(root, mount), v1_rel):
                quota = _read_pseudo_file(os.path.join(level, "cpu.cfs_quota_us"))
                period = _read_pseudo_file(os.path.join(level, "cpu.cfs_period_us"))
                if quota is None or period is None:
                    continue
                try:
                    cpus = _v1_cfs_cpus(quota, period)
                except ValueError:
                    continue
                if cpus is not None:
                    limits.append(cpus)
    return min(limits) if limits else None


def usable_cpu_count(*, cgroup_root: "str | None" = None,
                     proc_cgroup: "str | None" = None) -> int:
    """The CPUs this process can actually USE: its affinity mask (the cgroup cpuset; `os.cpu_count()`
    where there is no `sched_getaffinity`) bounded by its cgroup CFS quota (`cgroup_cpu_limit`).
    This is the number an eval's thread pools are (and should be) sized against —
    `runtime/sandbox.py::run_argv` defaults the BLAS/OpenMP variables to it — and the one
    `environment_brief` tells the agents.

    WHY THE QUOTA TOO (doc 69 §8, measured 2026-09-26). A CFS quota hides no core: all 192 stay in
    the affinity mask and schedulable, and the kernel throttles the whole group once it has burned
    quota/period CPU-seconds in a period. That box's `cpu.max` was `8000000 100000` (80 CPUs) and its
    `cpu.stat` showed `throttled_usec` ≈ 44,331 s (≈12.3 h) over the container's life, while this
    function answered 192 — so every eval child sized its pools at 192 threads under an 80-CPU
    quota. An unreadable quota answers the affinity alone, which is what this returned before.
    """
    try:
        cores = len(os.sched_getaffinity(0))   # type: ignore[attr-defined]
    except (AttributeError, OSError):
        cores = os.cpu_count() or 1
    limit = cgroup_cpu_limit(cgroup_root=cgroup_root, proc_cgroup=proc_cgroup)
    return cores if limit is None else min(cores, limit)


def _fmt_gib(mib) -> str:
    return f"{round(mib/1024)} GB" if isinstance(mib, int) else "? GB"


def gpu_summary() -> str:
    """One-line human summary of GPUs, e.g. '2 GPU(s): NVIDIA H200 (143 GB), NVIDIA H200 (143 GB)'."""
    gpus = detect_gpus()
    if not gpus:
        return "0 GPUs (CPU only)"
    parts = [f"{g.get('name','GPU')} ({_fmt_gib(g.get('mem_total_mib'))})" for g in gpus]
    return f"{len(gpus)} GPU(s): " + ", ".join(parts)


def environment_brief() -> str:
    """A concise, HONEST hardware line for agent prompts: usable CPU cores + GPU inventory. Callers
    combine this with repo/data-size notes as needed."""
    return f"Hardware: {usable_cpu_count()} usable CPU cores; {gpu_summary()}."


def operational_attention_points(*, include_env: bool = True) -> str:
    """The shared 'be environment-aware' block appended to every planning/coding agent's system
    prompt (Genesis, Boss, Researcher, Developer, Strategist). CUES, not rules — the agent adapts
    them to the task. Starts with the live hardware line so decisions (GPU count, batch size,
    parallelism) are grounded in what's actually available. Kept in ONE place so all agents share
    the same operational awareness."""
    head = (environment_brief() + "\n") if include_env else ""
    return head + (
        "Operational attention points (consider these and adapt to the task — they are cues, not "
        "rigid rules):\n"
        # CLAIM[hardware-brief-not-a-device-policy] this bullet describes the BOX and must not tell a
        # role how many devices to use: the run's own footprint contract owns that, and an
        # experiment is fenced to what the scheduler reserved.
        # decided:present:CUDA_VISIBLE_DEVICES@looplab/engine/resources.py
        #        +present:footprint@looplab/agents/roles.py
        #
        # WHAT THIS BULLET USED TO SAY, and why it was a defect rather than a difference of
        # emphasis. It read: "By DEFAULT use ALL available GPUs (e.g. `--gpus <N>` / DataParallel/DDP
        # for N GPUs) unless the task says otherwise; don't leave GPUs idle or run a tiny single-GPU
        # job on a multi-GPU box without reason." That is FALSE about the machine an experiment runs
        # on, in two ways at once. (1) `engine/resources.py::_resource_request_for_node` gives an
        # UNDECLARED footprint exactly ONE device whenever the run evaluates in parallel, and
        # `_resource_eval_env` fences the child's `CUDA_VISIBLE_DEVICES` to precisely the reserved
        # ids — so "use all available GPUs" instructs the role to write `--gpus 2` into a command
        # that will only ever SEE one. (2) The very tool this bullet recommends cannot tell the role
        # otherwise: `nvidia-smi` reports the PHYSICAL box regardless of `CUDA_VISIBLE_DEVICES`, as
        # `engine/resources.py` records in its own comment. And it contradicted, in the SAME prompt,
        # both paragraphs that actually govern the decision — `agents/roles.py::footprint_guidance`
        # and `engine/proposal_cues.py::_gpu_budget_hint_text`, which say `gpus=1` is the ordinary
        # declaration. Those two are gated by `Settings.gpu_footprint_cue` and were corrected on
        # 2026-08-19; this copy is gated by NOTHING and reaches five roles
        # (`agents/roles.py`, `adapters/repo_developer.py`, `engine/genesis.py`,
        # `serve/llm_context.py`, `serve/routers/genesis.py`), so it outlived the correction.
        # The rule it is replaced by is the operator's: A CONSTRAINT OF THE MACHINE IS DISCOVERED BY
        # THE THING THAT RUNS ON IT, never asserted in prose an agent reads. The box's inventory is
        # still stated (it is a real orientation fact); what a given experiment GETS is not, because
        # only the reservation knows that and only the process inside it can measure the rest.
        # `include_env=False` drops the environment line, so this must not say "the line above":
        # a sentence that is only true in one of two call modes is the same defect one size down.
        "- HARDWARE: whatever `nvidia-smi` or an environment line reports is the BOX, and that is "
        "NOT what one experiment gets: an "
        "evaluation is fenced to the devices the scheduler reserved for it "
        "(`CUDA_VISIBLE_DEVICES`), and `nvidia-smi` reports the physical box either way — so never "
        "infer a device count, a batch size or a memory ceiling from it. How many devices this "
        "experiment may declare is stated by the run's own footprint/GPU-budget paragraph, which "
        "wins over this bullet. Everything else that depends on the hardware — the memory ceiling, "
        "per-step time, whether a batch fits at all — is CHEAPER TO MEASURE THAN TO GUESS: read the "
        "device count and free memory from inside the process that will train, and run one step at "
        "the size you intend before committing hours to it. A number measured in the run is about "
        "this model on this card; a number copied from a recipe or a benchmark table is about "
        "somebody else's.\n"
        "- REPO/DATA SIZE: before copying or seeding, check how big the repo and datasets are. Copy "
        "only what's needed (usually the source code); never deep-copy multi-GB artifacts (model "
        "checkpoints, datasets) into a workspace — reference large read-only inputs by absolute path "
        "instead. If a tree is unexpectedly huge or you're unsure what to copy, ASK rather than "
        "blindly copy.\n"
        "- DEPENDENCIES: analyze the environment first; do NOT (re)install packages needlessly. "
        "Some roles cannot install at all — then work with what is installed; when you CAN install, "
        "install only what's genuinely missing or what the user asked for, and prefer a ONE-TIME "
        "install into the shared interpreter when deps are stable across experiments (vs reinstalling "
        "before every run). Note a venv may be impossible on some mounts (e.g. s3fs) — install "
        "directly when that's the case.\n"
        "- REUSE over REIMPLEMENT: prefer orchestrating the repo's existing, working scripts (via "
        "subprocess/import) to rewriting data loading, models or training from scratch — custom data "
        "formats (pickled classes) usually only load with the repo's own code.\n"
        "- MATCH THE SCRIPT'S CONTRACT EXACTLY: when driving an existing script, match the exact names "
        "and labels it keys on — not just flag names+types but the STRINGS it looks up. E.g. a "
        "checkpoint/early-stop that monitors `val/<metric>` needs the validation split named so the "
        "script logs `val/<metric>` (naming it 'test' makes `test/<metric>` and the monitor fails); a "
        "metric you read back from a filename/results file must use that exact key. When an error says "
        "a key/monitor was 'not found in the returned metrics: [...]', rename YOUR argument to match "
        "one of the listed keys.\n"
        "- HYPERPARAMETERS/BUDGET: when the task doesn't pin them, estimate sane values from the "
        "model size, available GPU memory, and any documented recipe; keep each experiment within the "
        "eval timeout; use ABSOLUTE paths for inputs outside the repo.\n"
        "- EXPENSIVE-STEP REUSE: split the eval into stages (train / score) via the stage manifest "
        "so a cheap late-stage failure never repeats training — the ENGINE re-runs only what changed "
        "and reuses the completed train stage's artifact. Write each artifact to a stable path inside "
        "the eval workdir; do NOT hand-roll 'skip if output exists' checks (a partial or foreign "
        "artifact silently freezes the result); never load artifacts your pipeline didn't produce.\n"
        "- ENVIRONMENT-FIRST: inspect the interpreter, installed packages and paths before assuming; "
        "when a sensitive choice is ambiguous (what to copy, how much to install, how long to train), "
        "prefer the cheap/safe option and surface the question.")


def detect_gpu() -> str | None:
    """The first GPU's name, or None if none/undetectable — `detect_gpus()`'s first row, so the
    two probes share ONE answer-versus-failure rule (doc 69 69.23a). It had its own name-only probe
    that cached a FAILED one for the process: after a transient `nvidia-smi` timeout the runtime
    capabilities sentence said "no GPU detected, so assume CPU" for the rest of the run while the
    environment brief, built from `detect_gpus`, named four H200s — two sentences of one prompt
    disagreeing (critic 2026-09-30). The name is parsed the same way (a comma inside it rejoined).
    Deliberately NO torch dependency — torch may not be installed yet (it's auto-installed on
    demand), so importing it here would either fail or trigger a heavy import just to probe."""
    gpus = detect_gpus()
    return (str(gpus[0].get("name") or "").strip() or None) if gpus else None


#: The promise `runtime_capabilities_brief(auto_install=True)` makes, named ONCE so a brief that must
#: not contradict it asks for it here rather than re-spelling it (review 2026-09-22, Q-1:
#: `adapters/dataset_task.py::DatasetTask._brief` drops its fall-back-on-a-missing-library line
#: exactly when the caps it carries hold this sentence).
AUTO_INSTALL_PROMISE = ("any package you import that isn't installed is auto-installed and the run "
                        "retried")


def runtime_capabilities_brief(*, auto_install: bool, gpu: str | None = None) -> str:
    """The 'what you may use' sentence for a task brief, honest about libraries + hardware.

    `auto_install` True  -> the engine pip-installs missing packages, so deep-learning / boosting
                            frameworks are fair game and the agent should build the model the idea
                            actually calls for instead of forcing sklearn.
    `auto_install` False -> the conservative legacy contract (only the pre-installed stack)."""
    if not auto_install:
        return ("You may use numpy, pandas and scikit-learn (all installed) plus the Python "
                "standard library; CPU only, no GPU/network.")
    hw = (f"a GPU is available ({gpu}); use it when your framework supports it (e.g. torch.cuda)"
          if gpu else "no GPU detected, so assume CPU")
    return ("You may use numpy, pandas and scikit-learn AND deep-learning / gradient-boosting "
            "frameworks (torch, xgboost, lightgbm, catboost): " + AUTO_INSTALL_PROMISE + ", so "
            "build the model the idea actually "
            "calls for (e.g. a real neural network with the proposed architecture) rather than "
            f"downgrading it to sklearn just to avoid an import. Hardware: {hw}. No internet for "
            "downloading data, but missing Python packages are installed for you.")


def task_runtime_caps(task, *, auto_install: bool, gpu: str | None) -> str | None:
    """The capability sentence for THIS task, or None when the task is locked to the offline stack.

    Task-aware on purpose: synthetic/tutorial tasks (CodeRegressionTask, the offline MLEBenchTask)
    genuinely run with only numpy+stdlib, so they must NEVER be told torch is available — even when
    the engine flag is on. The opt-in signal is whether the task's `llm_roles` accepts a
    `runtime_caps` kwarg; a task that doesn't is treated as locked and gets None (conservative)."""
    roles = getattr(task, "llm_roles", None)
    if not callable(roles):
        return None
    try:
        if "runtime_caps" not in inspect.signature(roles).parameters:
            return None
    except (TypeError, ValueError):
        return None
    return runtime_capabilities_brief(auto_install=auto_install, gpu=gpu)
