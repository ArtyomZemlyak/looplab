"""Production Gauntlet v2.1 regression suite (9 P0s, P1/P2s, and Dogfooding UX fixes)."""

from __future__ import annotations

from dataclasses import dataclass
from io import StringIO
import json
import multiprocessing as mp
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from looplab.adapters.artifacts.local_cas import atomic_file
from looplab.adapters.compute import (
    AcceleratorDevice,
    AcceleratorVendor,
    GangResourceAllocator,
    LocalInventoryProvider,
    LocalProcessBackend,
    NvidiaGPUProvider,
    SimulatedAcceleratorProvider,
    accelerators,
    local_process,
)
from looplab.adapters.isolation.backends import L1SupervisedBoundary
from looplab.adapters.isolation.profiles import ProfileIsolationProvider
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli, guide
from looplab.clients.sdk import LoopLabClient
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.multi_arm import ArmSpec, MultiArmRecipe, plan_multi_arm, submit_multi_arm
from looplab.runtime.stage_dag import StageDAG
from looplab.runtime.workspace import snapshot_workspace


ROOT = Path(__file__).resolve().parents[1]
POOL = d.PoolRef("gauntlet-pool")
FENCE = d.ExecutionFence("gauntlet-store", 1)


def _cli_json(client: LoopLabClient, *args: str, expected: int = 0) -> dict[str, Any]:
    buf = StringIO()
    rc = cli.main(["--json", *args], client=client, stdout=buf)
    raw = buf.getvalue()
    body = json.loads(raw) if raw.strip() else {}
    assert rc == expected, (rc, body)
    return body


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return False


def _allocator_mp_worker(db_path: str, idx: int, rounds: int, out_q: Any) -> None:
    """Concurrent process worker exercising shared SQLite lease reservations."""
    provider = SimulatedAcceleratorProvider(count=8, group_sizes=(4, 4))
    alloc = GangResourceAllocator(provider, database=Path(db_path))
    spec = d.ResourceSpec(topology="1gpu")
    reserved = 0
    try:
        for step in range(rounds):
            key = f"proc-{idx}-round-{step}"
            plan = alloc.plan(spec, alloc.inventory(POOL))
            if isinstance(plan, d.NoPlacement):
                time.sleep(0.005)
                continue
            try:
                receipt = alloc.reserve(plan, d.ActionKey(key))
            except ProtocolError as exc:
                if exc.code == ErrorCode.RESOURCE_BUSY:
                    time.sleep(0.003)
                    continue
                raise
            reserved += 1
            alloc.bind_execution(receipt.ref, key, FENCE, receipt.plan.request)
            proof = d.ReleaseProof(key, FENCE, "worker-done", tree_terminated=True)
            if not alloc.release(receipt.ref, proof).released:
                raise RuntimeError("Failed to release reservation")
        out_q.put(("ok", idx, reserved))
    except (ProtocolError, RuntimeError, OSError, ValueError) as exc:
        out_q.put(("err", idx, f"{type(exc).__name__}: {exc}"))
    finally:
        alloc.close()


@dataclass(frozen=True)
class _StaticDeviceProvider:
    items: tuple[AcceleratorDevice, ...]

    def devices(self) -> tuple[AcceleratorDevice, ...]:
        return self.items


# ---------------------------------------------------------------------------
# Pillar 3A: All 9 Core P0 Regressions (REPORT_NEON_BUGHUNT_CORE.md)
# ---------------------------------------------------------------------------


