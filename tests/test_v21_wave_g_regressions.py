"""Wave G regression tests closing all 2 P0 + 9 P1 findings from REPORT_OPUS_PROD_VALIDATION."""

from __future__ import annotations

import errno
from hashlib import sha256
from importlib import metadata as importlib_metadata
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import types
from typing import Any

import pytest

from looplab.adapters.artifacts import local_cas
from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore, atomic_file
from looplab.adapters.authority.sqlite_store import _publish_file
from looplab.adapters.compute.accelerators import AcceleratorVendor
from looplab.adapters.compute.allocator import GangResourceAllocator
from looplab.adapters.compute.cluster_adapters import CommandResult, SSHComputeBackend
from looplab.adapters.isolation.backends import L1SupervisedBoundary, L2HostBoundary
from looplab.adapters.isolation.profiles import ProfileIsolationProvider
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.sdk import LoopLabClient
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.workspace import snapshot_workspace


POOL = d.PoolRef("local")
FENCE = d.ExecutionFence("inc-wave-g", 1)


def _cli_json(client: LoopLabClient, *argv: str, expected_rc: int = 0) -> dict[str, Any]:
    out = StringIO()
    rc = cli.main([*argv, "--json"], client=client, stdout=out)
    assert rc == expected_rc, f"CLI {argv} rc={rc} stdout={out.getvalue()}"
    return json.loads(out.getvalue())


def test_wave_g_p0_1_aged_gang_prevents_bypass_when_own_gpus_marked_externally_busy(tmp_path: Path) -> None:
    """P0-1: Real nvidia-smi flags own active GPUs as externally_busy; aged 4-GPU gang must not starve."""
    clock = [0.0]
    own_busy_indices: set[int] = set()
    foreign_busy_indices: set[int] = set()

    class RealHostLikeGPUProvider:
        def resources(self, pool: d.PoolRef) -> tuple[d.JSONMap, ...]:
            rows: list[d.JSONMap] = [
                {"id": f"cpu:local:{i}", "kind": "cpu", "node": "local", "ram_mib": 65536}
                for i in range(16)
            ]
            for idx in range(4):
                is_busy = idx in own_busy_indices or idx in foreign_busy_indices
                rows.append({
                    "id": f"nvidia:GPU-REAL-{idx}",
                    "kind": "accelerator",
                    "vendor": str(AcceleratorVendor.NVIDIA_GPU),
                    "model": "A100",
                    "memory_mib": 81920,
                    "node": "local",
                    "group": "0",
                    "gpu_index": idx,
                    "externally_busy": is_busy,
                })
            return tuple(rows)

    alloc = GangResourceAllocator(
        RealHostLikeGPUProvider(), database=tmp_path / "alloc_p01.sqlite",
        aging_s=5.0, clock=lambda: clock[0],
    )
    try:
        one_gpu = d.ResourceSpec(accelerator_count=1, accelerator_vendor="nvidia")
        four_gpu = d.ResourceSpec(accelerator_count=4, accelerator_vendor="nvidia", gang=True)

        # Round 0: LoopLab's own 1-GPU job leases GPU 0 and binds execution (ACTIVE);
        # nvidia-smi then reports GPU 0 as externally_busy.
        alloc.enqueue(one_gpu, POOL, d.ActionKey("own-small-0"))
        r0 = alloc.dispatch(POOL)
        assert r0 is not None
        alloc.bind_execution(r0.ref, "inv-own-0", FENCE, one_gpu, runner_id="local")
        own_busy_indices.add(0)

        # Enqueue 4-GPU gang and advance clock past aging threshold.
        alloc.enqueue(four_gpu, POOL, d.ActionKey("big-4gpu"))
        clock[0] = 10.0

        # Continuous stream of 1-GPU jobs MUST NOT bypass the aged 4-GPU gang.
        for i in range(1, 6):
            alloc.enqueue(one_gpu, POOL, d.ActionKey(f"bypass-{i}"))
            assert alloc.dispatch(POOL) is None, f"1-GPU job bypassed aged 4-GPU gang on round {i}"

        # Once our own 1-GPU job releases GPU 0, the aged 4-GPU gang immediately takes all 4 GPUs.
        alloc.release(r0.ref, d.ReleaseProof("inv-own-0", FENCE, "evidence:done", tree_terminated=True))
        own_busy_indices.clear()
        granted_big = alloc.dispatch(POOL)
        assert granted_big is not None
        assert granted_big.ref.reservation_id == "big-4gpu"

        # Clean up big-4gpu, then verify P0-3 STILL holds when a FOREIGN process holds GPU 3.
        alloc.bind_execution(granted_big.ref, "inv-big", FENCE, four_gpu, runner_id="local")
        alloc.release(granted_big.ref, d.ReleaseProof("inv-big", FENCE, "evidence:done", tree_terminated=True))
        foreign_busy_indices.add(3)
        alloc.enqueue(four_gpu, POOL, d.ActionKey("big-blocked-foreign"))
        clock[0] = 30.0
        alloc.enqueue(one_gpu, POOL, d.ActionKey("small-while-foreign-busy"))
        dispatched = alloc.dispatch(POOL)
        assert dispatched is not None
        assert dispatched.ref.reservation_id == "bypass-1"
    finally:
        alloc.close()


