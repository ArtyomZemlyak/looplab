"""LoopLab v2.7.0 scheduler, multi-host, security, telemetry, disk guard, and receipt cleanup tests."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import stat
import sys
import tarfile
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest

from looplab.adapters.compute.accelerators import (
    AcceleratorVendor,
    GPUTelemetry,
    SimulatedAcceleratorProvider,
)
from looplab.adapters.compute.allocator import GangResourceAllocator, NoPlacement
from looplab.adapters.compute.local_process import LocalProcessBackend
from looplab.adapters.compute.remote_worker import (
    CompositeComputeBackend,
    RemoteHTTPComputeBackend,
    WorkerHTTPApp,
    WorkerHTTPServer,
    _directory_snapshot_digest,
    _safe_extract_tar,
)
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.http_server import HeaderAuth
from looplab.clients.sdk import OWNER_HEADER, LoopLabClient
from looplab.clients.tables import format_status_table
from looplab.protocol import dto as d
from looplab.protocol.errors import ProtocolError
from looplab.runtime.multi_arm import RECIPE_SCHEMA_V25, plan_multi_arm
from looplab.runtime.receipts import build_output_receipt, prune_local_if_durable_verified
from looplab.web.static_ui import HTML


def _chk(condition: object, message: str = "check failed") -> None:
    if not condition:
        raise AssertionError(message)


class _StaticInventory:
    single_host_only = False

    def __init__(self, rows: tuple[d.JSONMap, ...]) -> None:
        self._rows = rows

    def resources(self, pool: d.PoolRef) -> tuple[d.JSONMap, ...]:
        del pool
        return self._rows


def _try_reserve(
    alloc: GangResourceAllocator,
    pool: d.PoolRef,
    spec: d.ResourceSpec,
    key: d.ActionKey,
    *,
    priority: int = 0,
    running_eta_s: dict[d.ReservationRef, float] | None = None,
    request_duration_s: float | None = None,
    enqueue_on_miss: bool = False,
) -> d.ReservationReceipt | NoPlacement:
    plan = alloc.plan_for(
        spec,
        pool,
        key,
        priority=priority,
        running_eta_s=running_eta_s,
        request_duration_s=request_duration_s,
    )
    if isinstance(plan, NoPlacement):
        if enqueue_on_miss:
            alloc.enqueue(spec, pool, key, priority=priority)
        return plan
    return alloc.reserve(
        plan,
        key,
        priority=priority,
        running_eta_s=running_eta_s,
        request_duration_s=request_duration_s,
    )


def _must_reserve(
    alloc: GangResourceAllocator,
    pool: d.PoolRef,
    spec: d.ResourceSpec,
    key: d.ActionKey,
    **kwargs: Any,
) -> d.ReservationReceipt:
    res = _try_reserve(alloc, pool, spec, key, **kwargs)
    _chk(isinstance(res, d.ReservationReceipt), f"Expected ReservationReceipt for {key}, got {res}")
    return res  # type: ignore[return-value]


def _make_grant(
    invocation_key: str,
    stage: d.StageSpec,
    reservation: d.ReservationRef,
    fence: d.ExecutionFence,
    boundary_id: str = "bnd-1",
) -> d.ExecutionGrant:
    return d.ExecutionGrant(
        invocation_key=invocation_key,
        request_digest=d.content_digest(stage),
        fence=fence,
        reservation=reservation,
        boundary=d.BoundaryRef(boundary_id),
        stage=stage,
    )


def _cpu_rows(node: str, cores: int, ram_mib: int) -> tuple[d.JSONMap, ...]:
    return tuple(
        {"id": f"{node}:cpu:{idx}", "kind": "cpu", "node": node, "ram_mib": ram_mib, "healthy": True}
        for idx in range(cores)
    )


def test_v270_nonblocking_reserve_node_modes_and_per_node_protected_ram(tmp_path: Path) -> None:
    pool = d.PoolRef("cluster")
    nv = AcceleratorVendor.NVIDIA_GPU
    inv = _StaticInventory((
        *_cpu_rows("nodeA", 8, 64000),
        {
            "id": "nodeA:nvidia:0", "kind": "accelerator", "node": "nodeA", "group": "nodeA",
            "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 0,
        },
        {
            "id": "nodeA:nvidia:1", "kind": "accelerator", "node": "nodeA", "group": "nodeA",
            "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 1,
        },
        *_cpu_rows("nodeB", 8, 64000),
        {
            "id": "nodeB:nvidia:0", "kind": "accelerator", "node": "nodeB", "group": "nodeB",
            "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 0,
        },
        {
            "id": "nodeB:nvidia:1", "kind": "accelerator", "node": "nodeB", "group": "nodeB",
            "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 1,
        },
    ))
    clock_val = [100.0]
    alloc = GangResourceAllocator(
        inv,
        database=tmp_path / "alloc.sqlite",
        store_incarnation=lambda: "inc-1",
        clock=lambda: clock_val[0],
    )
    try:
        # 1. Occupy 1 GPU on nodeA and 1 GPU on nodeB
        r_a0 = _must_reserve(
            alloc,
            pool,
            d.ResourceSpec(
                cpu_cores=2, ram_mib=4000, accelerator_vendor="nvidia", accelerator_count=1, host_id="nodeA",
            ),
            d.ActionKey("run-a0"),
        )
        r_b0 = _must_reserve(
            alloc,
            pool,
            d.ResourceSpec(
                cpu_cores=2, ram_mib=4000, accelerator_vendor="nvidia", accelerator_count=1, host_id="nodeB",
            ),
            d.ActionKey("run-b0"),
        )

        # 2. Opportunistic reserve_node (default at priority<=0): enqueues without blocking 0-GPU CPU or 1-GPU jobs!
        opp_spec = d.ResourceSpec(
            cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=1, reserve_node=True,
        )
        miss_opp = _try_reserve(alloc, pool, opp_spec, d.ActionKey("bench-opp"), priority=0, enqueue_on_miss=True)
        _chk(isinstance(miss_opp, NoPlacement), f"Expected NoPlacement while both nodes busy, got {miss_opp}")

        cpu_job = _must_reserve(alloc, pool, d.ResourceSpec(cpu_cores=2, ram_mib=2000), d.ActionKey("cpu-eval-1"))
        _chk(bool(cpu_job.plan.resource_ids), "Opportunistic reserve_node must not block 0-GPU CPU jobs")
        gpu_job = _must_reserve(
            alloc,
            pool,
            d.ResourceSpec(cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=1, host_id="nodeB"),
            d.ActionKey("gpu-sibling"),
        )
        _chk("nodeB:nvidia:1" in gpu_job.plan.resource_ids, f"Opportunistic mode blocked free GPU: {gpu_job}")

        # Release nodeA's occupied GPU -> nodeA is quiet for accelerators (0-GPU CPU job may exist; release cpu_job too)
        fence1 = d.ExecutionFence("inc-1", 1)
        alloc.bind_execution(cpu_job.ref, "inv-cpu1", fence1)
        alloc.release(cpu_job.ref, d.ReleaseProof("inv-cpu1", fence1, "p-cpu1", never_spawned=True))
        alloc.bind_execution(r_a0.ref, "inv-a0", fence1)
        alloc.release(r_a0.ref, d.ReleaseProof("inv-a0", fence1, "p-a0", never_spawned=True))
        got_opp = _must_reserve(alloc, pool, opp_spec, d.ActionKey("bench-opp"), priority=0)
        _chk(
            any(rid.startswith("nodeA:nvidia:") for rid in got_opp.plan.resource_ids),
            f"Expected quiet-slot interception on nodeA, got {got_opp}",
        )
        alloc.bind_execution(got_opp.ref, "inv-opp", fence1)
        alloc.release(got_opp.ref, d.ReleaseProof("inv-opp", fence1, "p-opp", never_spawned=True))

        # 3. Backfill mode on nodeA: occupy 1 GPU on nodeA with remaining ETA = 600s
        r_a_long = _must_reserve(
            alloc,
            pool,
            d.ResourceSpec(
                cpu_cores=2, ram_mib=8000, accelerator_vendor="nvidia", accelerator_count=1, host_id="nodeA",
            ),
            d.ActionKey("run-a-long"),
        )
        eta_map = {r_a_long.ref: 600.0, r_b0.ref: 1800.0}
        bf_spec = d.ResourceSpec(
            cpu_cores=2,
            accelerator_vendor="nvidia",
            accelerator_count=1,
            reserve_node=True,
            node_reservation_mode="backfill",
            host_id="nodeA",
        )
        miss_bf = _try_reserve(
            alloc, pool, bf_spec, d.ActionKey("bench-bf"),
            priority=100, running_eta_s=eta_map, enqueue_on_miss=True,
        )
        _chk(isinstance(miss_bf, NoPlacement), f"Expected NoPlacement on busy nodeA, got {miss_bf}")

        # 0-GPU CPU backfill on nodeA is ALWAYS allowed in backfill mode!
        cpu_bf = _must_reserve(
            alloc,
            pool,
            d.ResourceSpec(cpu_cores=2, ram_mib=2000, host_id="nodeA"),
            d.ActionKey("cpu-bf"),
            running_eta_s=eta_map,
        )
        _chk(
            any(rid.startswith("nodeA:cpu:") for rid in cpu_bf.plan.resource_ids),
            f"Expected 0-GPU CPU backfill on nodeA, got {cpu_bf}",
        )

        # Long GPU job (duration 1200s > shadow 600s) on nodeA is blocked; short GPU job (120s <= 600s) fits!
        miss_long = _try_reserve(
            alloc,
            pool,
            d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=1, host_id="nodeA"),
            d.ActionKey("gpu-too-long"),
            running_eta_s=eta_map,
            request_duration_s=1200.0,
        )
        _chk(isinstance(miss_long, NoPlacement), f"Expected shadow block for 1200s > 600s, got {miss_long}")

        short_gpu = _must_reserve(
            alloc,
            pool,
            d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=1, host_id="nodeA"),
            d.ActionKey("gpu-short-bf"),
            running_eta_s=eta_map,
            request_duration_s=120.0,
        )
        _chk("nodeA:nvidia:1" in short_gpu.plan.resource_ids, f"Expected short GPU backfill on nodeA, got {short_gpu}")
        alloc.bind_execution(short_gpu.ref, "inv-short", fence1)
        alloc.release(short_gpu.ref, d.ReleaseProof("inv-short", fence1, "p-short", never_spawned=True))
        alloc.withdraw(d.ActionKey("bench-bf"))

        # 4. Drain mode (high-priority reserve_node across cluster) drains ONLY minimal-shadow nodeA (600s < 1800s),
        # and per-node protected_ram on nodeA (50000 MiB) must NOT poison nodeB's RAM accounting!
        alloc.bind_execution(gpu_job.ref, "inv-b1", fence1)
        alloc.release(gpu_job.ref, d.ReleaseProof("inv-b1", fence1, "p-b1", never_spawned=True))

        drain_spec = d.ResourceSpec(
            cpu_cores=2,
            ram_mib=50000,
            accelerator_vendor="nvidia",
            accelerator_count=1,
            reserve_node=True,
            node_reservation_mode="drain",
        )
        miss_drain = _try_reserve(
            alloc, pool, drain_spec, d.ActionKey("bench-drain"),
            priority=500, running_eta_s=eta_map, enqueue_on_miss=True,
        )
        _chk(isinstance(miss_drain, NoPlacement), f"Expected drain queue wait, got {miss_drain}")

        # nodeB has 60000 MiB free RAM; asking for 48000 MiB on nodeB MUST succeed despite 50000 MiB protected on nodeA!
        node_b_ram_job = _must_reserve(
            alloc,
            pool,
            d.ResourceSpec(
                cpu_cores=2, ram_mib=48000, accelerator_vendor="nvidia", accelerator_count=1, host_id="nodeB",
            ),
            d.ActionKey("nodeb-heavy-ram"),
            running_eta_s=eta_map,
        )
        _chk(
            "nodeB:nvidia:1" in node_b_ram_job.plan.resource_ids,
            f"Per-node protected_ram leaked to nodeB: {node_b_ram_job}",
        )
    finally:
        alloc.close()


def test_v270_deterministic_inventory_uuid_sort_and_host_affinity(tmp_path: Path) -> None:
    pool = d.PoolRef("local")
    nv = AcceleratorVendor.NVIDIA_GPU
    # Non-monotonic UUID IDs vs physical gpu_index (reproducing multi-GPU UUID sort bug)
    inv = _StaticInventory((
        {
            "id": "train:nvidia:GPU-zzz-idx0", "kind": "accelerator", "node": "train", "group": "train",
            "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 0,
        },
        {
            "id": "train:nvidia:GPU-aaa-idx2", "kind": "accelerator", "node": "train", "group": "train",
            "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 2,
        },
        {
            "id": "train:nvidia:GPU-mmm-idx1", "kind": "accelerator", "node": "train", "group": "train",
            "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 1,
        },
        {
            "id": "train:nvidia:GPU-bbb-idx3", "kind": "accelerator", "node": "train", "group": "train",
            "vendor": nv, "model": "SIM", "memory_mib": 80000, "gpu_index": 3,
        },
        *_cpu_rows("train", 8, 128000),
    ))
    alloc = GangResourceAllocator(inv, database=tmp_path / "uuid.sqlite", store_incarnation=lambda: "inc-u")
    try:
        g1 = _must_reserve(
            alloc,
            pool,
            d.ResourceSpec(cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=2, gang=2),
            d.ActionKey("gang-first"),
        )
        g2 = _must_reserve(
            alloc,
            pool,
            d.ResourceSpec(cpu_cores=2, accelerator_vendor="nvidia", accelerator_count=2, gang=2),
            d.ActionKey("gang-second"),
        )
        g1_gpus = tuple(r for r in g1.plan.resource_ids if ":nvidia:" in r)
        g2_gpus = tuple(r for r in g2.plan.resource_ids if ":nvidia:" in r)
        _chk(
            set(g1_gpus) == {"train:nvidia:GPU-zzz-idx0", "train:nvidia:GPU-mmm-idx1"},
            f"Expected contiguous physical indices [0, 1] first, got {g1_gpus}",
        )
        _chk(
            set(g2_gpus) == {"train:nvidia:GPU-aaa-idx2", "train:nvidia:GPU-bbb-idx3"},
            f"Expected contiguous physical indices [2, 3] second, got {g2_gpus}",
        )
    finally:
        alloc.close()

    # Verify multi_arm recipe support for host_id, host_affinity, and node_reservation_mode
    planned = plan_multi_arm({
        "schema_version": RECIPE_SCHEMA_V25,
        "study_id": "s-aff",
        "eval_contract_id": "c1",
        "common": {"host_id": "train", "node_reservation_mode": "backfill"},
        "arms": [{
            "arm_id": "arm1",
            "stages": [
                {
                    "id": "fit",
                    "role": "fit",
                    "argv": ["python3", "train.py"],
                    "resources": {"accelerators": 2, "quiet_host": True},
                },
                {
                    "id": "post",
                    "role": "postprocess",
                    "needs": ["fit"],
                    "argv": ["python3", "post.py"],
                    "resources": {"cpus": 2, "host_affinity": "stage:fit"},
                },
            ],
        }],
    })
    fit_spec, post_spec = planned["arm1"]
    _chk(fit_spec.resources.host_id == "train", f"Missing inherited host_id: {fit_spec.resources}")
    _chk(fit_spec.resources.node_reservation_mode == "backfill", f"Missing reservation mode: {fit_spec.resources}")
    _chk(post_spec.resources.host_affinity == "stage:fit", f"Missing host_affinity: {post_spec.resources}")


def test_v270_worker_health_ttl_cache_capabilities_no_http_and_safe_workers_persistence(tmp_path: Path) -> None:
    tok_file = tmp_path / "worker.token"
    secret_val = "super-secret-bearer-token-v270"
    tok_file.write_text(secret_val + "\n", encoding="utf-8")
    tok_file.chmod(0o600)

    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)
    w_app = WorkerHTTPApp(host_id="node-w1", state_dir=tmp_path / "w1", token=secret_val, inventory_provider=sim_inv)
    health_calls = [0]
    orig_health = w_app.handle_health

    def _counted_health() -> tuple[int, dict[str, Any]]:
        health_calls[0] += 1
        return orig_health()

    w_app.handle_health = _counted_health  # type: ignore[method-assign]

    with WorkerHTTPServer(("127.0.0.1", 0), w_app) as srv:
        coord_dir = tmp_path / "coord"
        coord_dir.mkdir()
        local_inv = SimulatedAcceleratorProvider("nvidia", count=1, cpu_cores=4, ram_mib=16000)
        comp = CompositeComputeBackend(
            local=None,
            local_inventory=local_inv,
            state_dir=coord_dir / "processes",
            store_incarnation=lambda: "inc-c",
            inventory_ttl_s=2.5,
        )
        alloc = GangResourceAllocator(comp, database=coord_dir / "alloc.sqlite", store_incarnation=lambda: "inc-c")
        try:
            local_backend = LocalProcessBackend(
                coord_dir / "processes",
                allocator=alloc,
                store_incarnation=lambda: "inc-c",
                local_inventory=local_inv,
            )
            comp.attach_local(local_backend)
            comp.attach_allocator(alloc)

            comp.register_worker(
                url=srv.url, token=secret_val, host_id="node-w1", verify=True, token_file=tok_file,
            )
            after_reg = health_calls[0]
            _chk(after_reg == 1, f"Expected 1 health call on register_worker(verify=True), got {after_reg}")

            # LocalProcessBackend.capabilities() must trigger ZERO remote HTTP calls!
            caps = local_backend.capabilities()
            _chk(
                any("nvidia" in str(v).lower() for v in caps.accelerator_vendors),
                f"Expected nvidia vendor in local caps: {caps}",
            )
            _chk(health_calls[0] == after_reg, f"LocalProcessBackend.capabilities() hit remote HTTP: {health_calls[0]}")

            # First placement call populates the 2.5s health cache; 5 rapid subsequent calls reuse cache (0 extra HTTP)!
            pool = d.PoolRef("local")
            alloc.plan_for(
                d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=2, gang=2),
                pool,
                d.ActionKey("warm-cache"),
            )
            warm_count = health_calls[0]
            for idx in range(5):
                comp.resources(pool)
                comp.list_workers_cached()
                alloc.plan_for(
                    d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=2, gang=2),
                    pool,
                    d.ActionKey(f"hot-{idx}"),
                )
            _chk(
                health_calls[0] == warm_count,
                f"Expected 0 extra /worker/health HTTP calls in TTL window, got {health_calls[0]} vs {warm_count}",
            )

            # Verify remote_workers.json has 0600 permissions and ZERO plaintext secrets!
            reg_path = coord_dir / "processes" / "remote_workers.json"
            _chk(reg_path.is_file(), "Expected remote_workers.json to be persisted")
            mode_bits = stat.S_IMODE(reg_path.stat().st_mode)
            _chk(mode_bits == 0o600, f"Expected 0600 on remote_workers.json, got {oct(mode_bits)}")
            raw_reg_text = reg_path.read_text(encoding="utf-8")
            _chk(secret_val not in raw_reg_text, "Plaintext secret token leaked into remote_workers.json!")
            parsed_reg = json.loads(raw_reg_text)
            _chk(parsed_reg["workers"][0]["host_id"] == "node-w1", f"Unexpected registry: {parsed_reg}")
            _chk(parsed_reg["workers"][0]["token_file"] == str(tok_file.resolve()), f"Missing token_file: {parsed_reg}")
        finally:
            alloc.close()


def test_v270_tar_security_env_custody_protection_prelaunch_rollback_and_stop(tmp_path: Path) -> None:
    # 1. Two-step symlink escape in tar archive MUST be refused
    evil_tar = tmp_path / "evil_symlink.tar"
    outside_victim = tmp_path / "outside_victim"
    outside_victim.mkdir()
    with tarfile.open(evil_tar, "w") as tf:
        sym = tarfile.TarInfo("sub_link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = str(outside_victim)
        tf.addfile(sym)
        payload_info = tarfile.TarInfo("sub_link/escaped.txt")
        data = b"pwned"
        payload_info.size = len(data)
        tf.addfile(payload_info, io.BytesIO(data))
    dest_extract = tmp_path / "extract_sym"
    with pytest.raises(ValueError):
        _safe_extract_tar(evil_tar, dest_extract)
    _chk(not (outside_victim / "escaped.txt").exists(), "2-step symlink tar escape wrote outside destination!")

    # 2. Decompression bomb exceeding max_extracted_bytes MUST be refused
    bomb_tar = tmp_path / "bomb.tar"
    with tarfile.open(bomb_tar, "w") as tf:
        big = tarfile.TarInfo("big.bin")
        big.size = 4096
        tf.addfile(big, io.BytesIO(b"x" * 4096))
    with pytest.raises(ValueError, match="exceeds maximum extracted size"):
        _safe_extract_tar(bomb_tar, tmp_path / "extract_bomb", max_extracted_bytes=1024)

    # 3. Worker snapshot upload MUST reject SHA-256 digest mismatch!
    valid_src = tmp_path / "valid_src"
    valid_src.mkdir()
    (valid_src / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    true_digest = _directory_snapshot_digest(valid_src)
    wrong_digest = ("0" * 64) if true_digest != ("0" * 64) else ("f" * 64)
    good_tar = tmp_path / "good.tar"
    with tarfile.open(good_tar, "w") as tf:
        tf.add(valid_src / "hello.py", arcname="hello.py")
    w_app = WorkerHTTPApp(host_id="sec-w", state_dir=tmp_path / "sec-worker", token="tok-sec")
    status_bad, body_bad = w_app.handle_snapshot_upload(wrong_digest, good_tar)
    _chk(
        status_bad == 400 and "digest" in str(body_bad.get("error", "")).lower(),
        f"Expected digest reject: {body_bad}",
    )
    status_ok, body_ok = w_app.handle_snapshot_upload(true_digest, good_tar)
    _chk(status_ok == 200 and body_ok.get("ok") is True, f"Expected valid snapshot upload 200, got {body_ok}")

    # 4. StageSpec.valid_environment() rejects _LOOPLAB_* and LocalProcessBackend protects slot_env/CUDA_VISIBLE_DEVICES
    bad_env_spec = d.StageSpec("fit", "fit", ("python3", "a.py"), env={"_LOOPLAB_CUSTODY_TOKEN": "spoofed"})
    _chk(bad_env_spec.valid_environment() is False, "StageSpec.valid_environment() failed to reject _LOOPLAB_*")

    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)
    env_dump_file = tmp_path / "child_env.json"
    alloc = GangResourceAllocator(sim_inv, database=tmp_path / "env.sqlite", store_incarnation=lambda: "inc-e")
    try:
        res_rcpt = _must_reserve(
            alloc,
            d.PoolRef("local"),
            d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=1, gpu_indices=(1,)),
            d.ActionKey("act-env"),
        )
        fence = d.ExecutionFence("inc-e", 1)

        mal_work = tmp_path / "mal_work"
        mal_work.mkdir(exist_ok=True)
        mal_env = {
            "LOOPLAB_OUT_DIR": str(mal_work),
            "CUDA_VISIBLE_DEVICES": "0,1,2,3",
            "_LOOPLAB_CUSTODY_TOKEN": "forged-token",
            "LD_PRELOAD": "/evil.so",
            "SAFE_USER_VAR": "kept",
        }

        backend = LocalProcessBackend(
            tmp_path / "procs",
            allocator=alloc,
            store_incarnation=lambda: "inc-e",
            local_inventory=sim_inv,
        )
        _chk(
            backend._term_grace_s >= 3.0,
            f"Expected default term_grace_s >= 3.0, got {backend._term_grace_s}",
        )
        stage_env_test = d.StageSpec(
            "fit",
            "fit",
            (
                sys.executable,
                "-c",
                "import json, os, sys; open(sys.argv[1], 'w').write(json.dumps({"
                "'CVD': os.environ.get('CUDA_VISIBLE_DEVICES'), "
                "'TOK': os.environ.get('_LOOPLAB_CUSTODY_TOKEN'), "
                "'PRE': os.environ.get('LD_PRELOAD'), "
                "'SAFE': os.environ.get('SAFE_USER_VAR'), "
                "'OUT_ARG': sys.argv[2]}))",
                str(env_dump_file),
                "{looplab_out_dir}/out.json",
            ),
            resources=d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=1, gpu_indices=(1,)),
        )
        grant_env = _make_grant("inv-env-guard", stage_env_test, res_rcpt.ref, fence, "b-env")
        launch_rcpt = backend.launch_prepared(grant_env, mal_work, mal_env)
        for _ in range(60):
            obs = backend.reconcile(d.ExecutionLookup("inv-env-guard", fence, launch_rcpt.ref))
            if obs.state == d.StageState.SUCCEEDED:
                break
            time.sleep(0.05)
        dumped = json.loads(env_dump_file.read_text(encoding="utf-8"))
        _chk(dumped["CVD"] == "1", f"prepared[1] overwrote CUDA_VISIBLE_DEVICES! got {dumped}")
        _chk(dumped["TOK"] != "forged-token" and len(str(dumped["TOK"])) > 10, f"Custody token forged: {dumped}")
        _chk(dumped["PRE"] is None, f"LD_PRELOAD not stripped: {dumped}")
        _chk(dumped["SAFE"] == "kept", f"SAFE_USER_VAR lost: {dumped}")
        _chk(dumped["OUT_ARG"].endswith("mal_work/out.json"), f"{{looplab_out_dir}} not expanded: {dumped}")
    finally:
        alloc.close()

    # 5. Remote POST /worker/stop terminates by invocation_key and pre-launch error sets never_spawned=True
    stop_inv = SimulatedAcceleratorProvider("nvidia", count=1, cpu_cores=4, ram_mib=16000)
    stop_app = WorkerHTTPApp(
        host_id="stop-w", state_dir=tmp_path / "stop-w", token="tok-stop", inventory_provider=stop_inv,
    )
    with WorkerHTTPServer(("127.0.0.1", 0), stop_app) as stop_srv:
        r_alloc = GangResourceAllocator(
            stop_inv, database=tmp_path / "r_stop.sqlite", store_incarnation=lambda: "inc-s",
        )
        try:
            # Pre-launch failure (unreachable snapshot upload before bind_execution) sets never_spawned=True
            r_pre = _must_reserve(r_alloc, d.PoolRef("local"), d.ResourceSpec(cpu_cores=1), d.ActionKey("pre-fail"))
            f_pre = d.ExecutionFence("inc-s", 1)
            rem_bad = RemoteHTTPComputeBackend(
                url="http://127.0.0.1:1",
                token="tok-stop",
                host_id="stop-w",
                allocator=r_alloc,
                store_incarnation=lambda: "inc-s",
                state_dir=tmp_path / "rem-bad",
            )
            caught_pre: ProtocolError | None = None
            try:
                rem_bad.launch_prepared(
                    _make_grant(
                        "inv-prelaunch-fail",
                        d.StageSpec("s", "postprocess", (sys.executable, "hello.py")),
                        r_pre.ref,
                        f_pre,
                        "b-pre",
                    ),
                    valid_src,
                    {"LOOPLAB_OUT_DIR": str(valid_src)},
                )
            except ProtocolError as exc:
                caught_pre = exc
            _chk(
                caught_pre is not None and getattr(caught_pre, "never_spawned", False) is True,
                f"Expected never_spawned=True on pre-launch connection failure, got {caught_pre}",
            )

            # Launch a sleeping process on stop_srv and stop it via POST /worker/stop (stop_by_invocation)
            r_live = _must_reserve(r_alloc, d.PoolRef("local"), d.ResourceSpec(cpu_cores=1), d.ActionKey("live-stop"))
            f_live = d.ExecutionFence("inc-s", 2)
            rem_live = RemoteHTTPComputeBackend(
                url=stop_srv.url,
                token="tok-stop",
                host_id="stop-w",
                allocator=r_alloc,
                store_incarnation=lambda: "inc-s",
                state_dir=tmp_path / "rem-live",
            )
            rem_live.launch_prepared(
                _make_grant(
                    "inv-remote-sleep",
                    d.StageSpec("s", "postprocess", (sys.executable, "-c", "import time; time.sleep(60)")),
                    r_live.ref,
                    f_live,
                    "b-live",
                ),
                valid_src,
                {"LOOPLAB_OUT_DIR": str(valid_src)},
            )
            stop_obs = rem_live.stop_by_invocation(d.ExecutionLookup("inv-remote-sleep", f_live, None))
            _chk(
                stop_obs.state in {d.StageState.CANCELLED, d.StageState.FAILED, d.StageState.SUCCEEDED},
                f"Expected terminal state after POST /worker/stop, got {stop_obs}",
            )
        finally:
            r_alloc.close()


def test_v270_worker_telemetry_disk_pressure_guard_prune_and_durable_receipt_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Verify tables.py and static_ui.py support sm_util_pct / vram_used_mib keys
    rendered_tbl = format_status_table({
        "studies": [],
        "attempts": [],
        "gpu_telemetry": {
            "status": "LIVE",
            "devices": [{
                "id": "train:nvidia:0",
                "model": "Accelerator-80G",
                "sm_util_pct": 94,
                "vram_used_mib": 61440,
                "vram_total_mib": 81920,
                "assigned": {"arm": "arm_5a", "stage_id": "fit"},
            }],
        },
    })
    _chk("94%" in rendered_tbl and "60.0/80.0 GiB" in rendered_tbl, f"Key mismatch in tables.py: {rendered_tbl}")
    _chk("dev.sm_util_pct" in HTML and "dev.vram_used_mib" in HTML, "static_ui.py missing sm_util_pct/vram_used_mib")

    # 2. Worker /worker/health telemetry + Disk Pressure Guard + /worker/prune + /api/telemetry + ll doctor
    fake_gpu_tel = GPUTelemetry(
        ttl_s=60.0,
        sampler=lambda: (
            {
                "id": "nvidia:0", "gpu_index": 0, "model": "Sim-Accel",
                "sm_util_pct": 88, "mem_util_pct": 50,
                "vram_used_mib": 40960, "vram_total_mib": 81920,
                "temperature_c": 61, "free": False,
            },
            {
                "id": "nvidia:1", "gpu_index": 1, "model": "Sim-Accel",
                "sm_util_pct": 12, "mem_util_pct": 3,
                "vram_used_mib": 2048, "vram_total_mib": 81920,
                "temperature_c": 44, "free": True,
            },
        ),
    )
    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)
    watch_dir = tmp_path / "watched_mount"
    watch_dir.mkdir()

    # First test with an impossibly high min_free_disk_gib to trigger Disk Pressure Guard!
    pressured_app = WorkerHTTPApp(
        host_id="node-pressured",
        state_dir=tmp_path / "w-press",
        token="tok-tel",
        inventory_provider=sim_inv,
        telemetry_sampler=fake_gpu_tel,
        disk_watch_paths=(watch_dir,),
        min_free_disk_gib=9999999.0,
    )
    h_code, h_body = pressured_app.handle_health()
    _chk(h_code == 200 and len(h_body["gpu_telemetry"]) == 2, f"Missing gpu_telemetry in /worker/health: {h_body}")
    _chk(
        {"root", "shm", "state_dir", "tmp"} <= set(h_body["disks"].keys()),
        f"Missing standard disks map in /worker/health: {h_body['disks']}",
    )
    _chk(
        h_body["pressure"]["disk_pressure"] is True and h_body["pressure"]["admitting"] is False,
        f"Expected Disk Pressure Guard active: {h_body['pressure']}",
    )

    with WorkerHTTPServer(("127.0.0.1", 0), pressured_app) as p_srv:
        monkeypatch.setenv("LOOPLAB_ALLOW_OVERLAY_LOCAL", "1")
        with build_local_runtime(
            tmp_path / "coord-state",
            volatile_demo=True,
            enable_local_compute=False,
            remote_workers=({"host_id": "node-pressured", "url": p_srv.url, "token": "tok-tel"},),
        ) as runtime:
            # Allocator must refuse placement on disk-pressured host with retryable NoPlacement!
            np_res = runtime.allocator.plan_for(
                d.ResourceSpec(cpu_cores=1, accelerator_vendor="nvidia", accelerator_count=1),
                d.PoolRef("local"),
                d.ActionKey("blocked-by-disk-pressure"),
            )
            _chk(
                isinstance(np_res, NoPlacement) and np_res.retryable is True and "disk_pressure" in str(np_res),
                f"Expected retryable disk_pressure NoPlacement, got {np_res}",
            )

            # /api/telemetry with --no-local-compute merges remote worker GPUs and hosts summary cleanly!
            auth = HeaderAuth(owners={"own-tok": runtime.owner})
            app = runtime.create_http_app(auth=auth)
            with TestClient(app) as tc:
                t_resp = tc.get("/api/telemetry", headers={OWNER_HEADER: "own-tok"})
                _chk(t_resp.status_code == 200, f"/api/telemetry failed: {t_resp.text}")
                t_json = t_resp.json()
                _chk(
                    t_json["local_enabled"] is False and t_json["status"] == "LIVE",
                    f"Bad telemetry status: {t_json}",
                )
                _chk(len(t_json["devices"]) == 2, f"Expected 2 remote GPUs in /api/telemetry, got {t_json['devices']}")
                _chk(t_json["devices"][0]["id"].startswith("node-pressured:"), f"Unprefixed remote GPU: {t_json}")
                _chk(t_json["devices"][0]["sm_util_pct"] == 88, f"Missing sm_util_pct: {t_json['devices'][0]}")

            # ll doctor must surface remote_workers disk pressure warning!
            doc_rep = cli.run_doctor(
                state_dir=tmp_path / "coord-state",
                workspace=None,
                client=LoopLabClient(runtime.service, runtime.owner),
                explicit_state_dir=True,
            )
            rw_chk = next((c for c in doc_rep.body["checks"] if c["check"] == "remote_workers"), None)
            _chk(
                rw_chk is not None and rw_chk["ok"] is False and "node-pressured" in rw_chk["disk_pressure"],
                f"ll doctor missed remote worker disk pressure: {doc_rep.body}",
            )

            # POST /worker/prune succeeds cleanly
            prune_res = runtime.compute.prune_workers(keep_last=1, keep_failed=False)
            _chk(prune_res["node-pressured"]["ok"] is True, f"Remote prune failed: {prune_res}")

    # 3. Universal prune_local_if_durable_verified helper (positive + negative SHA-256 mismatch + same-inode guard)
    local_dir = tmp_path / "local_ckpt"
    durable_dir = tmp_path / "durable_store"
    local_dir.mkdir()
    durable_dir.mkdir()
    payload = b"verified-model-weights-v270" * 128
    digest = hashlib.sha256(payload).hexdigest()

    local_file = local_dir / "weights.bin"
    sibling_tmp = local_dir / "step_001.tmp"
    durable_file = durable_dir / "weights.bin"
    local_file.write_bytes(payload)
    sibling_tmp.write_bytes(b"scratch-bytes")
    durable_file.write_bytes(b"corrupted-partial-flush")

    rcpt = build_output_receipt(
        output_name="weights",
        size_bytes=len(payload),
        digest=digest,
        local_uri=str(local_file),
        durable_uri=str(durable_file),
    )

    # Negative 1: corrupted durable copy MUST NOT delete local_file!
    bad_prune = prune_local_if_durable_verified(rcpt, sibling_patterns=("*.tmp",), timeout_s=10.0)
    _chk(bad_prune["verified"] is False and bad_prune["pruned"] is False, f"Accepted bad durable file: {bad_prune}")
    _chk(local_file.is_file() and sibling_tmp.is_file(), "Local files deleted despite durable mismatch!")

    # Fix durable file to exact bytes -> positive prune removes local_file + sibling *.tmp while keeping durable_file!
    durable_file.write_bytes(payload)
    ok_prune = prune_local_if_durable_verified(rcpt, sibling_patterns=("*.tmp",), timeout_s=10.0)
    _chk(ok_prune["verified"] is True and ok_prune["pruned"] is True, f"Expected verified prune: {ok_prune}")
    _chk(ok_prune["freed_bytes"] == len(payload) + len(b"scratch-bytes"), f"Unexpected freed_bytes: {ok_prune}")
    _chk(not local_file.exists() and not sibling_tmp.exists(), "Local files were not pruned after verification!")
    _chk(durable_file.is_file() and durable_file.read_bytes() == payload, "Durable file must remain intact!")

    # Negative 2: when local_uri points to the exact same inode as durable_uri, NEVER self-delete!
    same_rcpt = build_output_receipt(
        output_name="weights_same",
        size_bytes=len(payload),
        digest=digest,
        local_uri=str(durable_file),
        durable_uri=str(durable_file),
    )
    same_prune = prune_local_if_durable_verified(same_rcpt, timeout_s=10.0)
    _chk(
        same_prune["verified"] is True and same_prune["pruned"] is False and durable_file.is_file(),
        f"Same-inode guard failed: {same_prune}",
    )