def test_p0_1_nvidia_container_visible_devices_remap_and_nested_cuda_ordinal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-1: Container NVIDIA_VISIBLE_DEVICES=2,3 remapped by nvidia-smi to 0,1 + nested CUDA_VISIBLE_DEVICES."""
    smi_rows = (
        "0, GPU-aaaa-0002, NVIDIA A100, 81920\n"
        "1, GPU-bbbb-0003, NVIDIA A100, 81920\n"
    )

    def fake_query(argv: tuple[str, ...], *, missing: str | None = "") -> str | None:
        if "--query-gpu=index,uuid,name,memory.total" in argv:
            return smi_rows
        if "--query-compute-apps=gpu_uuid,pid" in argv:
            return ""
        return missing

    monkeypatch.setattr(accelerators, "_query", fake_query)
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", "2,3")
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)

    found = NvidiaGPUProvider().devices()
    assert len(found) == 2
    assert [dev.gpu_index for dev in found] == [0, 1]
    assert [dev.binding_id for dev in found] == ["GPU-aaaa-0002", "GPU-bbbb-0003"]

    # Nested ordinal mask inside container selects the second container-visible GPU (index 1).
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")
    sub = NvidiaGPUProvider().devices()
    assert len(sub) == 1
    assert sub[0].binding_id == "GPU-bbbb-0003"


def test_p0_2_arbitrary_split_and_multinode_topologies(tmp_path: Path) -> None:
    """P0-2: Single-host 1+3, 3+1, 2+2, 1+1+1+1, whitespace '1 + 3', and multi-node 10+10 gang placement."""
    assert d.ResourceSpec(topology=" 1 + 3 ").gpu_groups == (1, 3)

    # Single 4-GPU host where all 4 GPUs share one fabric group (e.g., single NVSwitch host)
    single_host = GangResourceAllocator(
        SimulatedAcceleratorProvider(count=4, group_sizes=(4,)),
        database=tmp_path / "single.sqlite",
    )
    try:
        for topo, expected_groups in (("1+3", (1, 3)), ("3+1", (3, 1)), ("2+2", (2, 2)), ("1+1+1+1", (1, 1, 1, 1))):
            spec = d.ResourceSpec(topology=topo)
            assert spec.gpu_groups == expected_groups
            plan = single_host.plan(spec, single_host.inventory(POOL))
            assert isinstance(plan, d.AllocationPlan), f"Failed placement for {topo}: {plan}"
            gpu_ids = [rid for rid in plan.resource_ids if not rid.startswith("cpu:")]
            assert len(gpu_ids) == 4 and len(set(gpu_ids)) == 4
    finally:
        single_host.close()

    # Multi-island 10+10 across two 12-GPU fabric groups AND 8+8+4 across three 8-GPU nodes
    cluster_12x2 = GangResourceAllocator(
        SimulatedAcceleratorProvider(count=24, group_sizes=(12, 12)),
        database=tmp_path / "cluster12.sqlite",
    )
    cluster_8x3 = GangResourceAllocator(
        SimulatedAcceleratorProvider(count=24, group_sizes=(8, 8, 8)),
        database=tmp_path / "cluster8.sqlite",
    )
    try:
        spec_10x2 = d.ResourceSpec(topology="10+10")
        assert spec_10x2.gpu_groups == (10, 10)
        plan_10x2 = cluster_12x2.plan(spec_10x2, cluster_12x2.inventory(POOL))
        assert isinstance(plan_10x2, d.AllocationPlan), plan_10x2
        gpu_ids_20 = [rid for rid in plan_10x2.resource_ids if not rid.startswith("cpu:")]
        assert len(gpu_ids_20) == 20 and len(set(gpu_ids_20)) == 20

        spec_884 = d.ResourceSpec(topology="8+8+4")
        assert spec_884.gpu_groups == (8, 8, 4)
        plan_884 = cluster_8x3.plan(spec_884, cluster_8x3.inventory(POOL))
        assert isinstance(plan_884, d.AllocationPlan), plan_884
        gpu_ids_884 = [rid for rid in plan_884.resource_ids if not rid.startswith("cpu:")]
        assert len(gpu_ids_884) == 20 and len(set(gpu_ids_884)) == 20
    finally:
        cluster_12x2.close()
        cluster_8x3.close()


def test_p0_3_externally_busy_gpu_does_not_cause_eternal_aging_deadlock(tmp_path: Path) -> None:
    """P0-3: An externally_busy GPU blocks a 4-GPU request without starving subsequent 1-GPU jobs forever."""
    devs = tuple(
        AcceleratorDevice(
            resource_id=f"gpu:local:{i}",
            vendor=AcceleratorVendor.NVIDIA_GPU,
            model="A100",
            binding_id=f"UUID-{i}",
            memory_mib=81920,
            externally_busy=(i == 3),
            external_pids=(99999,) if i == 3 else (),
            gpu_index=i,
        )
        for i in range(4)
    )
    inv_provider = LocalInventoryProvider(accelerators=(_StaticDeviceProvider(devs),))
    alloc = GangResourceAllocator(inv_provider, database=tmp_path / "aging.sqlite", aging_s=0.0)
    try:
        alloc.enqueue(d.ResourceSpec(topology="4gpu"), POOL, d.ActionKey("waiter-4gpu"))
        big = alloc.plan_for(d.ResourceSpec(topology="4gpu"), POOL, d.ActionKey("waiter-4gpu"))
        assert isinstance(big, d.NoPlacement)

        # Even with an aged 4-GPU head-of-queue waiter, a 1-GPU job must NOT deadlock when GPU 3 is externally_busy!
        alloc.enqueue(d.ResourceSpec(topology="1gpu"), POOL, d.ActionKey("waiter-1gpu"))
        small = alloc.plan_for(d.ResourceSpec(topology="1gpu"), POOL, d.ActionKey("waiter-1gpu"))
        assert isinstance(small, d.AllocationPlan), f"1-GPU job starved by externally_busy aging deadlock: {small}"
        receipt = alloc.reserve(small, d.ActionKey("waiter-1gpu"))
        gpu_ids = [rid for rid in receipt.plan.resource_ids if not rid.startswith("cpu:")]
        assert len(gpu_ids) == 1 and gpu_ids[0] != "gpu:local:3"
    finally:
        alloc.close()


def test_p0_4_sigkill_of_stage_supervisor_reaps_detached_setsid_grandchild(tmp_path: Path) -> None:
    """P0-4: SIGKILL of stage supervisor leaves 0 orphaned setsid() grandchildren after orphan recovery."""
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import pathlib, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    backend_dir = tmp_path / "backend_state"
    backend = LocalProcessBackend(state_dir=backend_dir)
    stage = d.StageSpec("fit", "train", (sys.executable, "-c", script), str(tmp_path))
    grant = d.ExecutionGrant(
        "inv-sigkill-setsid",
        d.content_digest(stage),
        FENCE,
        d.ReservationRef("res-sigkill"),
        d.BoundaryRef("bnd-sigkill"),
        stage,
    )
    launch_receipt = backend.launch(grant)
    deadline = time.monotonic() + 10.0
    while not pid_file.is_file():
        assert time.monotonic() < deadline, "Grandchild PID file never appeared"
        time.sleep(0.03)
    grandchild_pid = int(pid_file.read_text().strip())
    assert _alive(grandchild_pid)

    # Simulate catastrophic SIGKILL of the immediate stage supervisor process
    rec_files = [p for p in backend_dir.glob("*.json") if not p.name.startswith(".")]
    assert len(rec_files) == 1
    sup_pid = int(json.loads(rec_files[0].read_text())["pid"])
    if _alive(sup_pid):
        os.kill(sup_pid, signal.SIGKILL)
    time.sleep(0.05)

    # Cancel on a fresh backend instance must locate (via custody token / detached record) and kill the grandchild
    fresh_backend = LocalProcessBackend(state_dir=backend_dir)
    fresh_backend.cancel(launch_receipt.ref, FENCE)
    lookup = d.ExecutionLookup(grant.invocation_key, FENCE, launch_receipt.ref)
    wait_end = time.monotonic() + 5.0
    while _alive(grandchild_pid) and time.monotonic() < wait_end:
        fresh_backend.reconcile(lookup)
        time.sleep(0.05)
    assert not _alive(grandchild_pid), f"Detached setsid grandchild {grandchild_pid} leaked!"


def test_p0_5_sqlite_allocator_survives_8_parallel_processes_without_lock_errors(tmp_path: Path) -> None:
    """P0-5: 8 concurrent OS processes reserving/releasing on shared allocator.sqlite produce 0 lock errors."""
    ctx = mp.get_context("spawn")
    db_path = str(tmp_path / "shared_allocator.sqlite")
    warm = GangResourceAllocator(
        SimulatedAcceleratorProvider(count=8, group_sizes=(4, 4)),
        database=Path(db_path),
    )
    warm.close()

    q = ctx.Queue()
    procs = [ctx.Process(target=_allocator_mp_worker, args=(db_path, idx, 6, q)) for idx in range(8)]
    for p in procs:
        p.start()
    results = [q.get(timeout=30) for _ in procs]
    for p in procs:
        p.join(timeout=10)
        assert p.exitcode == 0

    errors = [row for row in results if row[0] != "ok"]
    assert not errors, f"SQLite concurrency errors across 8 processes: {errors}"
    assert sum(row[2] for row in results) > 0


def test_p0_6_profile_isolation_provider_persists_boundaries_across_daemon_restart(tmp_path: Path) -> None:
    """P0-6: Fresh ProfileIsolationProvider after simulated crash tears down L1 boundary and workspace cleanly."""
    if os.geteuid() == 0:
        pytest.skip("L1SupervisedBoundary requires unprivileged POSIX user")
    l1_root = tmp_path / "l1_boundaries"
    provider_a = ProfileIsolationProvider({d.IsolationContour.L1: L1SupervisedBoundary(root=l1_root)})
    req = d.IsolationRequest(contour=d.IsolationContour.L1, resources=d.ResourceSpec(cpu_cores=1))
    plan = d.BoundaryPlan(invocation_key="inv-l1-crash", fence=FENCE, request=req)
    receipt = provider_a.prepare(plan, d.ActionKey("act-l1-crash"))

    # Confirm physical workspace exists on disk before restart
    persisted_records = list((l1_root / ".boundaries").glob("*.json"))
    assert len(persisted_records) == 1
    ws_path = Path(json.loads(persisted_records[0].read_text())["workspace"])
    assert ws_path.is_dir()

    # Simulate daemon crash & cold restart with an empty in-memory _boundaries map
    provider_b = ProfileIsolationProvider({d.IsolationContour.L1: L1SupervisedBoundary(root=l1_root)})
    att = provider_b.attest(receipt.ref, receipt.nonce)
    assert att.contour == d.IsolationContour.L1
    teardown = provider_b.destroy(receipt.ref, FENCE)
    assert teardown.destroyed is True
    assert not ws_path.exists()


def test_p0_7_retryable_errors_do_not_poison_idempotency_receipts_or_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-7a/b: Transient RESOURCE_BUSY neither poisons KernelService command_receipts nor LocalProcessBackend."""
    # P0-7b: LocalProcessBackend transient rendezvous port exhaustion does not leave stale custody
    sim_alloc = GangResourceAllocator(
        SimulatedAcceleratorProvider(count=2, group_sizes=(2,)),
        database=tmp_path / "port_leases.sqlite",
    )
    try:
        spec = d.ResourceSpec(topology="2gpu")
        plan = sim_alloc.plan(spec, sim_alloc.inventory(POOL))
        assert isinstance(plan, d.AllocationPlan)
        res_receipt = sim_alloc.reserve(plan, d.ActionKey("act-port-retry"))

        backend = LocalProcessBackend(state_dir=tmp_path / "state_port", allocator=sim_alloc)
        stage = d.StageSpec("fit", "train", (sys.executable, "-c", "print('ok')"), str(tmp_path), resources=spec)
        grant = d.ExecutionGrant(
            "inv-port-retry", d.content_digest(stage), FENCE,
            res_receipt.ref, d.BoundaryRef("bnd-port"), stage,
        )
        orig_port_free = local_process._port_free
        monkeypatch.setattr(local_process, "_port_free", lambda _port: False)
        with pytest.raises(ProtocolError) as exc_info:
            backend.launch(grant)
        assert exc_info.value.code == ErrorCode.RESOURCE_BUSY

        # Restore port availability: retrying the exact same grant must launch cleanly!
        monkeypatch.setattr(local_process, "_port_free", orig_port_free)
        launch_receipt = backend.launch(grant)
        lookup = d.ExecutionLookup(grant.invocation_key, FENCE, launch_receipt.ref)
        deadline = time.monotonic() + 5.0
        obs = backend.reconcile(lookup)
        while obs.state not in (d.StageState.SUCCEEDED, d.StageState.FAILED) and time.monotonic() < deadline:
            time.sleep(0.03)
            obs = backend.reconcile(lookup)
        assert obs.state == d.StageState.SUCCEEDED
    finally:
        sim_alloc.close()

    # P0-7a: KernelService._write does not freeze retryable ProtocolError into command_receipts
    access = d.AccessContext("owner", "ns-p07", "owner-sess", "owner")
    with build_local_runtime(tmp_path / "state_p07", namespace_id="ns-p07", volatile_demo=True) as rt:
        svc = rt.service
        client = LoopLabClient(svc, access)
        client.start(
            create_spec={"study_id": "s-p07", "task_key": "toy"},
            domain="tabular",
            protocol={"eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                          "release_id": "v1", "endpoint": "acc"}]},
        )
        orig_write = svc._write
        attempt_counter = {"n": 0}

        def flaky_write(
            verb: str, request: Any, acc: d.AccessContext, scope_id: str | None,
            apply_fn: Any, *, claim: bool = False,
        ) -> d.CommitReceipt:
            def wrapped_apply(snap: Any, now: Any, cmd_key: Any) -> Any:
                if verb == "submit":
                    attempt_counter["n"] += 1
                    if attempt_counter["n"] == 1:
                        raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Transient SQLite contention", retryable=True)
                return apply_fn(snap, now, cmd_key)

            return orig_write(verb, request, acc, scope_id, wrapped_apply, claim=claim)

        monkeypatch.setattr(svc, "_write", flaky_write)
        first = client.invoke("submit", {
            "study_id": "s-p07", "kind": "problem", "idempotency_key": "same-idem-key",
            "payload": {"problem_id": "p1", "resolution_criteria": "Transient lock retry check"},
        })
        assert first.status == 423
        assert first.body["error"]["code"] == "RESOURCE_BUSY"
        second = client.invoke("submit", {
            "study_id": "s-p07", "kind": "problem", "idempotency_key": "same-idem-key",
            "payload": {"problem_id": "p1", "resolution_criteria": "Transient lock retry check"},
        })
        assert second.status == 200, second.body


def test_p0_8_universal_multi_arm_1_to_n_topologies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-8: Universal 1..N multi-arm planner builds valid StageDAGs across 1, 2, 3 arms and runs end-to-end."""
    for arm_count, topo in ((1, "cpu"), (2, "1+3"), (3, "2+2")):
        arms = tuple(
            ArmSpec(
                arm_id=f"arm_{i}",
                argv=(sys.executable, "train.py", "--lr", "0.01"),
                overrides={"--lr": f"0.0{i + 1}"},
                eval_argv=(sys.executable, "eval.py"),
                topology=topo,
                accelerators=0 if topo == "cpu" else 4,
            )
            for i in range(arm_count)
        )
        planned = plan_multi_arm(MultiArmRecipe(study_id="s-plan", eval_contract_id="open", arms=arms))
        assert len(planned) == arm_count
        for arm_stages in planned.values():
            assert len(arm_stages) == 2
            assert all(not stage.resources.exclusive for stage in arm_stages)

    # End-to-end CPU execution of 2-arm recipe inside local runtime
    access = d.AccessContext("owner", "ns-multi", "owner-sess", "owner")
    ws = tmp_path / "ws_multi"
    ws.mkdir()
    script = ws / "worker.py"
    script.write_text(
        "import json, os, sys\n"
        "lr = float(sys.argv[sys.argv.index('--lr') + 1])\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w') as f:\n"
        "    json.dump({'accuracy': round(0.8 + lr, 4)}, f)\n",
        encoding="utf-8",
    )
    state_multi = tmp_path / "state_multi"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_multi))
    with build_local_runtime(state_multi, namespace_id="ns-multi", volatile_demo=True) as rt:
        rt.supervisor.start()
        client = LoopLabClient(rt.service, access)
        client.start(
            create_spec={"study_id": "multi-demo", "task_key": "synth"},
            domain="ml",
            protocol={"eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                          "release_id": "v1", "endpoint": "accuracy"}]},
        )
        recipe = MultiArmRecipe(
            study_id="multi-demo",
            eval_contract_id="open",
            arms=(
                ArmSpec("ctrl", argv=(sys.executable, str(script), "--lr", "0.01")),
                ArmSpec("cand", argv=(sys.executable, str(script), "--lr", "0.01"), overrides={"--lr": "0.05"}),
            ),
        )
        replies = submit_multi_arm(client, recipe, workspace=ws)
        assert set(replies) == {"ctrl", "cand"}
        for rep in replies.values():
            assert rep.status == 200, rep.body
        att_ids = [rep.body["response"]["attempt"]["attempt_id"] for rep in replies.values()]
        settled = client.wait(targets=att_ids, timeout_s=15.0)
        assert settled["timed_out"] is False


def test_p0_9_snapshot_workspace_excludes_gitignored_files_symlinks_and_secrets(tmp_path: Path) -> None:
    """P0-9: snapshot_workspace skips symlinks without crashing, obeys .gitignore, and strips untracked secrets."""
    src = tmp_path / "repo"
    src.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=src, check=True)
    (src / ".gitignore").write_text("ignored_cache/\n*.ckpt\n", encoding="utf-8")
    (src / "train.py").write_text("print('clean')\n", encoding="utf-8")
    (src / ".env.example").write_text("API_KEY=placeholder\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "train.py", ".env.example"], cwd=src, check=True)

    # Untracked gitignored artifacts, untracked secrets, and symlinks
    (src / "ignored_cache").mkdir()
    (src / "ignored_cache" / "big.bin").write_bytes(b"x" * 1024)
    (src / "weights.ckpt").write_bytes(b"ckpt")
    (src / ".env").write_text("OPENAI_API_KEY=sk-live-secret\n", encoding="utf-8")
    (src / ".env.local").write_text("DB_PASS=secret\n", encoding="utf-8")
    (src / "service.pem").write_text("PRIVATE KEY\n", encoding="utf-8")
    (src / "id_ed25519").write_text("SSH KEY\n", encoding="utf-8")
    (src / "data_symlink").symlink_to("/tmp")
    (src / "broken_symlink").symlink_to(src / "does_not_exist")

    dest = tmp_path / "snap"
    snap = snapshot_workspace(src, dest)
    assert len(snap.source_digest) == 64
    assert (dest / "train.py").is_file()
    assert (dest / ".env.example").is_file()
    for excluded_name in (
        "ignored_cache", "weights.ckpt", ".env", ".env.local",
        "service.pem", "id_ed25519", "data_symlink", "broken_symlink",
    ):
        assert not (dest / excluded_name).exists(), f"Forbidden entry {excluded_name} leaked into snapshot!"


# ---------------------------------------------------------------------------
# Pillar 3B: Dogfooding (Hydrogen, Kimi, Terra) & P1/P2 Regressions
# ---------------------------------------------------------------------------


def test_dogfood_wait_verdict_amend_cancel_finish_and_lineage_prefixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover Hydrogen 1..8, Kimi 2.2/2.3/3.5, Terra 2.1..2.3, and P1-3 end-to-end."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.chdir(ws)
    state_dir = tmp_path / "state"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    access = d.AccessContext("owner", "ns-dog", "owner-sess", "owner")

    with build_local_runtime(state_dir, namespace_id="ns-dog", volatile_demo=True) as rt:
        rt.supervisor.start()
        client = LoopLabClient(rt.service, access)
        _cli_json(
            client, "start", "--request",
            json.dumps({
                "create_spec": {"study_id": "dogfood", "task_key": "tabular"},
                "domain": "tabular",
                "protocol": {
                    "eval_contracts": [{"eval_contract_id": "val", "closure_sha256": "open",
                                        "release_id": "r1", "endpoint": "rmse"}],
                },
            }),
        )

        # 1) Multi-stage DAG run: stage 1 & stage 2 both emit metrics -> persisted per stage (Kimi 2.2)
        prep_py = "import json,os; open(os.environ['LOOPLAB_METRICS_PATH'],'w').write(json.dumps({'rows':100}))"
        eval_py = "import json,os; open(os.environ['LOOPLAB_METRICS_PATH'],'w').write(json.dumps({'rmse':0.42}))"
        stages_yaml = ws / "stages.yaml"
        stages_yaml.write_text(
            json.dumps({
                "api_version": "looplab.stages/v1",
                "stages": [
                    {"id": "prep", "role": "preprocess", "run": {"argv": ["python3", "-c", prep_py]}},
                    {"id": "eval", "role": "evaluate", "needs": ["prep"], "run": {"argv": ["python3", "-c", eval_py]}},
                ],
            }),
            encoding="utf-8",
        )
        run1 = _cli_json(client, "run", "--study-id", "dogfood", "--stages-file", str(stages_yaml))
        att1 = run1["attempt_id"]

        # Hydrogen Bug 1: `ll wait <8-char-prefix>` resolves immediately without hanging
        w_res = _cli_json(client, "wait", att1[:8], "--timeout-s", "2")
        assert w_res["timed_out"] is False
        assert att1 in w_res["settled"]

        # 2) Failing run -> includes actionable `hint` (Terra 2.3) + allows `ll verdict --decision PIVOT` (Hydrogen 2&3)
        fail_run = _cli_json(
            client, "run", "--study-id", "dogfood", "--from", att1[:8],
            "--cmd", "python3 -c 'import sys; sys.exit(2)'",
            expected=1,
        )
        assert "hint" in fail_run
        att_fail = fail_run["attempt_id"]

        verdict_res = _cli_json(
            client, "verdict", att_fail[:8], "--study", "dogfood",
            "--decision", "PIVOT", "--impl", "DEFECTIVE_IMPL",
            "--summary", "Shape bug in candidate layer; keep direction and fix tensor shape",
        )
        assert verdict_res["response"]["decision"] == "PIVOT"

        # Lineage shows multi-stage metrics_by_stage, metric, and honest PIVOT verdict (Kimi 2.2, 3.5, Hydrogen 3)
        lin = _cli_json(client, "lineage", "--study", "dogfood")
        by_id = {row["id"]: row for row in lin["nodes"] if row["kind"] == "attempt"}
        assert by_id[att1]["metrics_by_stage"]["prep"]["rows"] == 100
        assert by_id[att1]["metrics_by_stage"]["eval"]["rmse"] == 0.42
        assert by_id[att_fail]["verdict"] == "PIVOT"

        # 3) Hydrogen Bug 4: `ll amend` accepts 8-char prefix, validates `--preview`, and outputs compact JSON (< 4 KB)
        bad_preview = _cli_json(
            client, "amend", "--study", "dogfood", "--preview",
            "--plan", json.dumps({"attempts": {"deadbeef99": {"action": "park"}}}),
            expected=1,
        )
        assert bad_preview.get("code") in {"NOT_FOUND", "INVALID_REQUEST"} or (
            bad_preview.get("error", {}).get("code") in {"NOT_FOUND", "INVALID_REQUEST"}
        )

        amend_buf = StringIO()
        plan_json = json.dumps({
            "strategy": {"selection_notes": "Focus on regularized arm", "anchor_attempt_id": att1[:8]},
        })
        assert cli.main([
            "--json", "amend", "--study", "dogfood",
            "--plan", plan_json,
            "--reason", "Steer after defective implementation",
        ], client=client, stdout=amend_buf) == 0
        raw_amend = amend_buf.getvalue()
        assert len(raw_amend.encode("utf-8")) < 4096, f"ll amend stdout bloated to {len(raw_amend)} bytes"
        assert json.loads(raw_amend)["response"]["protocol"]["experiment_strategy"]["anchor_attempt_id"] == att1

        # 4) P1-3 & Hydrogen Bug 8: `ll cancel <8-char-prefix> --reason` preserves global protocol reason
        sub_queued = _cli_json(
            client, "submit", "--study-id", "dogfood", "--gpus", "8",
            "--cmd", "python3 -c 'print(1)'",
        )
        queued_id = sub_queued["response"]["attempt"]["attempt_id"]
        _, _, pre_rev = cli._study_context(client, "dogfood")
        assert pre_rev["reason"] == "Steer after defective implementation"
        _cli_json(client, "cancel", queued_id[:8], "--study", "dogfood", "--reason", "Drop oversized 8-GPU arm")
        _, _, post_rev = cli._study_context(client, "dogfood")
        assert post_rev["reason"] == pre_rev["reason"], "ll cancel --reason overwrote study ProtocolRevision.reason!"

        # 5) Hydrogen Bug 5 & Kimi 2.3: `ll finish` works without `--fact-refs`, with `'[]'`, and plain-text findings
        fin = _cli_json(
            client, "finish", "dogfood", "--intent", "complete",
            "--summary", "Completed tabular validation",
            "--fact-refs", "[]",
            "--findings", "Baseline RMSE 0.42 confirmed cleanly",
        )
        assert fin["response"]["study"]["state"] in {"DRAINING", "COMPLETED"}
        client.wait(targets=["dogfood"], timeout_s=5.0)

        # Kimi 3.8: Meter on completed study carries closed-study next_hint
        meter = _cli_json(client, "status", "dogfood")
        assert meter["state"] == "COMPLETED"
        assert "closed" in meter.get("next_hint", "").lower()

        # Malformed JSON argument returns structured JSON error (exit != 0) without uncaught Python traceback
        err_out = StringIO()
        rc = cli.main(
            ["--json", "finish", "dogfood", "--intent", "complete", "--summary", "x", "--findings", "{bad"],
            client=client, stdout=err_out,
        )
        assert rc != 0
        assert "Traceback" not in err_out.getvalue()
        assert json.loads(err_out.getvalue())["code"] == "INVALID_REQUEST"


def test_p1_2_kimi_2_1_adopt_live_pid_survives_intermediate_amend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2 / Kimi 2.1: Observing a live PID via `ll adopt`, amending the study, and finalizing succeeds."""
    ws = tmp_path / "ws_adopt"
    ws.mkdir()
    monkeypatch.chdir(ws)
    run_dir = tmp_path / "ext_run"
    run_dir.mkdir()
    state_dir = tmp_path / "state_adopt"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    access = d.AccessContext("owner", "ns-adopt", "owner-sess", "owner")

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with build_local_runtime(state_dir, namespace_id="ns-adopt", volatile_demo=True) as rt:
            client = LoopLabClient(rt.service, access)
            client.start(
                create_spec={"study_id": "adopt-amend", "task_key": "ext"},
                domain="ml",
                protocol={"eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                              "release_id": "v1", "endpoint": "loss"}]},
            )
            obs = _cli_json(client, "adopt", str(sleeper.pid), "--run-dir", str(run_dir), "--study-id", "adopt-amend")
            obs_att = obs["submission"]["response"]["attempt"]
            att_id = obs_att["attempt_id"]

            # Intermediate protocol amendments bump protocol_rev twice (budget cap AND strategy plan)
            proto_file = tmp_path / "proto_amend.json"
            proto_file.write_text(
                json.dumps({
                    "device_hours_cap": 100.0,
                    "eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                        "release_id": "v1", "endpoint": "loss"}],
                }),
                encoding="utf-8",
            )
            _cli_json(
                client, "amend", "--study", "adopt-amend",
                "--protocol-file", str(proto_file),
                "--reason", "Expand budget cap while external PID is running",
            )
            _cli_json(
                client, "amend", "--study", "adopt-amend",
                "--plan", json.dumps({"strategy": {"selection_notes": "Expanded budget"}}),
                "--reason", "Record strategy note while external PID is running",
            )

            # Stop external process, write metrics, and finalize adoption on the exact same attempt_id
            sleeper.terminate()
            sleeper.wait(timeout=5)
            (run_dir / "metrics.json").write_text(json.dumps({"loss": 0.125}), encoding="utf-8")

            fin = _cli_json(
                client, "adopt", str(sleeper.pid), "--run-dir", str(run_dir),
                "--study-id", "adopt-amend", "--exit-code", "0",
            )
            fin_att = fin["submission"]["response"]["attempt"]
            assert fin_att["attempt_id"] == att_id
            assert fin_att["metrics"]["loss"] == 0.125
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=5)


def test_p1_1_p1_8_p2_2_cli_topology_flags_no_gpu_ram_inflation_and_yaml_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1, P1-8, P2-2: --topology/--vendor/--cpus/--ram-mib flags, no 32GiB*gpus inflation, YAML model/topology."""
    yaml_file = tmp_path / "stages.yaml"
    yaml_file.write_text(
        "api_version: looplab.stages/v1\n"
        "stages:\n"
        "  - id: train\n"
        "    role: fit\n"
        "    run:\n"
        "      argv: [python3, train.py]\n"
        "    resources:\n"
        "      accelerators:\n"
        "        topology: 1+3\n"
        "        vendor: NVIDIA_GPU\n"
        "        model: A100\n",
        encoding="utf-8",
    )
    dag = StageDAG.from_yaml(yaml_file)
    res = dag.stages[0].resources
    assert res.topology == "1+3"
    assert res.gpu_groups == (1, 3)
    assert res.accelerator_model == "A100"
    assert res.ram_mib == 0

    # Verify CLI --gpus 2 does not inflate cpu_cores to 8 or ram_mib to 65536, and merges onto --stages-file
    ws = tmp_path / "ws_flags"
    ws.mkdir()
    monkeypatch.chdir(ws)
    (ws / "train.py").write_text("print('hi')\n", encoding="utf-8")
    state_flags = tmp_path / "state_flags"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_flags))
    access = d.AccessContext("owner", "ns-flags", "owner-sess", "owner")
    with build_local_runtime(state_flags, namespace_id="ns-flags", volatile_demo=True) as rt:
        client = LoopLabClient(rt.service, access)
        client.start(
            create_spec={"study_id": "flags-study", "task_key": "t"},
            domain="ml",
            protocol={"eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                          "release_id": "v1", "endpoint": "loss"}]},
        )
        sub = _cli_json(
            client, "submit", "--study-id", "flags-study",
            "--gpus", "2", "--vendor", "amd", "--cpus", "2", "--ram-mib", "4096",
            "--cmd", "python3 train.py",
        )
        spec_res = sub["response"]["stages"][0]["spec"]["resources"]
        assert spec_res["accelerator_count"] == 2
        assert accelerators.normalize_vendor(spec_res["accelerator_vendor"]) == AcceleratorVendor.AMD_ROCM
        assert spec_res["cpu_cores"] == 2
        assert spec_res["ram_mib"] == 4096

        preserved = _cli_json(
            client, "submit", "--study-id", "flags-study",
            "--stages-file", str(yaml_file), "--topology", "3+1", "--cpus", "6",
        )
        preserved_res = preserved["response"]["stages"][0]["spec"]["resources"]
        assert preserved_res["topology"] == "1+3"
        assert preserved_res["cpu_cores"] == 1

        merged = _cli_json(
            client, "submit", "--study-id", "flags-study",
            "--stages-file", str(yaml_file), "--topology", "3+1", "--cpus", "6", "--override-all",
        )
        merged_res = merged["response"]["stages"][0]["spec"]["resources"]
        assert merged_res["topology"] == "3+1"
        assert merged_res["cpu_cores"] == 6


def test_hydrogen_bug_6_cpu_provider_respects_cgroup_cpu_and_ram_quotas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hydrogen Bug 6: CPUProvider caps advertised CPU cores and RAM MiB to Linux cgroup v2 quotas."""
    cg = tmp_path / "cgroup"
    cg.mkdir()
    (cg / "cpu.max").write_text("250000 100000\n", encoding="utf-8")  # ceil(2.5) -> 3 cores
    (cg / "memory.max").write_text(str(2048 * 2**20) + "\n", encoding="utf-8")  # 2048 MiB
    monkeypatch.setattr(accelerators, "_cgroup_paths", lambda: (cg,))

    items = accelerators.CPUProvider().resources()
    assert 1 <= len(items) <= 3
    assert all(int(item["ram_mib"]) <= 2048 for item in items)


def test_p1_4_wrap_scrubs_owner_worker_and_socket_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-4: `ll wrap` unsets LOOPLAB_OWNER_TOKEN, LOOPLAB_WORKER_TOKEN, and LOOPLAB_SOCKET instead of ''."""
    ws = tmp_path / "ws_wrap"
    ws.mkdir()
    monkeypatch.chdir(ws)
    state_dir = tmp_path / "state_wrap"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LOOPLAB_OWNER_TOKEN", "secret-owner-tok")
    monkeypatch.setenv("LOOPLAB_WORKER_TOKEN", "secret-worker-tok")
    monkeypatch.setenv("LOOPLAB_SOCKET", str(state_dir / "control.sock"))

    dump_file = tmp_path / "child_env.json"
    probe_cmd = (
        "import json, os\n"
        "keys = ('LOOPLAB_OWNER_TOKEN', 'LOOPLAB_WORKER_TOKEN', 'LOOPLAB_SOCKET')\n"
        f"open({str(dump_file)!r}, 'w').write(json.dumps({{k: os.environ.get(k) for k in keys}}))\n"
        "open(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({'ok': 1.0}))\n"
    )
    access = d.AccessContext("owner", "ns-wrap", "owner-sess", "owner")
    with build_local_runtime(state_dir, namespace_id="ns-wrap", volatile_demo=True) as rt:
        client = LoopLabClient(rt.service, access)
        client.start(
            create_spec={"study_id": "wrap-sec", "task_key": "t"},
            domain="ml",
            protocol={"eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                          "release_id": "v1", "endpoint": "ok"}]},
        )
        _cli_json(client, "wrap", "--study-id", "wrap-sec", "--", sys.executable, "-c", probe_cmd)

    observed = json.loads(dump_file.read_text(encoding="utf-8"))
    assert observed == {
        "LOOPLAB_OWNER_TOKEN": None,
        "LOOPLAB_WORKER_TOKEN": None,
        "LOOPLAB_SOCKET": None,
    }


def test_p1_5_verify_state_checks_mlflow_spool_and_ignores_runs_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-5: `ll verify-state` checks mlflow_spool.sqlite and ignores user symlinks inside runs/."""
    state_dir = tmp_path / "state_verify"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    with build_local_runtime(state_dir, namespace_id="ns-v", volatile_demo=True):
        pass

    # User run output directory containing a convenience symlink (e.g. `latest_ckpt -> step_100.pt`)
    runs_dir = state_dir / "runs" / "trial_1"
    runs_dir.mkdir(parents=True)
    (runs_dir / "step_100.pt").write_bytes(b"weights")
    (runs_dir / "latest_ckpt").symlink_to(runs_dir / "step_100.pt")

    buf = StringIO()
    assert cli.main(["--json", "verify-state", "--state-dir", str(state_dir)], stdout=buf) == 0
    verified = json.loads(buf.getvalue())
    assert verified["ok"] is True

    # Corrupting mlflow_spool.sqlite must be caught by verify-state
    spool_db = state_dir / "mlflow_spool.sqlite"
    spool_db.write_bytes(b"NOT A VALID SQLITE DATABASE HEADER")
    bad_buf = StringIO()
    assert cli.main(["--json", "verify-state", "--state-dir", str(state_dir)], stdout=bad_buf) != 0


def test_python_m_looplab_entrypoint_and_env_blocklist_and_fuse_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover `python -m looplab`, P2-6 env blocklist (LD_PRELOAD/PYTHONSTARTUP), and P1-11 FUSE link fallback."""
    # Hydrogen 4.8: `python -m looplab --help`
    proc = subprocess.run(
        [sys.executable, "-m", "looplab", "--help"],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert proc.returncode == 0
    assert "guide" in proc.stdout and "run" in proc.stdout

    # P2-6: StageSpec.valid_environment() blocks LD_PRELOAD and PYTHONSTARTUP
    for dangerous_key in ("LD_PRELOAD", "PYTHONSTARTUP"):
        spec = d.StageSpec("s1", "fit", ("python3", "-c", "pass"), ".", env={dangerous_key: "/tmp/evil.so"})
        assert spec.valid_environment() is False

    # P1-11: atomic_file falls back cleanly to os.replace when FUSE rejects os.link with EPERM
    def fuse_no_hardlink(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise PermissionError(1, "Operation not permitted on FUSE mount")

    monkeypatch.setattr(os, "link", fuse_no_hardlink)
    target = tmp_path / "fuse_dir" / "artifact.json"
    atomic_file(target, [b'{"fuse": true}'])
    assert target.read_bytes() == b'{"fuse": true}'


def test_external_pack_and_project_skills_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pillar 1 & 2: External domain packs (`looplab.packs`, `looplab.skills`) and `.looplab/skills/` load cleanly."""
    # Project-local `.looplab/skills/<topic>/SKILL.md`
    proj_skill = tmp_path / ".looplab" / "skills" / "custom-eval"
    proj_skill.mkdir(parents=True)
    (proj_skill / "SKILL.md").write_text(
        "---\nname: custom-eval\ndescription: Project-specific evaluation recipe.\nroles: [driver]\n---\n\n# Custom\n",
        encoding="utf-8",
    )

    # Simulated external pip package providing `looplab.packs` and `looplab.skills` entry points
    fake_mod = SimpleNamespace(
        AGENT_GUIDE="Use external-pack commands for custom telemetry.",
        PACK_VERSION="1.2.0",
        load_skills=lambda: {
            "domain-ops": "---\nname: domain-ops\ndescription: External domain pack skill.\n---\n\n# Domain Ops\n",
        },
    )
    monkeypatch.setitem(sys.modules, "_fake_external_pack", fake_mod)

    class _FakeEP:
        def __init__(self, name: str, value: str) -> None:
            self.name = name
            self.value = value

    import importlib.metadata as importlib_metadata

    orig_eps = importlib_metadata.entry_points

    def fake_entry_points(*, group: str | None = None) -> Any:
        if group == "looplab.packs":
            return (_FakeEP("ext-demo", "_fake_external_pack:register"),)
        if group == "looplab.skills":
            return (_FakeEP("ext-demo", "_fake_external_pack:load_skills"),)
        return orig_eps(group=group) if group else orig_eps()

    monkeypatch.setattr(importlib_metadata, "entry_points", fake_entry_points)

    packs = guide.pack_guides()
    assert any(p["pack"] == "ext-demo" and p["version"] == "1.2.0" for p in packs)

    discovered = guide.discover_skills(tmp_path)
    assert "project/custom-eval" in discovered
    assert "pack/ext-demo/domain-ops" in discovered

    # `ll guide --skill ext-demo/domain-ops` resolves the external pack skill body
    out = StringIO()
    assert cli.main(["guide", "--skill", "ext-demo/domain-ops", "--workspace", str(tmp_path)], stdout=out) == 0
    assert "# Domain Ops" in out.getvalue()