def test_wave_g_p0_2_multistage_dag_preserves_endpoint_when_followed_by_benchmark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-2: prep -> train -> eval(acc=0.81) -> bench(latency_ms=7.0) keeps attempt.metrics['acc']==0.81 & Δmetric."""
    ws = tmp_path / "ws_dag"
    ws.mkdir()
    monkeypatch.chdir(ws)
    (ws / "step.py").write_text(
        "import json, os, sys\n"
        "payload = json.loads(sys.argv[1])\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w', encoding='utf-8') as f:\n"
        "    json.dump(payload, f)\n",
        encoding="utf-8",
    )
    stages_yaml = tmp_path / "dag.yaml"
    stages_yaml.write_text(
        "api_version: looplab.stages/v1\n"
        "stages:\n"
        "  - id: prep\n"
        "    role: prepare\n"
        f"    run: {{argv: [{json.dumps(sys.executable)}, step.py, '{{\"rows\": 100}}']}}\n"
        "  - id: train\n"
        "    role: fit\n"
        "    needs: [prep]\n"
        f"    run: {{argv: [{json.dumps(sys.executable)}, step.py, '{{\"loss\": 0.2}}']}}\n"
        "  - id: eval\n"
        "    role: postprocess\n"
        "    needs: [train]\n"
        f"    run: {{argv: [{json.dumps(sys.executable)}, step.py, '{{\"acc\": 0.81}}']}}\n"
        "  - id: bench\n"
        "    role: postprocess\n"
        "    needs: [eval]\n"
        f"    run: {{argv: [{json.dumps(sys.executable)}, step.py, '{{\"latency_ms\": 7.0}}']}}\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "state_dag"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    access = d.AccessContext("owner", "ns-dag", "owner-sess", "owner")
    with build_local_runtime(state_dir, namespace_id="ns-dag", volatile_demo=True) as rt:
        rt.supervisor.start()
        client = LoopLabClient(rt.service, access)
        client.start(
            create_spec={"study_id": "s-dag", "task_key": "cls"},
            domain="ml",
            protocol={"eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                          "release_id": "v1", "endpoint": "acc", "direction": "max"}]},
        )
        ctrl = _cli_json(
            client, "run", "--study-id", "s-dag",
            "--cmd", f"{sys.executable} step.py '{{\"acc\": 0.75}}'",
        )
        ctrl_id = ctrl["attempt_id"]
        cand = _cli_json(
            client, "run", "--study-id", "s-dag",
            "--from", ctrl_id[:8], "--vs", ctrl_id[:8],
            "--stages-file", str(stages_yaml),
        )
        cand_id = cand["attempt_id"]

        snap = client.status(study_id="s-dag", detail="full")
        cand_att = next(a for a in snap["attempts"] if a["attempt_id"] == cand_id)
        assert cand_att["metrics"]["acc"] == pytest.approx(0.81)
        assert cand_att["metrics"]["latency_ms"] == pytest.approx(7.0)

        lineage = _cli_json(client, "lineage", "--study", "s-dag")
        by_id = {row["id"]: row for row in lineage["nodes"] if row["kind"] == "attempt"}
        assert by_id[cand_id]["metric_value"] == pytest.approx(0.81)
        assert by_id[cand_id]["metric_delta"] == pytest.approx(0.06)
        assert by_id[cand_id]["metrics_by_stage"]["eval"]["acc"] == pytest.approx(0.81)
        assert by_id[cand_id]["metrics_by_stage"]["bench"]["latency_ms"] == pytest.approx(7.0)


def test_wave_g_p1_1_multiple_endpoint_leaves_never_cherry_pick_best_of_n(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1: Two parallel score leaves with endpoint must not silently pick max; record ambiguity diagnostic."""
    ws = tmp_path / "ws_multi_leaf"
    ws.mkdir()
    monkeypatch.chdir(ws)
    (ws / "step.py").write_text(
        "import json, os, sys\n"
        "payload = json.loads(sys.argv[1])\n"
        "with open(os.environ['LOOPLAB_METRICS_PATH'], 'w', encoding='utf-8') as f:\n"
        "    json.dump(payload, f)\n",
        encoding="utf-8",
    )
    stages_yaml = tmp_path / "parallel_eval.yaml"
    stages_yaml.write_text(
        "api_version: looplab.stages/v1\n"
        "stages:\n"
        "  - id: train\n"
        "    role: fit\n"
        f"    run: {{argv: [{json.dumps(sys.executable)}, step.py, '{{\"loss\": 0.3}}']}}\n"
        "  - id: eval_a\n"
        "    role: postprocess\n"
        "    needs: [train]\n"
        f"    run: {{argv: [{json.dumps(sys.executable)}, step.py, '{{\"acc\": 0.99}}']}}\n"
        "  - id: eval_b\n"
        "    role: postprocess\n"
        "    needs: [train]\n"
        f"    run: {{argv: [{json.dumps(sys.executable)}, step.py, '{{\"acc\": 0.50}}']}}\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "state_multi_leaf"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    access = d.AccessContext("owner", "ns-mlf", "owner-sess", "owner")
    with build_local_runtime(state_dir, namespace_id="ns-mlf", volatile_demo=True) as rt:
        rt.supervisor.start()
        client = LoopLabClient(rt.service, access)
        client.start(
            create_spec={"study_id": "s-mlf", "task_key": "cls"},
            domain="ml",
            protocol={"eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                          "release_id": "v1", "endpoint": "acc", "direction": "max"}]},
        )
        run = _cli_json(client, "run", "--study-id", "s-mlf", "--stages-file", str(stages_yaml))
        snap = client.status(study_id="s-mlf", detail="full")
        att = next(a for a in snap["attempts"] if a["attempt_id"] == run["attempt_id"])
        # Deterministic topological last (eval_b = 0.50), NOT cherry-picked best-of-N (0.99)
        assert att["metrics"]["acc"] == pytest.approx(0.50)
        assert att["plan"]["ambiguous_endpoint_stages"] == ["eval_a", "eval_b"]


def test_wave_g_p1_2_cli_flags_preserve_explicit_stage_resources_unless_override_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2: --cpus/--gpus/--timeout-s apply only to YAML stages lacking explicit declarations by default."""
    ws = tmp_path / "ws_p12"
    ws.mkdir()
    monkeypatch.chdir(ws)
    (ws / "run.py").write_text("print('ok')\n", encoding="utf-8")
    manifest = tmp_path / "mixed.yaml"
    manifest.write_text(
        "api_version: looplab.stages/v1\n"
        "stages:\n"
        "  - id: prep\n"
        "    role: prepare\n"
        "    run: {argv: [python3, run.py]}\n"
        "    resources: {cpu_cores: 1}\n"
        "    timeout_s: 60\n"
        "  - id: train\n"
        "    role: fit\n"
        "    needs: [prep]\n"
        "    run: {argv: [python3, run.py]}\n"
        "    resources:\n"
        "      cpu_cores: 2\n"
        "      accelerators: {vendor: NVIDIA_GPU, count: 2}\n"
        "  - id: eval\n"
        "    role: postprocess\n"
        "    needs: [train]\n"
        "    run: {argv: [python3, run.py]}\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "state_p12"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    access = d.AccessContext("owner", "ns-p12", "owner-sess", "owner")
    with build_local_runtime(state_dir, namespace_id="ns-p12", volatile_demo=True) as rt:
        client = LoopLabClient(rt.service, access)
        client.start(
            create_spec={"study_id": "s-p12", "task_key": "t"},
            domain="ml",
            protocol={"eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                          "release_id": "v1", "endpoint": "acc"}]},
        )
        sub = _cli_json(
            client, "submit", "--study-id", "s-p12",
            "--stages-file", str(manifest), "--cpus", "3", "--gpus", "4", "--timeout-s", "900",
        )
        by_stage = {s["stage_id"]: s["spec"] for s in sub["response"]["stages"]}
        # prep had explicit resources & timeout_s -> untouched
        assert by_stage["prep"]["resources"]["cpu_cores"] == 1
        assert by_stage["prep"]["resources"]["accelerator_count"] == 0
        assert by_stage["prep"]["timeout_s"] == 60
        # train had explicit resources (2 GPUs, 2 CPUs), no timeout_s -> resources untouched, timeout applied
        assert by_stage["train"]["resources"]["cpu_cores"] == 2
        assert by_stage["train"]["resources"]["accelerator_count"] == 2
        assert by_stage["train"]["timeout_s"] == 900
        # eval had no explicit resources or timeout -> receives CLI defaults
        assert by_stage["eval"]["resources"]["cpu_cores"] == 3
        assert by_stage["eval"]["resources"]["accelerator_count"] == 4
        assert by_stage["eval"]["timeout_s"] == 900

        # Explicit --override-all overrides every stage
        forced = _cli_json(
            client, "submit", "--study-id", "s-p12",
            "--stages-file", str(manifest), "--cpus", "3", "--gpus", "4", "--timeout-s", "900", "--override-all",
        )
        for s in forced["response"]["stages"]:
            assert s["spec"]["resources"]["cpu_cores"] == 3
            assert s["spec"]["resources"]["accelerator_count"] == 4
            assert s["spec"]["timeout_s"] == 900


def test_wave_g_p1_3_boundaries_recovery_busy_unconfirmed_path_guard_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-3: Persist busy & _unconfirmed, guard workspace containment inside root, remove record on destroy."""
    if os.geteuid() == 0:
        pytest.skip("L1SupervisedBoundary requires unprivileged POSIX user")

    # Part A + D: clean prepare -> restart -> destroy removes both workspace and .boundaries JSON file
    l1_root = tmp_path / "l1_clean"
    prov_a = ProfileIsolationProvider({d.IsolationContour.L1: L1SupervisedBoundary(root=l1_root)})
    req = d.IsolationRequest(contour=d.IsolationContour.L1, resources=d.ResourceSpec(cpu_cores=1))
    plan = d.BoundaryPlan(invocation_key="inv-clean", fence=FENCE, request=req)
    rcpt = prov_a.prepare(plan, d.ActionKey("act-clean"))
    assert len(list((l1_root / ".boundaries").glob("*.json"))) == 1
    prov_b = ProfileIsolationProvider({d.IsolationContour.L1: L1SupervisedBoundary(root=l1_root)})
    td = prov_b.destroy(rcpt.ref, FENCE)
    assert td.destroyed is True
    assert list((l1_root / ".boundaries").glob("*.json")) == []

    # Part A2: simulated crash while busy=True -> restart must refuse destroy with EXECUTION_UNKNOWN
    l1_busy = tmp_path / "l1_busy"
    prov_busy_a = ProfileIsolationProvider({d.IsolationContour.L1: L1SupervisedBoundary(root=l1_busy)})
    rcpt_busy = prov_busy_a.prepare(
        d.BoundaryPlan(invocation_key="inv-busy", fence=FENCE, request=req), d.ActionKey("act-busy"),
    )
    rec_file = next((l1_busy / ".boundaries").glob("*.json"))
    data = json.loads(rec_file.read_text(encoding="utf-8"))
    data["busy"] = True
    rec_file.write_text(json.dumps(data), encoding="utf-8")
    prov_busy_b = ProfileIsolationProvider({d.IsolationContour.L1: L1SupervisedBoundary(root=l1_busy)})
    with pytest.raises(ProtocolError) as exc_busy:
        prov_busy_b.destroy(rcpt_busy.ref, FENCE)
    assert exc_busy.value.code == ErrorCode.EXECUTION_UNKNOWN

    # Part C: tampered workspace path outside l1_root must NEVER be rmtree'd
    decoy = tmp_path / "outside_decoy"
    decoy.mkdir()
    (decoy / "keep.txt").write_text("safe", encoding="utf-8")
    data["busy"] = False
    data["workspace"] = str(decoy)
    rec_file.write_text(json.dumps(data), encoding="utf-8")
    prov_tamper = ProfileIsolationProvider({d.IsolationContour.L1: L1SupervisedBoundary(root=l1_busy)})
    with pytest.raises(ProtocolError) as exc_tamper:
        prov_tamper.destroy(rcpt_busy.ref, FENCE)
    assert exc_tamper.value.code == ErrorCode.EXECUTION_UNKNOWN
    assert (decoy / "keep.txt").read_text(encoding="utf-8") == "safe"

    # Part B: L2HostBoundary preserves _unconfirmed across daemon restart
    l2_state = tmp_path / "l2_state"
    roots = [tmp_path / f"l2_{n}" for n in ("auth", "score", "lbl", "cred")]
    for r in roots:
        r.mkdir()

    def _make_l2() -> L2HostBoundary:
        return L2HostBoundary(
            worker_uid=1001, worker_gid=1001, authority_uid=1002, judge_uid=1003,
            authority_root=roots[0], scorer_root=roots[1], labels_root=roots[2], credentials_root=roots[3],
        )

    l2_a = _make_l2()
    l2_req = d.IsolationRequest(contour=d.IsolationContour.L2_HOST, resources=d.ResourceSpec(cpu_cores=1))
    l2_plan = d.BoundaryPlan(invocation_key="inv-l2", fence=FENCE, request=l2_req)
    prov_l2_a = ProfileIsolationProvider({d.IsolationContour.L2_HOST: l2_a}, state_dir=l2_state)
    monkeypatch.setattr(prov_l2_a, "require_launch", lambda _r: d.IsolationCapabilities())
    l2_rcpt = prov_l2_a.prepare(l2_plan, d.ActionKey("act-l2"))
    # Simulate an unconfirmed systemd unit saved on failure
    l2_a._unconfirmed[l2_rcpt.ref] = "ll-work-orphan.service"
    prov_l2_a._persist(l2_rcpt.ref, prov_l2_a._boundaries[l2_rcpt.ref])

    # Restarted provider restores _unconfirmed and fails destroy while _stop returns False
    l2_b = _make_l2()
    stop_calls: list[str] = []
    stop_ok = [False]
    monkeypatch.setattr(l2_b, "_stop", lambda unit: (stop_calls.append(unit), stop_ok[0])[1])
    prov_l2_b = ProfileIsolationProvider({d.IsolationContour.L2_HOST: l2_b}, state_dir=l2_state)
    with pytest.raises(ProtocolError) as exc_l2:
        prov_l2_b.destroy(l2_rcpt.ref, FENCE)
    assert exc_l2.value.code == ErrorCode.EXECUTION_UNKNOWN
    assert stop_calls == ["ll-work-orphan.service"]

    # Once _stop confirms inactive, destroy succeeds and removes the boundary record
    stop_ok[0] = True
    td_l2 = prov_l2_b.destroy(l2_rcpt.ref, FENCE)
    assert td_l2.destroyed is True
    assert list(l2_state.glob("*.json")) == []


def test_wave_g_p1_4_fuse_cas_and_sqlite_publish_atomic_and_heals_corrupt_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-4: Under FUSE (no hardlinks), atomic_file/_publish_file use temp+replace and CAS heals corrupt blobs."""
    def no_hardlinks(_src: Any, _dst: Any) -> None:
        raise OSError(errno.EOPNOTSUPP, "Operation not supported on FUSE")

    monkeypatch.setattr(os, "link", no_hardlinks)

    # 1. CAS heals a pre-existing truncated/corrupt blob when valid matching bytes are published
    store = LocalCASArtifactStore(tmp_path / "cas_root")
    access = d.AccessContext("owner", "ns-fuse", "s", "owner")
    payload = b"A" * (3 * 1024)
    digest = sha256(payload).hexdigest()
    blob_path = store.cas.blob_path(digest)
    blob_path.parent.mkdir(parents=True, exist_ok=True)
    blob_path.write_bytes(payload[:1024])  # Truncated 1 KiB stub
    blob_path.chmod(0o444)

    rcpt = store.put(d.BlobPut("application/octet-stream"), [payload], access)
    assert rcpt.verified is True
    with store.open(rcpt.ref, None, access) as stream:
        assert stream.read() == payload

    # 2. Interrupted FUSE copy in atomic_file never leaves a truncated file at destination
    dest = tmp_path / "no_partial.bin"
    orig_chunks = local_cas.file_chunks

    def crash_chunks(stream: Any) -> Any:
        yield next(orig_chunks(stream))
        raise OSError("disk full mid-copy")

    monkeypatch.setattr(local_cas, "file_chunks", crash_chunks)
    with pytest.raises(OSError, match="disk full"):
        atomic_file(dest, [b"hello world"])
    assert not dest.exists()
    monkeypatch.setattr(local_cas, "file_chunks", orig_chunks)

    # 3. sqlite_store._publish_file works under EOPNOTSUPP and preserves FileExistsError
    src = tmp_path / "backup.tmp"
    src.write_bytes(b"sqlite-backup-bytes")
    dst = tmp_path / "backup.sqlite"
    _publish_file(src, dst)
    assert dst.read_bytes() == b"sqlite-backup-bytes"
    with pytest.raises(FileExistsError):
        _publish_file(src, dst)


def test_wave_g_p1_5_ssh_gang_backend_prevents_same_node_2_plus_2_placement(tmp_path: Path) -> None:
    """P1-5: SSH gang backend advertises distinct_host_groups so allocator never puts 2+2 onto one node."""
    host1_gpus = [1]

    class TwoNodeInventory:
        def resources(self, pool: d.PoolRef) -> tuple[d.JSONMap, ...]:
            rows: list[d.JSONMap] = [
                {"id": "cpu:host-0:0", "kind": "cpu", "node": "host-0", "ram_mib": 32768},
                {"id": "cpu:host-1:0", "kind": "cpu", "node": "host-1", "ram_mib": 32768},
            ]
            for idx in range(4):
                rows.append({
                    "id": f"nvidia:H0-{idx}", "kind": "accelerator",
                    "vendor": str(AcceleratorVendor.NVIDIA_GPU), "model": "A100",
                    "memory_mib": 81920, "node": "host-0", "group": "0", "gpu_index": idx,
                })
            for idx in range(host1_gpus[0]):
                rows.append({
                    "id": f"nvidia:H1-{idx}", "kind": "accelerator",
                    "vendor": str(AcceleratorVendor.NVIDIA_GPU), "model": "A100",
                    "memory_mib": 81920, "node": "host-1", "group": "0", "gpu_index": idx,
                })
            return tuple(rows)

    spec = d.ResourceSpec(topology="2+2", accelerator_vendor="nvidia")
    alloc = GangResourceAllocator(TwoNodeInventory(), database=tmp_path / "ssh_alloc.sqlite")
    try:
        # Before attaching SSH gang backend, local allocator allows same-node slicing on host-0
        local_plan = alloc.plan(spec, alloc.inventory(POOL))
        assert isinstance(local_plan, d.AllocationPlan)

        # Attaching SSHComputeBackend in gang mode aligns allocator with distinct_host_groups
        ssh = SSHComputeBackend(
            "primary.example",
            hosts={"host-0": "h0.example", "host-1": "h1.example"},
            coordinator_state_dir=tmp_path / "coord",
            executor=lambda _cmd: CommandResult(0),
            allocator=alloc,
        )
        assert "distinct_host_groups" in ssh.capabilities().features
        assert isinstance(alloc.plan(spec, alloc.inventory(POOL)), d.NoPlacement)

        # Once host-1 has 2 GPUs, 2+2 places cleanly across distinct hosts and renders gang commands
        host1_gpus[0] = 2
        plan = alloc.plan(spec, alloc.inventory(POOL))
        assert isinstance(plan, d.AllocationPlan)
        lease = alloc.reserve(plan, d.ActionKey("ssh-2plus2"))
        stage = d.StageSpec("train", "fit", ("python3", "train.py"), resources=spec)
        grant = d.ExecutionGrant("inv-ssh", d.content_digest(stage), FENCE, lease.ref, d.BoundaryRef("b"), stage)
        cmds = ssh.render_gang_launch(grant)
        assert len(cmds) == 2
    finally:
        alloc.close()


def test_wave_g_p1_6_broken_external_or_project_skill_does_not_crash_guide_or_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-6 + P2-6: Broken external/project skill is skipped with diagnostics instead of crashing guide or run."""
    mod_name = "_wave_g_mixed_skills_mod"
    fake_mod = types.ModuleType(mod_name)
    fake_mod.load_skills = lambda: {  # type: ignore[attr-defined]
        "good-skill": "---\nname: Good\ndescription: Valid skill body\nroles: [driver]\n---\nOK\n",
        "bad-utf8": b"\xff\xfe\x00broken",
        "dup-key": "---\nname: One\nname: Two\n---\nDuplicate key\n",
        "../../escape": "---\nname: Escape\n---\nTraversal\n",
    }
    monkeypatch.setitem(sys.modules, mod_name, fake_mod)

    class FakeEP:
        def __init__(self, name: str, value: str) -> None:
            self.name = name
            self.value = value

    orig_eps = importlib_metadata.entry_points

    def fake_eps(*, group: str | None = None) -> list[Any]:
        if group == "looplab.skills":
            return [FakeEP("mixed-pack", f"{mod_name}:load_skills")]
        return list(orig_eps(group=group)) if group else list(orig_eps())

    monkeypatch.setattr(importlib_metadata, "entry_points", fake_eps)

    # Also drop a broken project skill (duplicate frontmatter key) in workspace
    ws = tmp_path / "ws_bad_skill"
    bad_proj = ws / ".looplab" / "skills" / "broken-proj"
    bad_proj.mkdir(parents=True)
    (bad_proj / "SKILL.md").write_text("---\nname: A\nname: B\n---\nBody\n", encoding="utf-8")
    (ws / "ok.py").write_text("import json, os; open(os.environ['LOOPLAB_METRICS_PATH'],'w').write('{\"acc\":1}')\n")
    monkeypatch.chdir(ws)
    state_dir = tmp_path / "state_p16"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    # `ll guide --json` succeeds, includes valid skill, and reports diagnostics for broken ones
    out = StringIO()
    assert cli.main(["guide", "--json"], stdout=out) == 0
    payload = json.loads(out.getvalue())
    ids = {row["id"] for row in payload["skills_index"]}
    assert "pack/mixed-pack/good-skill" in ids
    assert "pack/mixed-pack/bad-utf8" not in ids
    assert "pack/mixed-pack/dup-key" not in ids
    assert not any("escape" in i for i in ids)
    diags = payload.get("skill_diagnostics") or []
    assert len(diags) >= 4

    # `ll guide --skill ""` fails cleanly with rc=1 (P2-6)
    empty_out = StringIO()
    assert cli.main(["guide", "--skill", ""], stdout=empty_out) == 1

    # `ll run` in the workspace with broken skills still succeeds cleanly
    access = d.AccessContext("owner", "ns-p16", "owner-sess", "owner")
    with build_local_runtime(state_dir, namespace_id="ns-p16", volatile_demo=True) as rt:
        rt.supervisor.start()
        client = LoopLabClient(rt.service, access)
        client.start(
            create_spec={"study_id": "s-p16", "task_key": "t"},
            domain="ml",
            protocol={"eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                          "release_id": "v1", "endpoint": "acc"}]},
        )
        run = _cli_json(client, "run", "--study-id", "s-p16", "--cmd", f"{sys.executable} ok.py")
        assert run["attempt_id"]


def test_wave_g_p1_7_broken_external_pack_import_does_not_crash_guide_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-7: External pack raising RuntimeError on import is reported as failed_to_load instead of crashing."""
    bad_pkg = tmp_path / "_wave_g_exploding_pack.py"
    bad_pkg.write_text("raise RuntimeError('kaboom at import')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    class FakeEP:
        name = "exploding-pack"
        value = "_wave_g_exploding_pack:install"

    orig_eps = importlib_metadata.entry_points

    def fake_eps(*, group: str | None = None) -> list[Any]:
        if group == "looplab.packs":
            return [FakeEP()]
        return list(orig_eps(group=group)) if group else list(orig_eps())

    monkeypatch.setattr(importlib_metadata, "entry_points", fake_eps)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(tmp_path / "state_p17"))

    out = StringIO()
    assert cli.main(["guide", "--json"], stdout=out) == 0
    payload = json.loads(out.getvalue())
    failed = [p for p in payload["packs"] if p["pack"] == "exploding-pack"]
    assert len(failed) == 1
    assert failed[0]["status"] == "failed_to_load"
    assert "RuntimeError: kaboom at import" in failed[0]["error"]


def test_wave_g_p1_8_external_pack_install_called_on_build_local_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-8: build_local_runtime invokes install(runtime) from looplab.packs entry points with fault isolation."""
    installed_for: list[str] = []

    def good_install(runtime: Any) -> None:
        installed_for.append(runtime.namespace_id)
        runtime.register_schema("ext.waveg/v1", {"type": "object", "required": ["ok"]})

    def bad_install(_runtime: Any) -> None:
        raise RuntimeError("faulty pack installer")

    class FakeEP:
        def __init__(self, name: str, value: str, fn: Any) -> None:
            self.name = name
            self.value = value
            self._fn = fn

        def load(self) -> Any:
            return self._fn

    orig_eps = importlib_metadata.entry_points

    def fake_eps(*, group: str | None = None) -> list[Any]:
        if group == "looplab.packs":
            return [
                FakeEP("good-pack", "good_pack:install", good_install),
                FakeEP("bad-pack", "bad_pack:install", bad_install),
            ]
        return list(orig_eps(group=group)) if group else list(orig_eps())

    monkeypatch.setattr(importlib_metadata, "entry_points", fake_eps)

    with build_local_runtime(tmp_path / "state_p18", namespace_id="ns-p18", volatile_demo=True) as rt:
        assert installed_for == ["ns-p18"]
        assert rt.schema_verifier is not None
        assert "ext.waveg/v1" in rt.schema_verifier._schemas
        assert len(rt.external_pack_errors) == 1
        assert rt.external_pack_errors[0]["pack"] == "bad-pack"
        assert "faulty pack installer" in rt.external_pack_errors[0]["error"]


def test_wave_g_p1_9_tracked_git_symlink_fails_closed_while_untracked_skipped(tmp_path: Path) -> None:
    """P1-9 + P2-8: Tracked Git symlink raises explicit ProtocolError; untracked symlinks & secrets are skipped."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)

    (repo / "configs").mkdir()
    (repo / "configs" / "v3.json").write_text('{"lr": 0.01}\n', encoding="utf-8")
    os.symlink("v3.json", repo / "configs" / "current")
    os.symlink("/nonexistent/dataset", repo / "untracked_broken_link")
    (repo / ".envrc").write_text("export SECRET=1\n", encoding="utf-8")
    (repo / ".netrc").write_text("machine example password secret\n", encoding="utf-8")
    (repo / "credentials.json").write_text('{"token": "xyz"}\n', encoding="utf-8")
    subprocess.run(["git", "add", "configs/v3.json", "configs/current"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    # Tracked Git symlink MUST fail closed with clear error naming configs/current
    with pytest.raises(ProtocolError, match="configs/current") as exc_info:
        snapshot_workspace(repo, tmp_path / "snap_fail")
    assert exc_info.value.code == ErrorCode.INVALID_REQUEST

    # Once untracked, untracked symlinks and extended secret files are skipped cleanly
    subprocess.run(["git", "rm", "-q", "--cached", "configs/current"], cwd=repo, check=True)
    snap_dir = tmp_path / "snap_ok"
    snapshot_workspace(repo, snap_dir)
    assert (snap_dir / "configs" / "v3.json").is_file()
    assert not (snap_dir / "configs" / "current").exists()
    assert not (snap_dir / "untracked_broken_link").exists()
    assert not (snap_dir / ".envrc").exists()
    assert not (snap_dir / ".netrc").exists()
    assert not (snap_dir / "credentials.json").exists()


def test_wave_g_p2_cancel_zero_timeout_and_trust_holm_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-1 + P2-5: `ll cancel --wait-timeout-s 0` is non-blocking (rc=0) and holm_bonferroni is exported."""
    from looplab.packs.trust import holm_bonferroni

    assert callable(holm_bonferroni)

    ws = tmp_path / "ws_cancel0"
    ws.mkdir()
    monkeypatch.chdir(ws)
    (ws / "sleep.py").write_text("import time; time.sleep(30)\n", encoding="utf-8")
    state_dir = tmp_path / "state_cancel0"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    access = d.AccessContext("owner", "ns-c0", "owner-sess", "owner")
    with build_local_runtime(state_dir, namespace_id="ns-c0", volatile_demo=True) as rt:
        rt.supervisor.start()
        client = LoopLabClient(rt.service, access)
        client.start(
            create_spec={"study_id": "s-c0", "task_key": "t"},
            domain="ml",
            protocol={"eval_contracts": [{"eval_contract_id": "open", "closure_sha256": "open",
                                          "release_id": "v1", "endpoint": "acc"}]},
        )
        sub = _cli_json(client, "run", "--study-id", "s-c0", "--no-wait", "--cmd", f"{sys.executable} sleep.py")
        att_id = sub["attempt_id"]
        # Non-blocking cancel with --wait-timeout-s 0 must exit 0 (not 504 timeout error)
        res = _cli_json(client, "cancel", att_id[:8], "--study", "s-c0", "--wait-timeout-s", "0")
        assert res["attempt_id"] == att_id
        # Cleanly finish cancellation so background process terminates before runtime close
        rt.tick()
        _cli_json(client, "cancel", att_id[:8], "--study", "s-c0", "--wait-timeout-s", "10")
