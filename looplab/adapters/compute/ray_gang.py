"""Ray Jobs entrypoint for gang allocation and process-tree custody."""

from __future__ import annotations

from base64 import urlsafe_b64decode
import json
from pathlib import Path
import sys
import time
from types import ModuleType

from looplab.protocol.dto import (
    BoundaryRef, ExecutionFence, ExecutionGrant, ExecutionLookup, ReservationRef,
    ResourceSpec, StageSpec, StageState, content_digest,
)

from .accelerators import AcceleratorVendor
from .local_process import LocalProcessBackend, _read, _write


def _stopping(directory: Path) -> bool:
    return (directory / "cancel.json").exists() or (directory / "stop.json").exists()


def _run_rank(config: dict, rank: int) -> tuple[StageState, int | None, bool]:
    import ray
    from ray.util import get_node_ip_address

    directory = Path(config["directory"])
    head = directory / "head.json"
    if rank == 0:
        _write(head, {"address": get_node_ip_address()})
    while not _stopping(directory):
        if address := _read(head):
            break
        time.sleep(0.1)
    else:
        return StageState.CANCELLED, None, True

    bundle = config["bundles"][rank]
    vendor = AcceleratorVendor(config["vendor"])
    device_key = "TPU" if vendor == AcceleratorVendor.GOOGLE_TPU else "GPU"
    count = bundle.get(device_key, 0)
    ids = ray.get_runtime_context().get_accelerator_ids().get(device_key, ())
    if len(ids) != count:
        raise RuntimeError("Ray did not assign the requested devices")
    devices = tuple({"node": "local", "vendor": vendor, "binding_id": item} for item in ids)
    request = ResourceSpec(
        cpu_cores=bundle.get("CPU", 0), ram_mib=bundle.get("memory", 0) // 2**20,
        accelerator_vendor=vendor if count else None, accelerator_count=count,
    )
    stage = StageSpec("rank", "train", tuple(config["argv"]), resources=request,
                      env=dict(config.get("env") or {}))
    key = f'{config["name"]}:{rank}'
    fence = ExecutionFence(config["name"], 1)
    grant = ExecutionGrant(key, content_digest(stage), fence, ReservationRef(key), BoundaryRef(key), stage)
    backend = LocalProcessBackend(directory / f"rank-{rank}")
    launch = backend._launch(grant, assigned_devices=devices, rank_environment={
        "LOOPLAB_NODE_COUNT": str(len(config["bundles"])),
        "LOOPLAB_NODE_RANK": str(rank),
        "LOOPLAB_HEAD_HOST": address["address"],
    })
    lookup = ExecutionLookup(key, fence, launch.ref)
    while True:
        if _stopping(directory):
            backend.cancel(launch.ref, fence)
        observation = backend.reconcile(lookup)
        if observation.release_proof:
            return observation.state, observation.exit_code, observation.release_proof.never_spawned
        if observation.state == StageState.UNKNOWN:
            raise RuntimeError("Ray rank lost process custody")
        time.sleep(0.1)


def _wait_ready(ray: ModuleType, ready: object, directory: Path, deadline: float | None) -> bool:
    while not _stopping(directory):
        if deadline is not None and time.monotonic() >= deadline:
            _write(directory / "stop.json", {"reason": "timeout"})
            return False
        if ray.wait([ready], timeout=0.1)[0]:
            ray.get(ready)
            return True
    return False


def _run(config: dict) -> int:
    import ray
    from ray.util import placement_group, placement_group_table, remove_placement_group
    from ray.util.scheduling_strategies import PlacementGroupSchedulingStrategy

    directory = Path(config["directory"])
    directory.mkdir(mode=0o700, exist_ok=True)
    timeout = config["timeout_s"]
    deadline = None if timeout is None else time.monotonic() + timeout
    results = []
    lost_custody = False
    if not _stopping(directory):
        ray.init(address="auto")
        group = placement_group(config["bundles"], strategy=config["strategy"])
        try:
            if _wait_ready(ray, group.ready(), directory, deadline):
                task = ray.remote(max_retries=0)(_run_rank)
                pending = []
                for rank, bundle in enumerate(config["bundles"]):
                    options = dict(bundle)
                    pending.append(task.options(
                        num_cpus=options.pop("CPU", 0), num_gpus=options.pop("GPU", 0),
                        memory=options.pop("memory", 0), resources=options,
                        scheduling_strategy=PlacementGroupSchedulingStrategy(
                            placement_group=group, placement_group_bundle_index=rank,
                        ),
                    ).remote(config, rank))
                _write(directory / "running.json", {"name": config["name"]})
                while pending:
                    if deadline is not None and time.monotonic() >= deadline and not _stopping(directory):
                        _write(directory / "stop.json", {"reason": "timeout"})
                    ready, pending = ray.wait(pending, timeout=0.1)
                    for future in ready:
                        try:
                            result = ray.get(future)
                        except ray.exceptions.RayError:
                            lost_custody = True
                            _write(directory / "stop.json", {"reason": "rank custody lost"})
                            continue
                        results.append(result)
                        if result[0] != StageState.SUCCEEDED and not _stopping(directory):
                            _write(directory / "stop.json", {"reason": "rank failed"})
        finally:
            remove_placement_group(group)
        for _ in range(100):
            if placement_group_table(group).get("state") == "REMOVED":
                break
            time.sleep(0.1)
        else:
            lost_custody = True
    if lost_custody:
        return 1
    if (directory / "cancel.json").exists():
        state = StageState.CANCELLED
    elif _stopping(directory):
        state = StageState.FAILED
    else:
        state = StageState.SUCCEEDED
    code = 0 if state == StageState.SUCCEEDED else next((code for _, code, _ in results if code), None)
    _write(directory / "terminal.json", {
        "name": config["name"], "state": state, "exit_code": code,
        "never_spawned": all(absent for _, _, absent in results),
    })
    return 0 if state in (StageState.SUCCEEDED, StageState.CANCELLED) else 1


if __name__ == "__main__":
    sys.exit(_run(json.loads(urlsafe_b64decode(sys.argv[1]))))
