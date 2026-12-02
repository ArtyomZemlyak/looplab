"""Cross-process physical-UUID allocation without live GPU hardware."""
from __future__ import annotations

import json
import selectors
import subprocess
import sys
import time

import pytest

from looplab.engine.resources import PerDeviceGpuAllocator
from looplab.runtime.sandbox import GpuPinUnenforceable
from tests._posix_gates import FLOCK
from tests._host_fixture import directory_link

_INVENTORY = [{"index": index, "uuid": f"GPU-fake-{index}"} for index in range(4)]
_WORKER = r"""
import json, sys, time
from looplab.engine.resources import PerDeviceGpuAllocator
inventory = [{"index": i, "uuid": f"GPU-fake-{i}"} for i in range(4)]
allocator = PerDeviceGpuAllocator(sys.argv[1], inventory=inventory)
devices = sys.argv[2:]
deadline = time.monotonic() + 10
lease = None
while lease is None and time.monotonic() < deadline:
    lease = allocator.acquire(devices=devices)
    if lease is None:
        time.sleep(0.02)
print(json.dumps({"devices": lease.physical_ids if lease else None, "pid": __import__("os").getpid()}), flush=True)
time.sleep(30)
"""


def _worker(lease_path, *devices):
    return subprocess.Popen([sys.executable, "-c", _WORKER, str(lease_path), *devices],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _read_json(proc, timeout=5):
    ready = selectors.DefaultSelector()
    ready.register(proc.stdout, selectors.EVENT_READ)
    assert ready.select(timeout), f"worker {proc.pid} produced no receipt: {proc.stderr.read()}"
    return json.loads(proc.stdout.readline())


def _stop(procs):
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
    for proc in procs:
        proc.wait(timeout=5)


@FLOCK
def test_four_independent_single_gpu_processes_overlap_without_collision(tmp_path):
    lease = tmp_path / "pool.lock"
    workers = [_worker(lease, str(index)) for index in range(4)]
    fifth = None
    try:
        rows = [_read_json(proc) for proc in workers]
        assert all(row["devices"] for row in rows)
        assert {row["devices"][0] for row in rows} == {f"GPU-fake-{i}" for i in range(4)}
        assert all(proc.poll() is None for proc in workers), "four holders did not overlap"
        fifth = _worker(lease, "0")
        time.sleep(0.15)
        assert fifth.poll() is None, "the fifth request did not wait for a device"
        _stop(workers)
        assert _read_json(fifth)["devices"] == ["GPU-fake-0"]
    finally:
        _stop([*workers, fifth] if fifth is not None else workers)


@FLOCK
def test_ordinal_and_uuid_aliases_cannot_double_book_same_card(tmp_path):
    lease = tmp_path / "pool.lock"
    first = PerDeviceGpuAllocator(lease, inventory=_INVENTORY)
    second = PerDeviceGpuAllocator(lease, inventory=_INVENTORY)
    owned = first.acquire(devices=["0"])
    assert owned is not None
    assert second.acquire(devices=["GPU-fake-0"]) is None
    owned.release()
    aliased = second.acquire(devices=["GPU-fake-0"])
    assert aliased is not None and aliased.physical_ids == ["GPU-fake-0"]
    aliased.release()


@FLOCK
def test_two_by_two_and_all_four_requests_acquire_atomically_without_starvation(tmp_path):
    lease = tmp_path / "pool.lock"
    first = PerDeviceGpuAllocator(lease, inventory=_INVENTORY)
    second = PerDeviceGpuAllocator(lease, inventory=_INVENTORY)
    barrier = PerDeviceGpuAllocator(lease, inventory=_INVENTORY)
    left = first.acquire(devices=["0", "1"])
    right = second.acquire(devices=["2", "3"])
    assert left is not None and right is not None
    assert barrier.acquire(count=4) is None
    left.release()
    right.release()
    whole = None
    for _ in range(4):
        whole = barrier.acquire(count=4)
        if whole is not None:
            break
    assert whole is not None and len(whole.physical_ids) == 4
    whole.release()
    from looplab.engine.resources import _release_gpu_host_lease, _try_acquire_gpu_host_lease

    legacy = _try_acquire_gpu_host_lease(lease)
    assert legacy is not None
    assert barrier.acquire(count=1) is None, "exclusive legacy mode did not exclude UUID leases"
    _release_gpu_host_lease(legacy)
    after_legacy = barrier.acquire(count=1)
    assert after_legacy is not None
    after_legacy.release()


@FLOCK
def test_crash_releases_only_owned_device_and_unknown_identity_fails_closed(tmp_path):
    lease = tmp_path / "pool.lock"
    first = _worker(lease, "0")
    second = _worker(lease, "1")
    try:
        assert _read_json(first)["devices"] == ["GPU-fake-0"]
        assert _read_json(second)["devices"] == ["GPU-fake-1"]
        first.kill()
        first.wait(timeout=5)
        allocator = PerDeviceGpuAllocator(lease, inventory=_INVENTORY)
        recovered = allocator.acquire(devices=["0"])
        assert recovered is not None, "the crashed owner's device was not released"
        assert allocator.acquire(devices=["1"]) is None, "a live neighbour lost its device"
        recovered.release()
        second.kill()
        second.wait(timeout=5)
        recovered = allocator.acquire(devices=["1"])
        assert recovered is not None
        recovered.release()
        with pytest.raises(GpuPinUnenforceable, match="unknown physical GPU"):
            allocator.acquire(devices=["GPU-does-not-exist"])
    finally:
        _stop([first, second])


@FLOCK
def test_disjoint_holders_keep_run_identity_for_release_gates(tmp_path, monkeypatch):
    from looplab.engine import gpu_queue
    from looplab.engine import resources

    lease = tmp_path / "pool.lock"
    monkeypatch.setattr(resources, "default_gpu_host_lease_path", lambda: lease)
    first = PerDeviceGpuAllocator(lease, inventory=_INVENTORY)
    second = PerDeviceGpuAllocator(lease, inventory=_INVENTORY)
    run_a, run_b = tmp_path / "run-a", tmp_path / "run-b"
    owned_a = first.acquire(devices=["0"])
    owned_b = second.acquire(devices=["1"])
    gpu_queue.write_holder(lease, run_dir=run_a)
    gpu_queue.write_holder(lease, run_dir=run_b)
    assert gpu_queue.queue_status(lease)["lease_held"] is True
    assert gpu_queue._holds_lease(run_a) is True and gpu_queue._holds_lease(run_b) is True
    owned_a.release()
    gpu_queue.clear_holder(lease, run_dir=run_a)
    assert gpu_queue._holds_lease(run_a) is False
    assert gpu_queue._holds_lease(run_b) is True
    owned_b.release()
    gpu_queue.clear_holder(lease, run_dir=run_b)
    assert gpu_queue._holds_lease(run_b) is False


def test_unavailable_fifo_does_not_block_safe_unordered_allocation(tmp_path, monkeypatch):
    from looplab.engine.gpu_queue import GpuQueueTicket

    monkeypatch.setattr(GpuQueueTicket, "ensure", lambda self: False)
    allocator = PerDeviceGpuAllocator(tmp_path / "pool", inventory=[{"index": 0, "uuid": "GPU-fake"}])
    lease = allocator.acquire(count=1)
    assert lease is not None
    lease.release()


def test_explicit_cpu_visibility_skips_the_physical_inventory_probe(monkeypatch):
    from looplab.engine import resources

    def unexpected(*args, **kwargs):
        pytest.fail("explicit CPU-only visibility must not probe Nvidia hardware")

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    monkeypatch.setattr(resources, "query_nvidia_smi", unexpected)
    assert resources.physical_gpu_identities() == []


def test_allocator_refuses_symlinked_open_mode_or_foreign_devices_directory(tmp_path, monkeypatch):
    """P1-06 regression: `.devices` must be a plain 0700 directory owned by current UID, opened via
    `O_NOFOLLOW` directory descriptor; symlinked or world-writable `.devices` fail closed."""
    import os
    from looplab.runtime.sandbox import GpuPinUnenforceable

    outside = tmp_path / "outside_locks"
    outside.mkdir()

    # 1. Symlinked `<lease>.devices` -> outside directory
    lease_sym = tmp_path / "pool_sym.lock"
    directory_link(tmp_path / "pool_sym.lock.devices", outside)
    alloc_sym = PerDeviceGpuAllocator(lease_sym, inventory=[{"index": 0, "uuid": "GPU-fake-0"}])
    with pytest.raises(GpuPinUnenforceable, match="plain directory"):
        alloc_sym.acquire(devices=["0"], fair=False)
    assert list(outside.iterdir()) == []

    # 2. Loose mode bits (`0o777`) on `<lease>.devices` -> fail closed
    if os.name != "nt":
        lease_open = tmp_path / "pool_open.lock"
        dev_open = tmp_path / "pool_open.lock.devices"
        dev_open.mkdir(mode=0o700)
        os.chmod(dev_open, 0o777)
        alloc_open = PerDeviceGpuAllocator(lease_open, inventory=[{"index": 0, "uuid": "GPU-fake-0"}])
        with pytest.raises(GpuPinUnenforceable, match="open to other users"):
            alloc_open.acquire(devices=["0"], fair=False)

        # 3. Foreign owner UID -> fail closed
        lease_uid = tmp_path / "pool_uid.lock"
        dev_uid = tmp_path / "pool_uid.lock.devices"
        dev_uid.mkdir(mode=0o700)
        monkeypatch.setattr(os, "geteuid", lambda: os.stat(dev_uid).st_uid + 1000)
        alloc_uid = PerDeviceGpuAllocator(lease_uid, inventory=[{"index": 0, "uuid": "GPU-fake-0"}])
        with pytest.raises(GpuPinUnenforceable, match="belongs to uid"):
            alloc_uid.acquire(devices=["0"], fair=False)
