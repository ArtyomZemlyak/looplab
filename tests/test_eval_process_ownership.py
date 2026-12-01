"""GPU ownership ends only after the evaluator's recorded process identities exit."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

from looplab.engine.resources import ResourceSchedulingMixin
from looplab.runtime.command_eval import run_command_eval
from looplab.runtime.sandbox import process_ownership_alive
from tests._posix_gates import PROCESS_GROUPS, PROCFS


class _Pool(ResourceSchedulingMixin):
    def __init__(self, lease_path: Path):
        self._gpu_ids = [0, 1, 2, 3]
        self._gpu_physical_ids = {gpu: str(gpu) for gpu in self._gpu_ids}
        self._gpu_mem = {}
        self._free_gpus = list(self._gpu_ids)
        self._gpu_host_lease_path = lease_path
        self._gpu_host_lease_handle = None
        self._gpu_lock = threading.Lock()
        self._gpu_condition = threading.Condition(self._gpu_lock)
        self._gpu_epoch = 0
        self._eval_gpu_reservations = {}


@PROCESS_GROUPS
@PROCFS
def test_leader_crash_keeps_device_quarantined_until_all_rank_descendants_exit(
        tmp_path, monkeypatch):
    from looplab.runtime import sandbox

    script = tmp_path / "leader.py"
    rank_script = tmp_path / "rank.py"
    rank_script.write_text(
        "import os, time\n"
        "from pathlib import Path\n"
        "os.setsid()\n"
        "Path(f'detached-{os.getpid()}').touch()\n"
        "deadline = time.monotonic() + 30\n"
        "while not Path('release-ranks').exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n", encoding="utf-8")
    script.write_text(
        "import json, os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "children = [subprocess.Popen([sys.executable, 'rank.py'], stdout=subprocess.DEVNULL,\n"
        "                             stderr=subprocess.DEVNULL).pid for rank in range(4)]\n"
        "Path('ranks.json').write_text(json.dumps(children))\n"
        "deadline = time.monotonic() + 15\n"
        "while time.monotonic() < deadline:\n"
        "    if Path('owner-observed').exists() and all(\n"
        "            Path(f'detached-{pid}').exists() for pid in children):\n"
        "        os._exit(17)\n"
        "    time.sleep(0.02)\n"
        "os._exit(23)\n", encoding="utf-8")
    real_track = sandbox._track_process_ownership

    def track(leader, record):
        real_track(leader, record)
        if record is not None and len(record.get("descendants", [])) >= 4:
            (tmp_path / "owner-observed").touch()

    monkeypatch.setattr(sandbox, "_track_process_ownership", track)
    try:
        result = run_command_eval([sys.executable, str(script)], str(tmp_path), 20,
                                  {"kind": "stdout_json"})
        assert result.exit_code == 17
        ownership = result.process_ownership
        rank_pids = set(json.loads((tmp_path / "ranks.json").read_text()))
        assert {row["pid"] for row in ownership["descendants"]} == rank_pids
        assert process_ownership_alive(ownership) is True

        pool = _Pool(tmp_path / "gpu.lock")
        assert pool._acquire_gpus(4) == [0, 1, 2, 3]
        pool._register_eval_resource_reservation(0, 0, {"gpu_ids": [0, 1, 2, 3]})
        assert pool._quarantine_eval_devices(0, 0, ownership) is True
        pool._settle_eval_resource_reservation(0, 0, {"gpu_ids": [0, 1, 2, 3]})
        assert pool._free_gpus == []
        assert pool._gpu_host_lease_handle is not None
        assert pool._eval_gpu_reservations[(0, 0)]["settlement_pending"] is True
    finally:
        (tmp_path / "release-ranks").touch()

    deadline = time.monotonic() + 10
    while ((pool._free_gpus != [0, 1, 2, 3] or pool._gpu_host_lease_handle is not None)
           and time.monotonic() < deadline):
        time.sleep(0.05)
    assert pool._free_gpus == [0, 1, 2, 3]
    assert pool._gpu_host_lease_handle is None
    assert (0, 0) not in pool._eval_gpu_reservations
    assert process_ownership_alive(ownership) is False


def test_pid_probe_uncertainty_stays_quarantined_and_recycled_identity_does_not(monkeypatch):
    from looplab.runtime import sandbox

    ownership = {"supported": True, "enumeration_incomplete": False,
                 "descendants": [{"pid": 123, "starttime": 456}]}
    monkeypatch.setattr(sandbox, "_owned_process_alive", lambda pid, start: None)
    assert process_ownership_alive(ownership) is True
    monkeypatch.setattr(sandbox, "_owned_process_alive", lambda pid, start: False)
    assert process_ownership_alive(ownership) is False
