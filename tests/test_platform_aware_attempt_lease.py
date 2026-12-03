import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from looplab.engine.resources import PerDeviceGpuAllocator
from looplab.runtime import lease_supervisor, read_fence
from looplab.runtime.sandbox import GpuPinUnenforceable, run_argv

INVENTORY = [{"index": 0, "uuid": "GPU-fake"}]
ATTEMPT = {"count": 1, "attempt_id": "wrap:fit", "incarnation": 1, "fair": False}


def test_windows_keyed_wrap_fences_authority_race(tmp_path, monkeypatch):
    from test_r1_cross_shard_integration import (
        test_campaign_queue_preserves_launch_inputs_and_fences_prespawn_epoch_race as exercise,
    )

    # Keep the host's actual filesystem and locking APIs. Exercise the original
    # authority rotation, no-spawn marker, pool reacquisition and subsequent dispatch.
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "win32")
        exercise(tmp_path, patch)


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_local_keyed_lease_uses_native_spawn_and_fences_replay(tmp_path, monkeypatch, platform):
    allocator = PerDeviceGpuAllocator(tmp_path / "pool", inventory=INVENTORY)
    marker = tmp_path / "spawned"
    command = [sys.executable, "-c",
               "from pathlib import Path; import sys; Path(sys.argv[1]).touch()", str(marker)]
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", platform)
        with allocator.acquire(**ATTEMPT) as lease:
            assert not lease.adopted
            env = {"CUDA_VISIBLE_DEVICES": lease.cuda_visible_devices}
            assert run_argv(command, str(tmp_path), 10, env=env, gpu_lease=lease)[0] == 0
            assert marker.is_file()
            marker.unlink()
            assert run_argv(command, str(tmp_path), 10, env=env, gpu_lease=lease)[0] == -1
        with allocator.acquire(**ATTEMPT) as replay:
            assert replay.adopted
            assert replay.observation["status"] == "unknown"
            with pytest.raises(ValueError, match="spawn authority"):
                lease_supervisor.launch_local(replay, command, {}, os.environ, subprocess.Popen)
        with allocator.acquire(count=1, fair=False):
            pass
    assert not marker.exists()


@pytest.mark.parametrize(("field", "value", "error"), [
    ("incarnation", 2, "identity conflicts"),
    ("incarnation", True, "identity conflicts"),
    ("attempt_id", "wrap:different", "identity conflicts"),
    ("devices", [{"index": 0, "uuid": "GPU-other"}], "device evidence"),
    ("group_env", {"CUDA_VISIBLE_DEVICES": "GPU-other"}, "group evidence"),
])
def test_existing_lease_rejects_mismatched_evidence(tmp_path, monkeypatch, field, value, error):
    allocator = PerDeviceGpuAllocator(tmp_path / "pool", inventory=INVENTORY)
    with allocator.acquire(**ATTEMPT) as lease:
        row = {"status": "exited", **lease._identity, field: value}
        lease._record_path.write_text(json.dumps(row), encoding="utf-8")

    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "win32")
        with pytest.raises(GpuPinUnenforceable, match=error):
            allocator.acquire(**ATTEMPT)
        with allocator.acquire(count=1, fair=False):
            pass


def test_corrupt_supervisor_marker_quarantines_device(tmp_path):
    allocator = PerDeviceGpuAllocator(tmp_path / "pool", inventory=INVENTORY)
    with allocator.acquire(count=1, fair=False):
        marker = allocator._device_path(INVENTORY[0]["uuid"]).with_suffix(".supervisor")
        marker.write_bytes(b"\xff")
    assert allocator.acquire(count=1, fair=False) is None
    marker.unlink()
    with allocator.acquire(count=1, fair=False):
        pass


@pytest.mark.parametrize("restart", [False, True])
def test_repairs_non_utf8_fence(tmp_path, restart):
    source = tmp_path / "source"
    source.mkdir()
    fence = read_fence.install(tmp_path, roots=[source], allow=(), policy="deny")
    assert fence is not None
    target = Path(fence) / "sitecustomize.py"
    original = target.read_bytes()
    target.chmod(0o600)
    target.write_bytes(b"\xff")
    if restart:
        assert read_fence.install(tmp_path, roots=[source], allow=(), policy="deny") == fence
    else:
        assert "repaired before this launch" in read_fence.reassert(fence)
    assert target.read_bytes() == original



def test_failed_global_lock_does_not_leave_fifo_ticket(tmp_path, monkeypatch):
    from looplab.engine import resources

    path = tmp_path / "pool"
    allocator = PerDeviceGpuAllocator(path, inventory=INVENTORY)

    def fail_global(_path, **_kwargs):
        raise GpuPinUnenforceable("allocation lock failed")

    with monkeypatch.context() as patch:
        patch.setattr(resources, "_try_acquire_gpu_host_lease", fail_global)
        with pytest.raises(GpuPinUnenforceable, match="allocation lock failed"):
            allocator.acquire(count=1)
    peer = PerDeviceGpuAllocator(path, inventory=INVENTORY)
    try:
        lease = peer.acquire(count=1)
        assert lease is not None
        lease.release()
    finally:
        peer.cancel_pending()
        allocator.cancel_pending()
