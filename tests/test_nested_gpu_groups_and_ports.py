import json
import socket
import sys

import pytest

from looplab.engine.resources import PerDeviceGpuAllocator
from looplab.harness.external_attempts import wrap_command
from looplab.runtime.sandbox import GpuPinUnenforceable, run_argv

GROUPS = [{"name": "left-arm", "count": 2, "ranks": 2},
          {"name": "right", "count": 2, "ranks": 2}]
ONE = [{"name": "single", "count": 1, "ranks": 1}]


def _allocator(tmp_path):
    return PerDeviceGpuAllocator(tmp_path / "gpu",
                                 inventory=[{"index": i, "uuid": f"GPU-{i}"} for i in range(10)])


def test_overlapping_leases_partition_uuids_and_ports(tmp_path):
    allocator = _allocator(tmp_path)
    with (allocator.acquire(count=4, gpu_groups=GROUPS) as first,
          allocator.acquire(count=4, gpu_groups=GROUPS) as second,
          allocator.acquire(count=1, gpu_groups=ONE) as third,
          allocator.acquire(count=1, gpu_groups=ONE) as fourth):
        all_devices = [uuid for lease in (first, second, third, fourth) for uuid in lease.physical_ids]
        ports = [v for lease in (first, second, third, fourth) for k, v in lease.group_env.items()
                 if k.endswith("_MASTER_PORT")]
        assert len(set(all_devices)) == 10
        assert len(set(ports)) == len(ports) == 6
        assert first.group_env["LOOPLAB_GROUP_LEFT_ARM_GPU_UUIDS"].split(",") == first.physical_ids[:2]
        assert first.group_env["LOOPLAB_GROUP_RIGHT_GPU_UUIDS"].split(",") == first.physical_ids[2:]
        assert first.group_env["LOOPLAB_GROUP_RIGHT_RANKS"] == "2"
        assert allocator.acquire(devices=["gpu-0"], fair=False) is None
    with allocator.acquire(count=1, gpu_groups=ONE, rendezvous_ports=[int(ports[0])]):
        pass


def test_invalid_layout_alias_and_rendezvous_roll_back(tmp_path):
    allocator = _allocator(tmp_path)
    with pytest.raises(GpuPinUnenforceable, match="sum"):
        allocator.acquire(count=3, gpu_groups=GROUPS)
    with pytest.raises(GpuPinUnenforceable, match="duplicate GPU group"):
        allocator.acquire(count=4, gpu_groups=[GROUPS[0], {**GROUPS[1], "name": "LEFT_ARM"}])
    with pytest.raises(GpuPinUnenforceable, match="twice"):
        allocator.acquire(devices=[0, "gpu-0"])
    with pytest.raises(GpuPinUnenforceable, match="legacy GPU mask"):
        allocator.acquire(devices=[0], legacy_mask="1")
    with pytest.raises(GpuPinUnenforceable, match="legacy GPU mask"):
        allocator.acquire(devices=[0, 1], legacy_mask="1,0")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with pytest.raises(GpuPinUnenforceable, match="bind failed"):
            allocator.acquire(count=1, gpu_groups=ONE, rendezvous_ports=[port])
    with allocator.acquire(count=1, gpu_groups=ONE, rendezvous_ports=[port]):
        with pytest.raises(GpuPinUnenforceable, match="reserved"):
            allocator.acquire(count=1, gpu_groups=ONE, rendezvous_ports=[port])
    with allocator.acquire(count=4, gpu_groups=GROUPS):
        pass


def test_wrap_exports_group_uuid_and_port_bindings(tmp_path):
    groups = [{"name": "left", "count": 1, "ranks": 1},
              {"name": "right", "count": 1, "ranks": 1}]
    code = ("import json,os; print(json.dumps({k:v for k,v in os.environ.items() "
            "if k.startswith('LOOPLAB_GROUP_')}))")
    row = wrap_command(
        name="groups", argv=[sys.executable, "-c", code], cwd=tmp_path,
        run_root=tmp_path / "runs", gpus="auto:2", gpu_groups=groups,
        allocator_factory=lambda path: PerDeviceGpuAllocator(path, inventory=[
            {"index": 0, "uuid": "GPU-a"}, {"index": 1, "uuid": "GPU-b"}]),
    )
    assert row["status"] == "succeeded"
    exported = json.loads(row["stdout_tail"])
    assert exported["LOOPLAB_GROUP_LEFT_GPU_UUIDS"] == "GPU-a"
    assert exported["LOOPLAB_GROUP_RIGHT_GPU_UUIDS"] == "GPU-b"
    assert int(exported["LOOPLAB_GROUP_LEFT_MASTER_PORT"]) > 0
    assert int(exported["LOOPLAB_GROUP_RIGHT_MASTER_PORT"]) > 0


def test_unkeyed_native_lease_supports_multiple_stages(tmp_path):
    allocator = _allocator(tmp_path)
    with allocator.acquire(count=1) as lease:
        for _ in range(2):
            rc, _out, err, timed_out = run_argv(
                [sys.executable, "-c", "pass"], str(tmp_path), 5,
                {"CUDA_VISIBLE_DEVICES": lease.cuda_visible_devices},
                process_ownership={}, on_spawn=lambda _proc: None,
            )
            assert (rc, timed_out) == (0, 0), err
