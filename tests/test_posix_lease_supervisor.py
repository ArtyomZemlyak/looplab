import os
import signal
import subprocess
import sys
import time

import pytest

from looplab.engine.resources import PerDeviceGpuAllocator
from looplab.runtime import lease_supervisor
from looplab.runtime.sandbox import GpuPinUnenforceable

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper and /proc")
INVENTORY = [{"index": 0, "uuid": "GPU-fake"}]


def _eventually(fn):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.03)
    pytest.fail("condition did not become true")


def test_cli_sigkill_adopts_setsid_grandchildren_without_double_spawn(tmp_path, monkeypatch):
    holder_code = """
import os, subprocess, sys
from pathlib import Path
from looplab.engine.resources import PerDeviceGpuAllocator
from looplab.runtime import lease_supervisor
root = Path(sys.argv[1])
with PerDeviceGpuAllocator(root / 'gpu', inventory=[{'index': 0, 'uuid': 'GPU-fake'}]).acquire(
    count=1, attempt_id='test', incarnation=1, fair=False,
    gpu_groups=[{'name': 'rank', 'count': 1, 'ranks': 2}]
) as lease:
    rank = "from pathlib import Path; import sys,time; Path(sys.argv[1]).touch(); exec('while not Path(sys.argv[2]).exists(): time.sleep(0.03)')"
    leader = "import subprocess,sys; [subprocess.Popen([sys.executable,'-c',sys.argv[1],x,'stop'],start_new_session=True) for x in ('rank1','rank2')]"
    proc = lease_supervisor.launch(lease, [sys.executable, '-c', leader, rank],
        dict(cwd=root, start_new_session=True), os.environ, subprocess.Popen)
    proc.wait()
"""
    holder = subprocess.Popen([sys.executable, "-c", holder_code, str(tmp_path)])
    allocator = PerDeviceGpuAllocator(tmp_path / "gpu", inventory=[
        *INVENTORY, {"index": 1, "uuid": "GPU-fake2"},
    ])
    groups = [{"name": "rank", "count": 1, "ranks": 2}]
    attempt = {"count": 1, "attempt_id": "test", "incarnation": 1, "fair": False,
               "gpu_groups": groups}
    try:
        _eventually(lambda: (tmp_path / "rank1").exists() and (tmp_path / "rank2").exists())
        holder.kill()
        holder.wait(timeout=5)
        assert holder.returncode == -signal.SIGKILL
        assert allocator.acquire(devices=[0], fair=False) is None
        with allocator.acquire(**attempt) as adopted:
            assert adopted.adopted
            assert adopted.observation["status"] == "running"
            assert adopted.observation["root_starttime"] > 0
            port = int(adopted.group_env["LOOPLAB_GROUP_RANK_MASTER_PORT"])
            with pytest.raises(GpuPinUnenforceable, match="reserved"):
                allocator.acquire(devices=[1], fair=False, gpu_groups=groups,
                                  rendezvous_ports=[port])
            with pytest.raises(ValueError, match="spawn authority"):
                lease_supervisor.launch(adopted, [], {}, os.environ, subprocess.Popen)
        with monkeypatch.context() as patch:
            def unreadable(_pid):
                raise PermissionError("/proc unavailable")

            patch.setattr(lease_supervisor, "process_identity", unreadable)
            observation = allocator.acquire(**attempt)
            assert observation.observation["status"] == "unknown"
            assert observation.observation["reason"] == "process_identity_unavailable"
            assert allocator.acquire(devices=[0], fair=False) is None
    finally:
        (tmp_path / "stop").touch()
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)
    with _eventually(lambda: allocator.acquire(devices=[0], fair=False)):
        pass
    with allocator.acquire(devices=[1], fair=False, gpu_groups=groups, rendezvous_ports=[port]):
        pass
    assert allocator.acquire(**attempt).observation["status"] == "exited"


def test_unreadable_identity_quarantines_even_without_flock(tmp_path, monkeypatch):
    allocator = PerDeviceGpuAllocator(tmp_path / "gpu", inventory=INVENTORY)
    with allocator.acquire(count=1, fair=False, attempt_id="manual", incarnation=1) as lease:
        path = lease._resource_paths[0].with_suffix(".supervisor")
        record = lease._record_path
        path.write_text(record.name)
        lease_supervisor.write_record(record, {"status": "running", "pid": 42, "starttime": 12})

    def unreadable(_pid):
        raise PermissionError("/proc unavailable")

    monkeypatch.setattr(lease_supervisor, "process_identity", unreadable)
    assert allocator.acquire(count=1, fair=False) is None
    lease_supervisor.write_record(record, {"status": "exited"})
    with allocator.acquire(count=1, fair=False):
        pass
