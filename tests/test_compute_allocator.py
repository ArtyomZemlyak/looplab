"""Contract coverage for the v2 allocator and compute adapters."""

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from base64 import urlsafe_b64decode
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from threading import Barrier, Thread
from types import SimpleNamespace
from typing import Any, TypeVar

import psutil
import pytest

from looplab.adapters.compute import (
    AMDRocmProvider, AcceleratorVendor, CommandResult, GangResourceAllocator, GoogleTPUProvider,
    KubernetesComputeBackend, LocalInventoryProvider, LocalProcessBackend, NvidiaGPUProvider,
    RayComputeBackend, SchedulerCommand, SSHComputeBackend, SimulatedAcceleratorProvider, SlurmComputeBackend,
)
from looplab.adapters.compute import accelerators, local_process, ray_gang
from looplab.protocol.dto import (
    ActionKey, AllocationPlan, BoundaryRef, ExecutionFence, ExecutionGrant, ExecutionLookup, ExecutionRef, JSONMap,
    NoPlacement, PoolRef, ReleaseProof, ReservationReceipt, ReservationRef, ResourceSpec, StageSpec, StageState,
    content_digest,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

POOL = PoolRef("test-pool")
FENCE = ExecutionFence("test-store", 1)
ONE = ResourceSpec(topology="1gpu")
FOUR = ResourceSpec(topology="4gpu")
CPU = ResourceSpec()
_T = TypeVar("_T")


def reserve(allocator: GangResourceAllocator, request: ResourceSpec, key: str) -> ReservationReceipt:
    plan = allocator.plan(request, allocator.inventory(POOL))
    assert isinstance(plan, AllocationPlan), plan
    return allocator.reserve(plan, ActionKey(key))


def release(
    allocator: GangResourceAllocator, reservation: ReservationReceipt, proof: ReleaseProof | None = None,
) -> None:
    if proof is None:
        invocation = reservation.ref.reservation_id
        allocator.bind_execution(reservation.ref, invocation, FENCE, reservation.plan.request)
        proof = ReleaseProof(invocation, FENCE, "test-termination", tree_terminated=True)
    assert allocator.release(reservation.ref, proof).released


def grant_for(
    key: str, request: ResourceSpec = CPU, *, argv: Sequence[str] | None = None,
    reservation: ReservationRef | None = None, cwd: str | Path = ".", timeout: float | None = None,
) -> ExecutionGrant:
    stage = StageSpec("fit", "train", tuple(argv or (sys.executable, "-c", "print('done')")),
                      str(cwd), resources=request, timeout_s=timeout)
    return ExecutionGrant(key, content_digest(stage), FENCE, reservation or ReservationRef(key),
                          BoundaryRef("test-boundary"), stage)


def wait_until(read: Callable[[], _T], accept: Callable[[_T], object] = bool, *, timeout: float = 10) -> _T:
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if accept(value):
            return value
        assert time.monotonic() < deadline, value
        time.sleep(0.025)


def alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return False


@pytest.fixture
def allocator(tmp_path: Path) -> Iterator[GangResourceAllocator]:
    instance = GangResourceAllocator(SimulatedAcceleratorProvider(group_sizes=(2, 2)),
                                     database=tmp_path / "leases.sqlite", prefetch_depth=4)
    yield instance
    instance.close()


@pytest.mark.parametrize(("resources", "devices_per_job"), [
    pytest.param(ONE, (1, 1, 1, 1), id="four-single-device-jobs"),
    pytest.param(ResourceSpec(accelerator_count=2, gang=2), (2, 2), id="two-disjoint-gangs"),
])
def test_concurrent_allocations_are_exclusive(
    tmp_path: Path, allocator: GangResourceAllocator, resources: ResourceSpec, devices_per_job: tuple[int, ...],
) -> None:
    attempts = len(devices_per_job) + 2
    gate = Barrier(attempts)

    def contender(index: int) -> ReservationReceipt | None:
        instance = GangResourceAllocator(SimulatedAcceleratorProvider(group_sizes=(2, 2)),
                                         database=tmp_path / "leases.sqlite")
        try:
            gate.wait(timeout=10)
            for _ in range(attempts):
                plan = instance.plan(resources, instance.inventory(POOL))
                if isinstance(plan, NoPlacement):
                    return None
                try:
                    return instance.reserve(plan, ActionKey(f"contender-{index}"))
                except ProtocolError as exc:
                    assert exc.code == ErrorCode.RESOURCE_BUSY
            return None
        finally:
            instance.close()

    with ThreadPoolExecutor(max_workers=attempts) as pool:
        leases = [lease for lease in pool.map(contender, range(attempts)) if lease is not None]
    ids = [row["id"] for lease in leases for row in allocator.leased_devices(lease.ref)]
    assert len(set(ids)) == len(ids) == sum(devices_per_job)
    assert sorted(len(allocator.leased_devices(lease.ref)) for lease in leases) == list(devices_per_job)
    assert isinstance(allocator.plan(ONE, allocator.inventory(POOL)), NoPlacement)
    for lease in leases:
        release(allocator, lease)
    full = reserve(allocator, ResourceSpec(topology="2+2 DDP"), "full")
    assert [row["group"] for row in allocator.leased_devices(full.ref)] == ["group-0"] * 2 + ["group-1"] * 2
    release(allocator, full)


def test_allocator_is_exclusive_across_python_processes(tmp_path: Path, allocator: GangResourceAllocator) -> None:
    plan = allocator.plan(FOUR, allocator.inventory(POOL))
    assert isinstance(plan, AllocationPlan)
    script = """
import sys
from pathlib import Path
import time
from looplab.adapters.compute import GangResourceAllocator, SimulatedAcceleratorProvider
from looplab.protocol.dto import ActionKey
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.adapters.compute.allocator import _plan_from_json
base = Path(sys.argv[1])
key = sys.argv[2]
allocator = GangResourceAllocator(SimulatedAcceleratorProvider(group_sizes=(2, 2)),
                                 database=base / 'leases.sqlite')
(base / key).touch()
while not (base / 'go').exists():
    time.sleep(0.01)
try:
    allocator.reserve(_plan_from_json((base / 'plan').read_bytes()), ActionKey(key))
except ProtocolError as exc:
    assert exc.code == ErrorCode.RESOURCE_BUSY
    print('busy')
else:
    print('reserved')
finally:
    allocator.close()
"""
    from looplab.protocol.dto import canonical_json

    (tmp_path / "plan").write_bytes(canonical_json(plan))
    with (
        subprocess.Popen((sys.executable, "-c", script, str(tmp_path), "left"), stdout=subprocess.PIPE,
                         text=True) as left,
        subprocess.Popen((sys.executable, "-c", script, str(tmp_path), "right"), stdout=subprocess.PIPE,
                         text=True) as right,
    ):
        try:
            wait_until(lambda: (tmp_path / "left").exists() and (tmp_path / "right").exists())
            (tmp_path / "go").touch()
            outcomes = [proc.communicate(timeout=10)[0].strip() for proc in (left, right)]
            assert sorted(outcomes) == ["busy", "reserved"]
            assert left.returncode == right.returncode == 0
        finally:
            for proc in (left, right):
                if proc.poll() is None:
                    proc.kill()
    winner = ReservationRef("left" if outcomes[0] == "reserved" else "right")
    allocator.bind_execution(winner, "cross-process", FENCE, FOUR)
    assert allocator.release(winner, ReleaseProof("cross-process", FENCE, "test-no-spawn", never_spawned=True)).released


def test_aged_gang_prevents_bypass_by_continuous_small_jobs() -> None:
    clock = [0.0]
    allocator = GangResourceAllocator(SimulatedAcceleratorProvider(), aging_s=5, clock=lambda: clock[0],
                                     prefetch_depth=4)
    try:
        running = [reserve(allocator, ONE, str(index)) for index in range(4)]
        allocator.enqueue(FOUR, POOL, ActionKey("gang"))
        allocator.enqueue(ONE, POOL, ActionKey("backfill"))
        release(allocator, running.pop())
        clock[0] = 4
        running.append(allocator.dispatch(POOL))
        assert running[-1].ref.reservation_id == "backfill"
        clock[0] = 5
        for index, lease in enumerate(running[:-1]):
            release(allocator, lease)
            allocator.enqueue(ONE, POOL, ActionKey(f"small-{index}"))
            assert allocator.dispatch(POOL) is None
            plan = allocator.plan(ONE, allocator.inventory(POOL))
            assert isinstance(plan, AllocationPlan)
            with pytest.raises(ProtocolError) as error:
                allocator.reserve(plan, ActionKey(f"bypass-{index}"))
            assert error.value.code == ErrorCode.RESOURCE_BUSY
        release(allocator, running[-1])
        gang = allocator.dispatch(POOL)
        assert gang.ref.reservation_id == "gang"
        assert len(allocator.leased_devices(gang.ref)) == 4
        assert allocator.prefetch_capacity(prepared=1, preparing=2) == 1
        assert allocator.prefetch_capacity(prepared=1, preparing=1, admission_open=False) == 0
        release(allocator, gang)
        small = allocator.dispatch(POOL)
        assert small.ref.reservation_id == "small-0"
        release(allocator, small)
    finally:
        allocator.close()


def test_large_gang_placement_does_not_depend_on_python_recursion() -> None:
    count = 1100
    allocator = GangResourceAllocator(SimulatedAcceleratorProvider(count=count, group_sizes=(1,) * count))
    try:
        lease = reserve(allocator, ResourceSpec(cpu_cores=0, accelerator_count=count, gang=1), "large-gang")
        assert len(lease.plan.resource_ids) == count
        assert lease.plan.resource_ids == tuple(sorted(lease.plan.resource_ids))
        release(allocator, lease)
    finally:
        allocator.close()


def test_prefetch_targets_use_live_gpu_capacity_without_taking_leases(
    allocator: GangResourceAllocator,
) -> None:
    ddp = ResourceSpec(topology="2+2 DDP", accelerator_model="SIM-GPU-80G")
    gang = reserve(allocator, ddp, "running-ddp")
    allocator.bind_execution(gang.ref, "running-ddp", FENCE, ddp)
    etas = {gang.ref: 45}
    slots = (ONE, ONE, ONE, ONE)
    inventory = allocator.inventory(POOL)
    assert allocator.plan_prefetch(POOL, slots, running_eta_s=etas, prepare_within_s=30) == ()
    result = allocator.plan_prefetch(POOL, slots, running_eta_s=etas, prepared=1, preparing=1)
    assert [plan.slot_index for plan in result] == [0, 1]
    assert {plan.available_in_s for plan in result} == {45}
    assert len({identity for plan in result for identity in plan.placement.resource_ids}) == 4
    assert {len(plan.groups[0][2]) for plan in result} == {1}
    assert allocator.inventory(POOL) == inventory
    assert allocator.plan_prefetch(POOL, slots, running_eta_s=etas, prefetch_depth=0) == ()
    assert allocator.plan_prefetch(POOL, slots, running_eta_s=etas, admission_open=False) == ()
    allocator.mark_unknown(gang.ref, "running-ddp", FENCE, True)
    assert allocator.plan_prefetch(POOL, slots, running_eta_s=etas) == ()
    release(allocator, gang)

    single = reserve(allocator, ONE, "running-single")
    allocator.bind_execution(single.ref, "running-single", FENCE, ONE)
    cpu = ResourceSpec(topology="cpu", ram_mib=1024)
    result = allocator.plan_prefetch(POOL, (ddp, ONE, cpu), running_eta_s={single.ref: 12})
    assert [(target.placement.request, target.available_in_s) for target in result] == [(cpu, 0), (ddp, 12)]
    assert [(group, len(ids)) for _, group, ids in result[-1].groups] == [("group-0", 2), ("group-1", 2)]
    released = reserve(allocator, ONE, "still-free")
    release(allocator, released)
    release(allocator, single)


def test_prefetch_respects_aged_reservation_for_a_waiting_gang() -> None:
    clock = [0]
    allocator = GangResourceAllocator(SimulatedAcceleratorProvider(), aging_s=5, clock=lambda: clock[0],
                                     prefetch_depth=4)
    try:
        single = reserve(allocator, ONE, "running")
        allocator.bind_execution(single.ref, "running", FENCE, ONE)
        allocator.enqueue(FOUR, POOL, ActionKey("queued"))
        assert len(allocator.plan_prefetch(POOL, (ONE, ONE, ONE))) == 3
        clock[0] = 5
        result = allocator.plan_prefetch(POOL, (ONE, FOUR, ONE), running_eta_s={single.ref: 8})
        assert [(target.slot_index, target.available_in_s) for target in result] == [(1, 8)]
        release(allocator, single)
    finally:
        allocator.close()


def test_prefetch_selects_requested_tpu_slice_and_topology() -> None:
    allocator = GangResourceAllocator(SimulatedAcceleratorProvider("TPU", group_sizes=(2, 2)),
                                     prefetch_depth=2)
    try:
        request = ResourceSpec(topology="tpu", tpu_slice="slice-0", accelerator_count=4, gang=2)
        other_slice = replace(request, tpu_slice="unknown")
        planned, = allocator.plan_prefetch(POOL, (other_slice, request, request))
        assert planned.slot_index == 1 and planned.available_in_s == 0
        assert [len(group.resource_ids) for group in planned.groups] == [2, 2]
        assert all(resource.startswith("tpu:") for group in planned.groups for resource in group.resource_ids)
    finally:
        allocator.close()


def test_reservations_fence_release_and_bind_idempotently(allocator: GangResourceAllocator) -> None:
    lease = reserve(allocator, FOUR, "fenced")
    assert allocator.reserve(lease.plan, ActionKey("fenced")) == lease
    with pytest.raises(ProtocolError) as error:
        allocator.reserve(replace(lease.plan, request=ONE), ActionKey("fenced"))
    assert error.value.code == ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH
    allocator.bind_execution(lease.ref, "job", FENCE, FOUR)
    allocator.bind_execution(lease.ref, "job", FENCE, FOUR)
    proof = ReleaseProof("job", FENCE, "verified", tree_terminated=True)
    for invalid in (replace(proof, invocation_key="other"), replace(proof, fence=replace(FENCE, execution_fence=2)),
                    replace(proof, never_spawned=True), replace(proof, evidence_ref="")):
        with pytest.raises(ProtocolError) as error:
            allocator.release(lease.ref, invalid)
        assert error.value.code == ErrorCode.EXECUTION_UNKNOWN
    allocator.mark_unknown(lease.ref, "job", FENCE, True)
    assert allocator.reconcile(lease.ref).state == "UNKNOWN_HELD"
    assert isinstance(allocator.plan(ONE, allocator.inventory(POOL)), NoPlacement)
    release(allocator, lease, proof)
    release(allocator, lease, proof)
    assert allocator.reconcile(lease.ref).state == "RELEASED"


@pytest.mark.parametrize(("vendor", "count", "model", "topology", "visibility"), [
    ("NVIDIA_GPU", 4, "SIM-GPU-80G", "4gpu", "CUDA_VISIBLE_DEVICES"),
    ("AMD_ROCM", 4, "MI300X", "4gpu", "ROCR_VISIBLE_DEVICES"),
    ("GOOGLE_TPU", 8, "v5e", "tpu", "TPU_VISIBLE_CHIPS"),
])
def test_vendor_neutral_specs_and_environment(
    vendor: str, count: int, model: str, topology: str, visibility: str,
) -> None:
    provider = SimulatedAcceleratorProvider(vendor, count)
    allocator = GangResourceAllocator(provider)
    try:
        spec = ResourceSpec(accelerator_vendor=vendor, accelerator_count=count, accelerator_model=model,
                            accelerator_memory_mib=1024, topology=topology)
        assert all(device.spec.accelerator_vendor == vendor and device.spec.accelerator_count == 1
                   for device in provider.devices())
        lease = reserve(allocator, spec, "vendor")
        base = {"KEEP": "1", visibility: "unleased", "GPU_DEVICE_ORDINAL": "unleased"}
        child = accelerators.accelerator_environment(allocator.leased_devices(lease.ref), base)
        assert child[visibility] == ",".join(map(str, range(count)))
        assert child["KEEP"] == "1" and base[visibility] == "unleased"
        assert "GPU_DEVICE_ORDINAL" not in child
        if vendor == "AMD_ROCM":
            assert "HIP_VISIBLE_DEVICES" not in child and "CUDA_VISIBLE_DEVICES" not in child
        assert isinstance(allocator.plan(replace(spec, accelerator_memory_mib=10**9),
                                         allocator.inventory(POOL)), NoPlacement)
        release(allocator, lease)
    finally:
        allocator.close()


def test_native_nvidia_void_uses_discovery_without_cuda_mask(monkeypatch):
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", "void")
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(accelerators, "_query", lambda argv, **_: (
        "0,GPU-busy,NVIDIA SIM-GPU-80G,81920\n1,GPU-free,NVIDIA SIM-GPU-80G,81920\n"
        if argv[1].startswith("--query-gpu") else "GPU-busy\n"
    ))
    provider = NvidiaGPUProvider()
    assert [device.binding_id for device in provider.devices() if not device.externally_busy] == ["GPU-free"]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    assert provider.devices() == ()


def test_native_inventory_parsing_and_cpu_ram_partition(monkeypatch: pytest.MonkeyPatch) -> None:
    stdout = {
        "nvidia-smi": "0, GPU-123, NVIDIA SIM-GPU-80G, 81920\n",
        "rocm-smi": json.dumps({"card7": {"Unique ID": "unique-id", "Card Series": "MI300X",
                                          "VRAM Total Memory (B)": 192 * 2**30}}),
    }
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.delenv("NVIDIA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(accelerators, "_query", lambda argv, **_: "" if "gpu_uuid" in argv[1] else stdout[argv[0]])
    providers = (NvidiaGPUProvider(), AMDRocmProvider(), GoogleTPUProvider("v5e", "slice", ("2", "3")))
    rows = LocalInventoryProvider(accelerators=providers).resources(POOL)
    assert {row["vendor"] for row in rows} == set(AcceleratorVendor)
    assert providers[0].devices()[0].binding_id == "GPU-123"
    assert providers[1].devices()[0].memory_mib == 192 * 1024
    assert {device.spec.tpu_slice for device in providers[2].devices()} == {"slice"}
    discovered = GangResourceAllocator(LocalInventoryProvider(accelerators=providers))
    try:
        gpu = reserve(discovered, ResourceSpec(accelerator_model="SIM-GPU-80G", topology="1gpu"), "native")
        assert discovered.leased_devices(gpu.ref)[0]["id"] == "nvidia:GPU-123"
        release(discovered, gpu)
    finally:
        discovered.close()

    provider = SimulatedAcceleratorProvider("CPU", cpu_cores=4, ram_mib=100, slurm_partition="batch")
    allocator = GangResourceAllocator(provider)
    try:
        cpu = ResourceSpec(cpu_cores=2, ram_mib=70, slurm_partition="batch", topology="slurm")
        lease = reserve(allocator, cpu, "cpu")
        assert allocator.leased_devices(lease.ref) == ()
        assert isinstance(allocator.plan(cpu, allocator.inventory(POOL)), NoPlacement)
        memory = reserve(allocator, ResourceSpec(cpu_cores=0, ram_mib=30), "memory-only")
        assert isinstance(allocator.plan(ResourceSpec(ram_mib=1), allocator.inventory(POOL)), NoPlacement)
        assert isinstance(allocator.plan(ResourceSpec(exclusive=True), allocator.inventory(POOL)), NoPlacement)
        release(allocator, memory)
        release(allocator, lease)
        exclusive = reserve(allocator, replace(cpu, exclusive=True), "exclusive")
        assert isinstance(allocator.plan(ResourceSpec(), allocator.inventory(POOL)), NoPlacement)
        release(allocator, exclusive)
    finally:
        allocator.close()


_TREE = """
import pathlib, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, '-c',
    'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],
    start_new_session=len(sys.argv) > 2)
pathlib.Path(sys.argv[1]).write_text(f'{__import__("os").getpid()} {child.pid}')
time.sleep(60)
"""


@pytest.mark.parametrize(("detached", "legacy_record"), [
    pytest.param(False, False, id="same-session"),
    pytest.param(True, False, id="detached-session"),
    pytest.param(False, True, id="legacy-custody"),
])
def test_local_cancellation_kills_real_process_tree(
    tmp_path: Path, allocator: GangResourceAllocator, detached: bool, legacy_record: bool,
) -> None:
    lease = reserve(allocator, FOUR, "tree-lease")
    marker = tmp_path / "children"
    args = (sys.executable, "-c", _TREE, str(marker), *(("detach",) if detached else ()))
    grant = grant_for("tree", FOUR, argv=args, reservation=lease.ref)
    backend = LocalProcessBackend(tmp_path / "custody", allocator, term_grace_s=0.15)
    receipt = backend.launch(grant)
    lookup = ExecutionLookup(grant.invocation_key, FENCE, receipt.ref)
    try:
        pids = wait_until(lambda: marker.read_text().split() if marker.exists() else (), lambda ids: len(ids) == 2)
        if detached:
            wait_until(lambda: tuple((tmp_path / "custody").glob("*.detached")))
        telemetry = backend.telemetry(lookup)
        assert telemetry is not None and telemetry.process_count >= 3 and telemetry.rss_bytes > 0
        assert backend.launch(grant) == receipt
        alternative = LocalProcessBackend(tmp_path / "other-custody", allocator)
        with pytest.raises(ProtocolError) as error:
            alternative.launch(grant)
        assert error.value.code == ErrorCode.EXECUTION_UNKNOWN
        with pytest.raises(ProtocolError) as error:
            backend.cancel(receipt.ref, replace(FENCE, execution_fence=2))
        assert error.value.code == ErrorCode.EXECUTION_UNKNOWN
        assert all(alive(int(pid)) for pid in pids)
        if legacy_record:
            path, = (tmp_path / "custody").glob("*.json")
            record = json.loads(path.read_bytes())
            del record["cooperative_cancel"]
            local_process._write(path, record)
        cancellation = backend.cancel(receipt.ref, FENCE)
        assert cancellation.requested and cancellation.delivered and cancellation.termination_confirmed
        assert cancellation.checkpoint == "not_collected"
        terminal = backend.reconcile(lookup)
        assert terminal.state == StageState.CANCELLED and terminal.release_proof.tree_terminated
        assert not any(alive(int(pid)) for pid in pids)
        release(allocator, lease, terminal.release_proof)
        replacement = reserve(allocator, FOUR, "replacement")
        assert replacement.plan.resource_ids == lease.plan.resource_ids
        release(allocator, replacement)
    finally:
        backend.cancel(receipt.ref, FENCE)


@pytest.mark.parametrize(("name", "script", "timeout", "state"), [
    ("success", "print('done')", None, StageState.SUCCEEDED),
    ("timeout", "import time; time.sleep(60)", 0.1, StageState.FAILED),
])
def test_local_timeout_and_success_are_observable(
    tmp_path: Path, allocator: GangResourceAllocator, name: str, script: str,
    timeout: float | None, state: StageState,
) -> None:
    backend = LocalProcessBackend(tmp_path / "custody", allocator, term_grace_s=0.05)
    lease = reserve(allocator, CPU, name)
    grant = grant_for(name, argv=(sys.executable, "-c", script), timeout=timeout, reservation=lease.ref)
    receipt = backend.launch(grant)
    lookup = ExecutionLookup(name, FENCE, receipt.ref)
    try:
        final = wait_until(lambda: backend.reconcile(lookup), lambda row: row.release_proof is not None)
        assert final.state == state
        assert (final.exit_code == 0) == (state == StageState.SUCCEEDED)
        release(allocator, lease, final.release_proof)
    finally:
        backend.cancel(receipt.ref, FENCE)


def test_cancel_before_supervisor_starts_releases_without_spawning(
    tmp_path: Path, allocator: GangResourceAllocator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    custody = tmp_path / "custody"
    resume = tmp_path / "resume"
    spawned = tmp_path / "spawned"
    bootstrap = f"""
import time
from pathlib import Path
while not Path({str(resume)!r}).exists():
    time.sleep(0.01)
{local_process._BOOTSTRAP}
"""
    monkeypatch.setattr(local_process, "_BOOTSTRAP", bootstrap)
    backend = LocalProcessBackend(custody, allocator, term_grace_s=2)
    lease = reserve(allocator, FOUR, "early-cancel")
    grant = grant_for("early-cancel", FOUR, reservation=lease.ref, argv=(
        sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()", str(spawned),
    ))
    receipt = backend.launch(grant)
    lookup = ExecutionLookup(grant.invocation_key, FENCE, receipt.ref)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            cancel = pool.submit(backend.cancel, receipt.ref, FENCE)
            try:
                wait_until(lambda: tuple(custody.glob("*.cancel")), timeout=2)
            finally:
                resume.touch()
            result = cancel.result(timeout=5)
        assert result.delivered and result.termination_confirmed
        final = backend.reconcile(lookup)
        assert final.state == StageState.CANCELLED
        assert final.release_proof is not None and final.release_proof.never_spawned
        assert not spawned.exists()
        release(allocator, lease, final.release_proof)
        assert allocator.plan(FOUR, allocator.inventory(POOL)) == lease.plan
    finally:
        resume.touch()
        backend.cancel(receipt.ref, FENCE)


def test_launcher_sigkill_recovers_without_leaked_slots(tmp_path: Path, allocator: GangResourceAllocator) -> None:
    lease = reserve(allocator, FOUR, "crash-lease")
    marker = tmp_path / "children"
    custody = tmp_path / "custody"
    script = """
import sys, time
from pathlib import Path
from looplab.adapters.compute import GangResourceAllocator, LocalProcessBackend, SimulatedAcceleratorProvider
from looplab.protocol.dto import *
base = Path(sys.argv[1])
allocator = GangResourceAllocator(SimulatedAcceleratorProvider(group_sizes=(2, 2)),
                                 database=base / 'leases.sqlite')
backend = LocalProcessBackend(base / 'custody', allocator, term_grace_s=.1)
stage = StageSpec('fit', 'train', (sys.executable, '-c', sys.argv[2], str(base / 'children'), 'detach'),
                  resources=ResourceSpec(topology='4gpu'))
grant = ExecutionGrant('crash', content_digest(stage), ExecutionFence('test-store', 1),
                       ReservationRef('crash-lease'), BoundaryRef('test-boundary'), stage)
receipt = backend.launch(grant)
print(canonical_json(receipt.ref).decode(), flush=True)
time.sleep(60)
"""
    backend = LocalProcessBackend(custody, allocator, term_grace_s=0.1)
    lookup = None
    with subprocess.Popen((sys.executable, "-c", script, str(tmp_path), _TREE),
                          stdout=subprocess.PIPE, text=True) as daemon:
        try:
            pids = wait_until(lambda: marker.read_text().split() if marker.exists() else (), lambda ids: len(ids) == 2)
            ref = ExecutionRef(**json.loads(daemon.stdout.readline()))
            lookup = ExecutionLookup("crash", FENCE, ref)
            wait_until(lambda: tuple(custody.glob("*.detached")))
            daemon.kill()
            assert daemon.wait(timeout=5) == -signal.SIGKILL
            assert backend.recover_orphans()[0].state == StageState.RUNNING
            assert isinstance(allocator.plan(FOUR, allocator.inventory(POOL)), NoPlacement)

            # Also lose the native supervisor. The recovered adapter must keep custody
            # while the original descendants are live and reap the verified session.
            supervisor = int(ref.native_id.split(":")[0])
            os.kill(supervisor, signal.SIGKILL)
            observed = wait_until(lambda: backend.reconcile(lookup), lambda row: row.state == StageState.UNKNOWN)
            assert observed.release_proof is None
            assert allocator.reconcile(lease.ref).state == "UNKNOWN_HELD"
            assert all(alive(int(pid)) for pid in pids)
            recovered = backend.recover_orphans(reap=True)[0]
            if recovered.state == StageState.UNKNOWN:
                recovered = backend.reconcile(lookup)
            assert recovered.state == StageState.CRASHED and recovered.release_proof.tree_terminated
            assert not any(alive(int(pid)) for pid in pids)
            release(allocator, lease, recovered.release_proof)
            assert {row["id"] for row in allocator.inventory(POOL).resources if row["busy"]} == set()
            assert backend.reconcile(lookup) == recovered
        finally:
            if daemon.poll() is None:
                daemon.kill()
            if lookup is not None:
                backend.cancel(lookup.native_ref, FENCE)
            else:
                backend.recover_orphans(reap=True)


def test_pid_mismatch_and_changed_boot_hold_custody(
    tmp_path: Path, allocator: GangResourceAllocator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease = reserve(allocator, ResourceSpec(), "identity")
    grant = grant_for("identity", argv=(sys.executable, "-c", "import time; time.sleep(60)"), reservation=lease.ref)
    backend = LocalProcessBackend(tmp_path / "custody", allocator, term_grace_s=0.05)
    launch = backend.launch(grant)
    lookup = ExecutionLookup(grant.invocation_key, FENCE, launch.ref)
    pid = int(launch.ref.native_id.split(":")[0])
    try:
        wait_until(lambda: backend.reconcile(lookup), lambda row: row.state == StageState.RUNNING)
        with monkeypatch.context() as patch:
            patch.setattr(local_process, "_pid_reused", lambda *_: True)
            assert backend.reconcile(lookup).state == StageState.UNKNOWN
            assert not backend.cancel(launch.ref, FENCE).delivered
            assert alive(pid)
        restarted = LocalProcessBackend(tmp_path / "custody", allocator)
        monkeypatch.setattr(restarted, "_boot", "new-boot")
        assert restarted.reconcile(lookup).state == StageState.UNKNOWN
        assert not restarted.cancel(launch.ref, FENCE).delivered
        assert allocator.reconcile(lease.ref).state == "UNKNOWN_HELD"
    finally:
        backend.cancel(launch.ref, FENCE)
        terminal = backend.reconcile(lookup)
        if terminal.release_proof is None:
            terminal = backend.reconcile(lookup)
        release(allocator, lease, terminal.release_proof)


@pytest.mark.parametrize("failure", ["spawn", "reaper"])
def test_failure_before_spawn_keeps_lease_until_reconciled(
    tmp_path: Path, allocator: GangResourceAllocator, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    lease = reserve(allocator, FOUR, "never-spawned")
    backend = LocalProcessBackend(tmp_path / "custody", allocator)
    grant = grant_for("no-spawn", FOUR, reservation=lease.ref)
    lookup = ExecutionLookup(grant.invocation_key, FENCE)

    runners: list[subprocess.Popen[bytes]] = []
    popen = subprocess.Popen

    def launch_supervisor(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        if failure == "spawn":
            raise OSError("injected supervisor spawn failure")
        runner = popen(*args, **kwargs)
        runners.append(runner)
        return runner

    class FailedReaper(Thread):
        def start(self) -> None:
            raise RuntimeError("injected reaper start failure")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", launch_supervisor)
            patch.setattr(local_process, "Thread", FailedReaper)
            with pytest.raises(ProtocolError) as error:
                backend.launch(grant)
            assert error.value.code == ErrorCode.EXECUTION_UNKNOWN
        if failure == "reaper":
            runner, = runners
            assert runner.stdin is not None and runner.stdin.closed
            assert runner.returncode is not None
    finally:
        for runner in runners:
            with runner:
                if runner.poll() is None:
                    runner.kill()
    with pytest.raises(ProtocolError) as error:
        backend.launch(grant)
    assert error.value.code == ErrorCode.EXECUTION_UNKNOWN
    assert isinstance(allocator.plan(FOUR, allocator.inventory(POOL)), NoPlacement)
    assert backend.reconcile(lookup).state == StageState.UNKNOWN
    terminal = backend.reconcile(lookup)
    assert terminal.state == StageState.CRASHED and terminal.release_proof.never_spawned
    assert terminal.ref is None
    release(allocator, lease, terminal.release_proof)
    assert backend.reconcile(lookup) == terminal


def test_ssh_remote_stop_fences_a_delayed_launch(tmp_path: Path) -> None:
    backend = LocalProcessBackend(tmp_path / "remote")
    grant = grant_for("delayed")
    lookup = ExecutionLookup(grant.invocation_key, FENCE)
    stopped = backend._stop_by_invocation(lookup)
    assert stopped.state == StageState.CANCELLED and stopped.release_proof.never_spawned
    with pytest.raises(ProtocolError) as error:
        backend.launch(grant)
    assert error.value.code == ErrorCode.EXECUTION_UNKNOWN
    assert backend.reconcile(lookup) == stopped


class FakeScheduler:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.commands = []
        self.name = None
        self.state = "PENDING"
        self.fail_submit_reply = False
        self.submit_calls = 0

    def __call__(self, command: SchedulerCommand) -> CommandResult:
        self.commands.append(command)
        argv = command.argv
        if self.kind == "slurm":
            program = argv[0]
            if program == "sbatch":
                self.name = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--job-name="))
                return self._submit("42;cluster")
            if program == "squeue":
                if self.state in {"CANCELLED", "COMPLETED"}:
                    return CommandResult(0)
                suffix = f"|{self.state}" if "%T" in argv[-1] else ""
                return CommandResult(0, f"42|{self.name}{suffix}\n")
            if program == "sacct":
                return CommandResult(0, f"{self.name}|{self.state}|0:0\n")
            if program == "scancel":
                self.state = "CANCELLED"
                return CommandResult(0)
        if self.kind == "kubernetes":
            if "create" in argv:
                self.name = json.loads(command.stdin)["metadata"]["name"]
                return self._submit(json.dumps({"metadata": {"name": self.name, "uid": "stable-uid"}}))
            if "patch" in argv:
                patch = json.loads(argv[-1].split("=", 1)[1])
                assert patch[0] == {"op": "test", "path": "/metadata/uid", "value": "stable-uid"}
                self.state = "SUSPENDED"
                return CommandResult(0)
            if "pods" in argv:
                items = [{"status": {"phase": "Running"}}] if self.state in {"RUNNING", "SUSPENDED"} else []
                return CommandResult(0, json.dumps({"items": items}))
            if "get" in argv:
                condition = "Suspended" if self.state.startswith("SUSPENDED") else "Complete"
                status = {"active": 1} if self.state == "RUNNING" else {}
                if self.state.startswith("SUSPENDED") or self.state == "COMPLETED":
                    status["conditions"] = [{"type": condition, "status": "True"}]
                return CommandResult(0, json.dumps({"metadata": {"name": self.name, "uid": "stable-uid"},
                                                    "status": status}))
        if self.kind == "ray":
            if argv[2] == "submit":
                self.name = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--submission-id="))
                return self._submit(f"Job '{self.name}' submitted successfully")
            if argv[2] == "status":
                if self.state == "COMPLETED":
                    return CommandResult(0, f"Job '{self.name}' succeeded")
                if self.state == "CANCELLED":
                    return CommandResult(0, f"Job '{self.name}' was stopped")
                return CommandResult(0, f"Status for job '{self.name}': {self.state}")
            if argv[2] == "stop":
                self.state = "CANCELLED"
                return CommandResult(0)
        raise AssertionError(argv)

    def _submit(self, response: str) -> CommandResult:
        self.submit_calls += 1
        if self.fail_submit_reply:
            raise subprocess.TimeoutExpired("scheduler", 1)
        return CommandResult(0, response)


@pytest.mark.parametrize("kind", ["slurm", "kubernetes", "ray"])
def test_scheduler_launch_poll_cancel_and_adopt(tmp_path: Path, kind: str) -> None:
    executor = FakeScheduler(kind)
    request = ResourceSpec(cpu_cores=2, ram_mib=128, accelerator_count=2)
    if kind == "slurm":
        request = replace(request, topology="2+2", accelerator_count=4, slurm_partition="gpu")

        def factory() -> SlurmComputeBackend:
            return SlurmComputeBackend(tmp_path, cluster="cluster", executor=executor)
    elif kind == "kubernetes":
        def factory() -> KubernetesComputeBackend:
            return KubernetesComputeBackend(tmp_path, image="stage:1", namespace="work", executor=executor)
    else:
        def factory() -> RayComputeBackend:
            return RayComputeBackend(tmp_path, address="http://scheduler.invalid", executor=executor)

    backend = factory()
    assert backend.capabilities().backends == (kind,)
    grant = grant_for("remote", request, argv=("python", "train.py", "literal; value"), timeout=90)
    command = backend.render_launch(grant)
    assert executor.commands == []
    if kind == "slurm":
        assert {"--nodes=2", "--gpus-per-node=2", "--partition=gpu", "--time=2"}.issubset(command.argv)
        step = shlex.split(command.argv[-1].removeprefix("--wrap="))
        assert step[:5] == ["exec", "srun", "--nodes=2", "--ntasks=2", "--ntasks-per-node=1"]
        assert step[-3:] == list(grant.stage.argv)
    elif kind == "kubernetes":
        spec = json.loads(command.stdin)["spec"]
        container = spec["template"]["spec"]["containers"][0]
        assert spec["activeDeadlineSeconds"] == 90
        assert container["command"] == list(grant.stage.argv)
        assert container["resources"]["limits"] == {"cpu": "2", "memory": "128Mi", "nvidia.com/gpu": "2"}
    else:
        assert "--entrypoint-num-gpus=2" in command.argv
        assert command.argv[-3:] == grant.stage.argv

    executor.fail_submit_reply = True
    with pytest.raises(ProtocolError) as error:
        backend.launch(grant)
    assert error.value.code == ErrorCode.EXECUTION_UNKNOWN
    backend = factory()
    with pytest.raises(ProtocolError) as error:
        backend.launch(grant)
    assert error.value.code == ErrorCode.EXECUTION_UNKNOWN and executor.submit_calls == 1
    lookup = ExecutionLookup(grant.invocation_key, FENCE)
    executor.state = "RUNNING"
    running = backend.reconcile(lookup)
    assert running.state == StageState.RUNNING and running.ref is not None
    assert backend.launch(grant).ref == running.ref and executor.submit_calls == 1
    lookup = replace(lookup, native_ref=running.ref)
    with pytest.raises(ProtocolError) as error:
        backend.cancel(running.ref, replace(FENCE, execution_fence=2))
    assert error.value.code == ErrorCode.EXECUTION_UNKNOWN
    cancellation = backend.cancel(running.ref, FENCE)
    assert cancellation.requested and cancellation.delivered
    if kind == "kubernetes":
        assert not cancellation.termination_confirmed
        executor.state = "SUSPENDED_DRAINED"
    else:
        assert cancellation.termination_confirmed
    terminal = backend.reconcile(lookup)
    assert terminal.state == StageState.CANCELLED and terminal.release_proof.tree_terminated
    assert backend.cancel(running.ref, FENCE).termination_confirmed


def test_ssh_reference_adapter_runs_real_remote_entrypoint_via_executor(
    tmp_path: Path, allocator: GangResourceAllocator,
) -> None:
    commands = []

    def executor(command: SchedulerCommand) -> CommandResult:
        commands.append(command)
        assert command.argv[:4] == ("ssh", "-o", "BatchMode=yes", "worker.example")
        reply = subprocess.run(shlex.split(command.argv[4]), input=command.stdin, capture_output=True,
                               text=True, timeout=5, check=False)
        return CommandResult(reply.returncode, reply.stdout, reply.stderr)

    backend = SSHComputeBackend("worker.example", state_dir=str(tmp_path / "remote"),
                                remote_python=sys.executable, executor=executor, allocator=allocator)
    lease = reserve(allocator, ResourceSpec(), "ssh")
    grant = grant_for("ssh", argv=(sys.executable, "-c", "import time; time.sleep(60)"), reservation=lease.ref)
    assert json.loads(backend.render_launch(grant).stdin)["payload"]["invocation_key"] == "ssh"
    assert not commands
    receipt = backend.launch(grant)
    lookup = ExecutionLookup(grant.invocation_key, FENCE, receipt.ref)
    try:
        wait_until(lambda: backend.reconcile(lookup), lambda row: row.state == StageState.RUNNING)
        assert backend.launch(grant) == receipt
        cancel = backend.cancel(receipt.ref, FENCE)
        assert cancel.requested and cancel.delivered and cancel.termination_confirmed
        terminal = backend.reconcile(lookup)
        assert terminal.state == StageState.CANCELLED and terminal.release_proof.tree_terminated
        release(allocator, lease, terminal.release_proof)
    finally:
        if allocator.reconcile(lease.ref).state != "RELEASED":
            backend.cancel(receipt.ref, FENCE)


TPU = ResourceSpec(topology="tpu", accelerator_vendor="GOOGLE_TPU", accelerator_count=4,
                   gang=2, tpu_slice="slice-0")
DDP = ResourceSpec(topology="2+2 DDP")


@pytest.mark.parametrize(("spec", "nodes", "resource"), [
    (DDP, 2, "--gpus-per-node=2"), (FOUR, 1, "--gpus-per-node=4"),
    (TPU, 2, "--gres=tpu:2"),
])
def test_slurm_gang_manifests_and_terminal_custody(
    tmp_path: Path, spec: ResourceSpec, nodes: int, resource: str,
) -> None:
    scheduler = FakeScheduler("slurm")
    backend = SlurmComputeBackend(tmp_path, cluster="cluster", tpu_gres="tpu",
                                  tpu_constraints={"slice-0": "tpu_slice_0"}, executor=scheduler)
    grant = grant_for("slurm-gang", spec)
    argv = backend.render_launch(grant).argv
    assert {f"--nodes={nodes}", resource}.issubset(argv)
    if spec == TPU:
        assert "--constraint=tpu_slice_0" in argv
    launch = backend.launch(grant)
    lookup = ExecutionLookup(grant.invocation_key, FENCE, launch.ref)
    scheduler.state = "COMPLETING"
    assert backend.reconcile(lookup).release_proof is None
    cancelled = backend.cancel(launch.ref, FENCE)
    assert cancelled.delivered and cancelled.termination_confirmed
    assert backend.reconcile(lookup).state == StageState.CANCELLED


def test_cluster_job_uses_the_vendor_of_a_vendor_neutral_lease(tmp_path: Path) -> None:
    allocator = GangResourceAllocator(SimulatedAcceleratorProvider("AMD_ROCM"))
    try:
        lease = reserve(allocator, FOUR, "rocm")
        grant = grant_for("cluster-vendor", FOUR, reservation=lease.ref)
        slurm = SlurmComputeBackend(tmp_path, allocator=allocator, gpu_types={"AMD_ROCM": "mi300x"})
        assert "--gpus-per-node=mi300x:4" in slurm.render_launch(grant).argv
        kubernetes = KubernetesComputeBackend(tmp_path, image="stage:1", allocator=allocator)
        job = json.loads(kubernetes.render_launch(grant).stdin)
        resources = job["spec"]["template"]["spec"]["containers"][0]["resources"]
        assert resources["limits"] == {"cpu": "1", "amd.com/gpu": "4"}
        ray = RayComputeBackend(tmp_path, address="http://scheduler.invalid", allocator=allocator,
                                gang_state_dir=tmp_path / "shared", hardware_resources={"AMD_ROCM": "rocm"})
        config = json.loads(urlsafe_b64decode(ray.render_launch(grant).argv[-1]))
        assert config["bundles"] == [{"CPU": 1, "GPU": 4, "rocm": 0.001}]
        release(allocator, lease)
    finally:
        allocator.close()


@pytest.mark.parametrize(("spec", "limits"), [
    (DDP, [{"nvidia.com/gpu": "2"}] * 2),
    (FOUR, [{"nvidia.com/gpu": "4"}]),
    (TPU, [{"google.com/tpu": "2"}] * 2),
])
def test_kubernetes_volcano_gang_lifecycle(
    tmp_path: Path, spec: ResourceSpec, limits: list[dict[str, str]],
) -> None:
    scheduler = SimpleNamespace(name=None, phase="Pending", pods=[], submits=0)

    def execute(command: SchedulerCommand) -> CommandResult:
        argv = command.argv
        if "create" in argv:
            data = json.loads(command.stdin)
            if data["kind"] == "Command":
                assert data["action"] == "AbortJob"
                assert data["target"]["uid"] == "uid-1"
                scheduler.phase = "Aborted"
                return CommandResult(0)
            scheduler.name = data["metadata"]["name"]
            scheduler.submits += 1
            raise subprocess.TimeoutExpired("kubectl", 1)
        if "pods" in argv:
            return CommandResult(0, json.dumps({"items": scheduler.pods}))
        assert "jobs.batch.volcano.sh" in argv
        return CommandResult(0, json.dumps({"metadata": {"name": scheduler.name, "uid": "uid-1"},
                                            "status": {"state": {"phase": scheduler.phase}}}))

    def connect() -> KubernetesComputeBackend:
        return KubernetesComputeBackend(tmp_path, image="stage:1", volcano_queue="compute",
                                        tpu_selectors={"slice-0": {"tpu-slice": "slice-0"}},
                                        executor=execute)

    backend = connect()
    grant = grant_for("kubernetes-gang", spec, timeout=90)
    manifest = json.loads(backend.render_launch(grant).stdin)
    tasks = manifest["spec"]["tasks"]
    assert manifest["apiVersion"] == "batch.volcano.sh/v1alpha1"
    assert manifest["spec"]["minAvailable"] == len(limits) == len(tasks)
    for rank, (task, expected) in enumerate(zip(tasks, limits, strict=True)):
        pod = task["template"]["spec"]
        container = pod["containers"][0]
        assert dict(container["resources"]["limits"]) == {"cpu": "1", **expected}
        assert container["env"][-1] == {"name": "LOOPLAB_NODE_RANK", "value": str(rank)}
        assert pod["activeDeadlineSeconds"] == 90
        assert pod["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
        if spec == TPU:
            assert pod["nodeSelector"] == {"tpu-slice": "slice-0"}
    with pytest.raises(ProtocolError) as error:
        backend.launch(grant)
    assert error.value.code == ErrorCode.EXECUTION_UNKNOWN
    backend = connect()
    lookup = ExecutionLookup(grant.invocation_key, FENCE)
    assert backend.reconcile(lookup).state == StageState.STARTING
    scheduler.phase = "Running"
    running = backend.reconcile(lookup)
    assert running.state == StageState.RUNNING and running.ref is not None
    assert backend.launch(grant).ref == running.ref and scheduler.submits == 1
    scheduler.pods = [{"metadata": {"ownerReferences": [{"uid": "uid-1"}]}, "status": {"phase": "Running"}}]
    cancel = backend.cancel(running.ref, FENCE)
    assert cancel.delivered and not cancel.termination_confirmed
    scheduler.pods[0]["status"]["phase"] = "Failed"
    finished = backend.reconcile(lookup)
    assert finished.state == StageState.CANCELLED and finished.release_proof.tree_terminated


@pytest.mark.parametrize(("spec", "resource", "widths"), [
    (DDP, "GPU", (2, 2)), (FOUR, "GPU", (4,)), (TPU, "TPU", (2, 2)),
])
def test_ray_gang_requires_rank_drain_evidence(
    tmp_path: Path, spec: ResourceSpec, resource: str, widths: tuple[int, ...],
) -> None:
    scheduler = FakeScheduler("ray")
    gang_dir = tmp_path / "shared"
    backend = RayComputeBackend(tmp_path, address="http://scheduler.invalid", executor=scheduler,
                               gang_state_dir=gang_dir, hardware_resources={"slice-0": "tpu_slice_0"})
    grant = grant_for("ray-gang", spec, argv=("python", "train.py", "literal; value"))
    command = backend.render_launch(grant)
    config = json.loads(urlsafe_b64decode(command.argv[-1]))
    assert config["argv"] == list(grant.stage.argv)
    assert tuple(bundle[resource] for bundle in config["bundles"]) == widths
    assert config["strategy"] == ("STRICT_SPREAD" if len(widths) > 1 else "STRICT_PACK")
    if spec == TPU:
        assert {bundle["tpu_slice_0"] for bundle in config["bundles"]} == {0.001}
    launch = backend.launch(grant)
    lookup = ExecutionLookup(grant.invocation_key, FENCE, launch.ref)
    scheduler.state = "RUNNING"
    assert backend.reconcile(lookup).state == StageState.STARTING
    directory = gang_dir / config["name"]
    directory.mkdir()
    (directory / "running.json").write_text("{}")
    assert backend.reconcile(lookup).state == StageState.RUNNING
    cancel = backend.cancel(launch.ref, FENCE)
    assert cancel.delivered and not cancel.termination_confirmed
    assert (directory / "cancel.json").is_file()
    scheduler.state = "CANCELLED"
    assert backend.reconcile(lookup).state == StageState.UNKNOWN
    (directory / "terminal.json").write_text(json.dumps({
        "state": StageState.CANCELLED, "name": config["name"], "exit_code": None, "never_spawned": False,
    }))
    observation = backend.reconcile(lookup)
    assert observation.state == StageState.CANCELLED and observation.release_proof.tree_terminated


def test_ray_gang_runner_drains_workers_before_publishing_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = FakeScheduler("ray")
    backend = RayComputeBackend(tmp_path, address="http://scheduler.invalid", executor=scheduler,
                               gang_state_dir=tmp_path / "shared")
    script = (
        "import os,pathlib,sys,time; "
        "rank=os.environ['LOOPLAB_NODE_RANK']; "
        "pathlib.Path(sys.argv[1],rank).write_text(str(os.getpid())); time.sleep(60)"
    )
    grant = grant_for("ray-driver", DDP, argv=(sys.executable, "-c", script, str(tmp_path)))
    config = json.loads(urlsafe_b64decode(backend.render_launch(grant).argv[-1]))
    receipt = backend.launch(grant)
    scheduler.state = "RUNNING"
    ready = Future()
    ready.set_result(True)
    group = SimpleNamespace(ready=lambda: ready, removed=False)
    placements = []

    def placement_group(bundles: list[dict[str, int]], strategy: str) -> SimpleNamespace:
        assert bundles == [{"CPU": 1, "GPU": 2}] * 2 and strategy == "STRICT_SPREAD"
        return group

    def ray_wait(pending: list[Future[_T]], timeout: float) -> tuple[list[Future[_T]], list[Future[_T]]]:
        done, remaining = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
        return list(done), list(remaining)

    with ThreadPoolExecutor(max_workers=3) as executor:
        def remote(**settings: int) -> Callable[[Callable[..., object]], SimpleNamespace]:
            assert settings == {"max_retries": 0}

            def decorate(function: Callable[..., object]) -> SimpleNamespace:
                def options(
                    *, num_cpus: int, num_gpus: int, memory: int, resources: dict[str, int],
                    scheduling_strategy: SimpleNamespace,
                ) -> SimpleNamespace:
                    assert (num_cpus, num_gpus, memory, resources) == (1, 2, 0, {})
                    placements.append(scheduling_strategy.placement_group_bundle_index)
                    return SimpleNamespace(remote=lambda *args: executor.submit(function, *args))

                return SimpleNamespace(options=options)

            return decorate

        fake_ray = SimpleNamespace(init=lambda **_: None, get=Future.result, wait=ray_wait, remote=remote,
                                   get_runtime_context=lambda: SimpleNamespace(
                                       get_accelerator_ids=lambda: {"GPU": ["0", "1"]},
                                   ))
        fake_util = SimpleNamespace(
            get_node_ip_address=lambda: "127.0.0.1", placement_group=placement_group,
            placement_group_table=lambda pg: {"state": "REMOVED" if pg.removed else "CREATED"},
            remove_placement_group=lambda pg: setattr(pg, "removed", True),
        )
        fake_strategy = SimpleNamespace(PlacementGroupSchedulingStrategy=SimpleNamespace)
        monkeypatch.setitem(sys.modules, "ray", fake_ray)
        monkeypatch.setitem(sys.modules, "ray.util", fake_util)
        monkeypatch.setitem(sys.modules, "ray.util.scheduling_strategies", fake_strategy)
        driver = executor.submit(ray_gang._run, config)
        try:
            markers = [tmp_path / str(rank) for rank in range(2)]
            wait_until(lambda: all(marker.exists() and marker.read_text() for marker in markers))
            pids = [int(marker.read_text()) for marker in markers]
            assert placements == [0, 1]
            assert all(alive(pid) for pid in pids)
        finally:
            backend.cancel(receipt.ref, FENCE)
        assert driver.result(timeout=10) == 0 and group.removed
        assert not any(alive(pid) for pid in pids)
        observation = backend.reconcile(ExecutionLookup(grant.invocation_key, FENCE, receipt.ref))
        assert observation.state == StageState.CANCELLED and observation.release_proof.tree_terminated


@pytest.mark.parametrize(("spec", "vendor", "widths", "visibility"), [
    (DDP, "AMD_ROCM", (2, 2), "ROCR_VISIBLE_DEVICES"),
    (FOUR, "NVIDIA_GPU", (4,), "CUDA_VISIBLE_DEVICES"),
    (TPU, "GOOGLE_TPU", (2, 2), "TPU_VISIBLE_CHIPS"),
])
def test_ssh_gang_launch_lost_reply_and_cancel_reap(
    tmp_path: Path, spec: ResourceSpec, vendor: str, widths: tuple[int, ...], visibility: str,
) -> None:
    provider = SimulatedAcceleratorProvider(vendor, sum(widths), group_sizes=widths)

    class Inventory:
        def resources(self, pool: PoolRef) -> tuple[JSONMap, ...]:
            return tuple({**row, "node": row["group"]} if row["kind"] == "accelerator" else
                         {**row, "node": "group-0"} for row in provider.resources(pool))

    allocator = GangResourceAllocator(Inventory())
    launches = []

    def execute(command: SchedulerCommand) -> CommandResult:
        data = json.loads(command.stdin)
        node = command.argv[3]
        data["state_dir"] = str(tmp_path / node)
        result = subprocess.run(shlex.split(command.argv[4]), input=json.dumps(data), capture_output=True,
                                text=True, timeout=10, check=False)
        if data["method"] == "launch":
            launches.append(node)
            if node == "host-0":
                raise subprocess.TimeoutExpired("ssh", 1)
        return CommandResult(result.returncode, result.stdout, result.stderr)

    def connect() -> SSHComputeBackend:
        hosts = {f"group-{rank}": f"host-{rank}" for rank in range(len(widths))}
        return SSHComputeBackend("primary", hosts=hosts, coordinator_state_dir=tmp_path / "coordinator",
                                 remote_python=sys.executable, executor=execute, allocator=allocator)

    lease = reserve(allocator, spec, "ssh-gang")
    script = (
        "import os,pathlib,sys,time; "
        "rank=os.environ['LOOPLAB_NODE_RANK']; "
        "pathlib.Path(sys.argv[1],rank).write_text(os.environ[sys.argv[2]]); time.sleep(60)"
    )
    grant = grant_for("ssh-gang", spec, argv=(sys.executable, "-c", script, str(tmp_path), visibility),
                      reservation=lease.ref)
    receipt = None
    try:
        backend = connect()
        assert len(backend.render_gang_launch(grant)) == len(widths)
        with pytest.raises(ProtocolError) as error:
            backend.launch(grant)
        assert error.value.code == ErrorCode.EXECUTION_UNKNOWN
        backend = connect()
        lookup = ExecutionLookup(grant.invocation_key, FENCE)
        running = wait_until(lambda: backend.reconcile(lookup), lambda row: row.state == StageState.RUNNING)
        receipt = backend.launch(grant)
        assert receipt.ref == running.ref and sorted(launches) == [f"host-{i}" for i in range(len(widths))]
        for rank, expected in enumerate(widths):
            marker = tmp_path / str(rank)
            wait_until(marker.exists)
            assert len(marker.read_text().split(",")) == expected
        cancel = backend.cancel(running.ref, FENCE)
        assert cancel.delivered and cancel.termination_confirmed
        terminal = backend.reconcile(lookup)
        assert terminal.state == StageState.CANCELLED and terminal.release_proof.tree_terminated
        release(allocator, lease, terminal.release_proof)
    finally:
        if receipt is not None:
            backend.cancel(receipt.ref, FENCE)
        allocator.close()


@pytest.mark.parametrize(
    ("cvd", "nvd", "busy_stdout", "expected_uids"),
    [
        ("3", "void", "", ["GPU-3333"]),
        (None, "void", "", ["GPU-0000", "GPU-1111", "GPU-2222", "GPU-3333"]),
        ("0,-1,3", "all", "", ["GPU-0000"]),
        ("3,1", "void", "", ["GPU-3333", "GPU-1111"]),
        ("", "all", "", []),
        ("0,1,2,3", "void", "GPU-1111\nGPU-2222\n", ["GPU-0000", "GPU-3333"]),
        ("2,99,0", "all", "", ["GPU-2222"]),
    ],
)
def test_nvidia_gpu_provider_cvd_void_order_and_stop_at_negative(
    monkeypatch, cvd, nvd, busy_stdout, expected_uids
):
    from looplab.adapters.compute import accelerators as acc

    fake_smi = (
        "0, GPU-0000, NVIDIA SIM-GPU-80G, 81920\n"
        "1, GPU-1111, NVIDIA SIM-GPU-80G, 81920\n"
        "2, GPU-2222, NVIDIA SIM-GPU-80G, 81920\n"
        "3, GPU-3333, NVIDIA SIM-GPU-80G, 81920\n"
    )

    def fake_query(argv, *, missing=""):
        return busy_stdout if "compute-apps" in " ".join(argv) else fake_smi

    monkeypatch.setattr(acc, "_query", fake_query)
    if cvd is None:
        monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    else:
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", cvd)
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", nvd)

    devs = acc.NvidiaGPUProvider().devices()
    assert [d.binding_id for d in devs if not d.externally_busy] == expected_uids


def test_external_load_is_not_a_physical_inventory_revision(monkeypatch, tmp_path):
    devices = "".join(f"{i},GPU-{i},NVIDIA SIM-GPU-80G,81920\n" for i in range(4))
    occupied = ""
    monkeypatch.setattr(accelerators, "_query", lambda cmd, **kw: devices if "query-gpu" in cmd[1] else occupied)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1,2,3")
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", "all")
    provider = LocalInventoryProvider(accelerators.CPUProvider(32, 262144), (NvidiaGPUProvider(),))
    allocator = GangResourceAllocator(provider, database=tmp_path / "pool.sqlite")
    request = ResourceSpec(accelerator_count=2, gang=2, accelerator_model="SIM-GPU-80G")
    try:
        initial = allocator.inventory(POOL)
        a, b = [reserve(allocator, request, str(i)) for i in range(2)]
        occupied = "GPU-0,100\nGPU-1,101\n"
        assert initial.inventory_rev == allocator.inventory(POOL).inventory_rev
        assert [row["binding_id"] for row in allocator.leased_devices(b.ref)] == ["GPU-2", "GPU-3"]
        with pytest.raises(ProtocolError, match="in use"):
            allocator.leased_devices(a.ref)
        release(allocator, a)
        release(allocator, b)
        assert isinstance(allocator.plan(replace(request, exclusive=True), allocator.inventory(POOL)), NoPlacement)
        occupied += "GPU-2,102\nGPU-3,103\n"
        inventory = allocator.inventory(POOL)
        busy = [row for row in inventory.resources if row.get("externally_busy")]
        assert len(busy) == 4 and all(row["busy"] for row in busy)
        assert busy[0]["external_pids"] == (100,)
        assert isinstance(allocator.plan(request, inventory), NoPlacement)
    finally:
        allocator.close()
