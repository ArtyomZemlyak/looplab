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
def test_leader_crash_keeps_device_quarantined_until_all_rank_descendants_exit(tmp_path):
    script = tmp_path / "leader.py"
    script.write_text(
        "import json, os, subprocess, sys, time\n"
        "children = []\n"
        "for rank in range(4):\n"
        "    code = 'import os,time; os.setsid(); time.sleep(2.5)'\n"
        "    child = subprocess.Popen([sys.executable, '-c', code],\n"
        "        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "    children.append(child.pid)\n"
        "with open('ranks.json', 'w') as fh:\n"
        "    json.dump(children, fh)\n"
        "time.sleep(0.75)\n"
        "os._exit(17)\n", encoding="utf-8")
    result = run_command_eval([sys.executable, str(script)], str(tmp_path), 10,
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
