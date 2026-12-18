"""Negative regression tests for every P0/P1/P2 finding from Kimi post-push review of LoopLab v2.2."""

from __future__ import annotations

import errno
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest

from looplab.adapters.artifacts.local_cas import publish_file_exclusive
from looplab.adapters.compute.accelerators import AcceleratorVendor
from looplab.adapters.compute.allocator import GangResourceAllocator
from looplab.adapters.compute.telemetry import assess_gpu_efficiency, parse_gpu_telemetry
from looplab.adapters.isolation.backends import _L2, L1SupervisedBoundary, L2ContainerBoundary, L2HostBoundary
from looplab.adapters.isolation.profiles import (
    BoundaryEvidence,
    ProfileIsolationProvider,
)
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.http_server import HeaderAuth
from looplab.clients.sdk import OWNER_HEADER, LoopLabClient
from looplab.packs.preflight.contracts import (
    ModelParamContract,
    matches_contract,
    param_groups_digest,
)
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.multi_arm import submit_multi_arm
from looplab.runtime.workspace import materialize_workspace, snapshot_workspace

POOL = d.PoolRef("local")
FENCE = d.ExecutionFence("inc-kimi-v22", 1)


def _init_study(runtime: Any, study_id: str = "kimi-s1") -> LoopLabClient:
    client = LoopLabClient(runtime.service, runtime.owner)
    started = client.start(
        create_spec={"study_id": study_id, "task_key": "classification"},
        domain="tabular",
        protocol={
            "eval_contracts": [{
                "eval_contract_id": "val_acc",
                "closure_sha256": "open-val-v1",
                "release_id": "dev",
                "endpoint": "acc",
                "direction": "max",
            }],
        },
    )
    assert started.get("response", started)["study"]["study_id"] == study_id
    return client


# ---------------------------------------------------------------------------
# P0-1: Foreign process on a RESERVED (not yet ACTIVE) GPU must NOT starve
#       the remaining free GPUs via aging protection.
# ---------------------------------------------------------------------------
def test_kimi_p0_1_foreign_process_on_reserved_gpu_does_not_starve_free_gpus(tmp_path: Path) -> None:
    clock = [0.0]
    foreign_busy: set[int] = set()

    class Provider:
        def resources(self, pool: d.PoolRef) -> tuple[d.JSONMap, ...]:
            rows: list[d.JSONMap] = [
                {"id": f"cpu:local:{i}", "kind": "cpu", "node": "local", "ram_mib": 65536}
                for i in range(16)
            ]
            for idx in range(4):
                rows.append({
                    "id": f"nvidia:GPU-KIMI-{idx}",
                    "kind": "accelerator",
                    "vendor": str(AcceleratorVendor.NVIDIA_GPU),
                    "model": "A100",
                    "memory_mib": 81920,
                    "node": "local",
                    "group": "0",
                    "gpu_index": idx,
                    "externally_busy": idx in foreign_busy,
                })
            return tuple(rows)

    alloc = GangResourceAllocator(
        Provider(), database=tmp_path / "alloc_kimi_p01.sqlite",
        aging_s=5.0, clock=lambda: clock[0],
    )
    try:
        one_gpu = d.ResourceSpec(accelerator_count=1, accelerator_vendor="nvidia")
        four_gpu = d.ResourceSpec(accelerator_count=4, accelerator_vendor="nvidia", gang=True)

        # Reserve GPU 0 WITHOUT bind_execution (state remains RESERVED).
        alloc.enqueue(one_gpu, POOL, d.ActionKey("res-only-0"))
        r0 = alloc.dispatch(POOL)
        assert r0 is not None
        assert str(alloc.reconcile(r0.ref).state) == "RESERVED"

        # Foreign process grabs GPU 0 while reservation is still only RESERVED.
        foreign_busy.add(0)

        # Aged 4-GPU gang CANNOT run because GPU 0 is held by a foreign process.
        alloc.enqueue(four_gpu, POOL, d.ActionKey("aged-4gpu"))
        clock[0] = 15.0

        # The 3 remaining free GPUs MUST be dispatched to 1-GPU jobs (no starvation!).
        dispatched_ids = []
        for idx in range(1, 4):
            alloc.enqueue(one_gpu, POOL, d.ActionKey(f"small-{idx}"))
            receipt = alloc.dispatch(POOL)
            assert receipt is not None, f"Free GPU starved by foreign process on RESERVED GPU (idx={idx})"
            dispatched_ids.append(receipt.ref.reservation_id)
        assert dispatched_ids == ["small-1", "small-2", "small-3"]
    finally:
        alloc.close()


# ---------------------------------------------------------------------------
# P1-1: Recovered busy=True + _unconfirmed boundary must recover on destroy()
#       for L2Host and L2Container, while L1 stays fail-closed without native ID.
# ---------------------------------------------------------------------------
def test_kimi_p1_1_l2_host_and_container_recover_busy_unconfirmed_after_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / ".boundaries"
    roots = tuple(tmp_path / name for name in ("auth", "scorer", "labels", "creds"))
    for r in roots:
        r.mkdir()

    # --- L2HostBoundary ---
    stop_calls: list[str] = []

    def make_host() -> L2HostBoundary:
        backend = L2HostBoundary(
            worker_uid=2001, worker_gid=2001, authority_uid=2002, judge_uid=2003,
            authority_root=roots[0], scorer_root=roots[1], labels_root=roots[2], credentials_root=roots[3],
            systemd_run="/bin/true", systemctl="/bin/true",
        )
        monkeypatch.setattr(
            backend, "probe",
            lambda req: BoundaryEvidence(_L2, "fake-l2-host-probe"),
        )
        monkeypatch.setattr(backend, "_stop", lambda unit: (stop_calls.append(unit), True)[1])
        return backend

    plan_host = d.BoundaryPlan(
        d.IsolationRequest(contour=d.IsolationContour.L2_HOST),
        invocation_key="inv-l2-host",
        fence=FENCE,
    )
    backend1 = make_host()
    prov1 = ProfileIsolationProvider({d.IsolationContour.L2_HOST: backend1}, state_dir=state_dir)
    receipt = prov1.prepare(plan_host, d.ActionKey("act-l2-host"))
    # Simulate mid-run crash: busy=True AND _unconfirmed populated on disk.
    rec = prov1._boundaries[receipt.ref]
    rec.busy = True
    backend1._unconfirmed[receipt.ref] = "ll-work-crashed.service"
    prov1._persist(receipt.ref, rec)

    # Restarted provider recovers from disk and destroys cleanly via _stop().
    prov2 = ProfileIsolationProvider({d.IsolationContour.L2_HOST: make_host()}, state_dir=state_dir)
    teardown = prov2.destroy(receipt.ref, FENCE)
    assert teardown.destroyed is True
    assert stop_calls == ["ll-work-crashed.service"]
    assert list(state_dir.glob("*.json")) == []

    # --- L2ContainerBoundary ---
    rm_calls: list[tuple[str, bool]] = []
    image = "example.com/worker@sha256:" + ("a" * 64)
    sock = tmp_path / "docker.sock"

    def make_container() -> L2ContainerBoundary:
        backend = L2ContainerBoundary(image=image, daemon_socket=sock, docker="/bin/true")
        monkeypatch.setattr(
            backend, "probe",
            lambda req: BoundaryEvidence(_L2, "fake-l2-container-probe"),
        )
        monkeypatch.setattr(
            backend, "_remove",
            lambda name, *, possible_late_create=False: (rm_calls.append((name, possible_late_create)), True)[1],
        )
        return backend

    plan_cont = d.BoundaryPlan(
        d.IsolationRequest(contour=d.IsolationContour.L2_CONTAINER),
        invocation_key="inv-l2-cont",
        fence=FENCE,
    )
    c_backend1 = make_container()
    c_prov1 = ProfileIsolationProvider({d.IsolationContour.L2_CONTAINER: c_backend1}, state_dir=state_dir)
    c_receipt = c_prov1.prepare(plan_cont, d.ActionKey("act-l2-cont"))
    c_rec = c_prov1._boundaries[c_receipt.ref]
    c_rec.busy = True
    c_backend1._unconfirmed[c_receipt.ref] = ("ll-work-cont", False)
    c_prov1._persist(c_receipt.ref, c_rec)

    c_prov2 = ProfileIsolationProvider({d.IsolationContour.L2_CONTAINER: make_container()}, state_dir=state_dir)
    c_teardown = c_prov2.destroy(c_receipt.ref, FENCE)
    assert c_teardown.destroyed is True
    assert rm_calls == [("ll-work-cont", False)]

    # --- L1SupervisedBoundary must stay fail-closed when recovered with busy=True ---
    l1_root = tmp_path / "l1"
    l1_state = tmp_path / "l1_boundaries"
    l1_plan = d.BoundaryPlan(
        d.IsolationRequest(contour=d.IsolationContour.L1),
        invocation_key="inv-l1",
        fence=FENCE,
    )
    l1_prov1 = ProfileIsolationProvider({d.IsolationContour.L1: L1SupervisedBoundary(root=l1_root)}, state_dir=l1_state)
    l1_receipt = l1_prov1.prepare(l1_plan, d.ActionKey("act-l1"))
    l1_rec = l1_prov1._boundaries[l1_receipt.ref]
    l1_rec.busy = True
    l1_prov1._persist(l1_receipt.ref, l1_rec)

    l1_prov2 = ProfileIsolationProvider({d.IsolationContour.L1: L1SupervisedBoundary(root=l1_root)}, state_dir=l1_state)
    with pytest.raises(ProtocolError) as exc_info:
        l1_prov2.destroy(l1_receipt.ref, FENCE)
    assert exc_info.value.code == ErrorCode.EXECUTION_UNKNOWN


# ---------------------------------------------------------------------------
# P1-2: Persistence failure in `.boundaries` must NEVER silently return success.
# ---------------------------------------------------------------------------
def test_kimi_p1_2_boundary_persist_failure_is_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / ".boundaries"
    l1_root = tmp_path / "l1"
    prov = ProfileIsolationProvider({d.IsolationContour.L1: L1SupervisedBoundary(root=l1_root)}, state_dir=state_dir)
    plan = d.BoundaryPlan(
        d.IsolationRequest(contour=d.IsolationContour.L1),
        invocation_key="inv-persist",
        fence=FENCE,
    )

    real_replace = os.replace

    def fail_replace(src: Any, dst: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    # 1) Failure during prepare() must raise ISOLATION_UNENFORCEABLE and leave 0 records.
    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(ProtocolError) as exc_prep:
        prov.prepare(plan, d.ActionKey("act-persist-fail"))
    assert exc_prep.value.code == ErrorCode.ISOLATION_UNENFORCEABLE
    assert list(state_dir.glob("*.json")) == []

    # 2) Prepare succeeds, then failure setting busy=True during run() must fail closed.
    monkeypatch.setattr(os, "replace", real_replace)
    receipt = prov.prepare(plan, d.ActionKey("act-persist-ok"))
    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(ProtocolError) as exc_busy:
        prov.run(receipt.ref, receipt.nonce, (sys.executable, "-c", "pass"))
    assert exc_busy.value.code == ErrorCode.EXECUTION_UNKNOWN
    assert prov._boundaries[receipt.ref].busy is False

    # 3) Failure clearing busy=False keeps busy=True fail-closed.
    calls = {"n": 0}

    def fail_second_replace(src: Any, dst: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(errno.EIO, "Simulated disk error on busy clear")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_second_replace)
    with pytest.raises(ProtocolError) as exc_clear:
        prov.run(receipt.ref, receipt.nonce, (sys.executable, "-c", "pass"))
    assert exc_clear.value.code == ErrorCode.EXECUTION_UNKNOWN
    assert prov._boundaries[receipt.ref].busy is True


# ---------------------------------------------------------------------------
# P1-3: FUSE fallback (EOPNOTSUPP on os.link) must remain strictly exclusive
#       under two concurrent racing writers.
# ---------------------------------------------------------------------------
def test_kimi_p1_3_fuse_exclusive_publish_blocks_concurrent_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_link(src: Any, dst: Any) -> None:
        raise OSError(errno.EOPNOTSUPP, "Hardlinks unsupported on FUSE")

    monkeypatch.setattr(os, "link", fail_link)

    src_a = tmp_path / "src_a.bin"
    src_b = tmp_path / "src_b.bin"
    src_a.write_bytes(b"first-writer-payload")
    src_b.write_bytes(b"second-writer-payload")
    dest = tmp_path / "published.bin"

    barrier = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def worker(src: Path) -> None:
        barrier.wait()
        try:
            publish_file_exclusive(src, dest, 0o444)
            outcome = "SUCCESS"
        except FileExistsError:
            outcome = "EXISTS"
        with lock:
            results.append(outcome)

    t1 = threading.Thread(target=worker, args=(src_a,))
    t2 = threading.Thread(target=worker, args=(src_b,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(results) == ["EXISTS", "SUCCESS"], f"Expected 1 winner + 1 FileExistsError, got {results}"
    assert dest.read_bytes() in {b"first-writer-payload", b"second-writer-payload"}


# ---------------------------------------------------------------------------
# P1-4 & P2-2: Git timeout must fail closed (never leak .gitignore files),
#              and materialize_workspace must reject tracked symlinks too.
# ---------------------------------------------------------------------------
def test_kimi_p1_4_and_p2_2_git_timeout_fails_closed_and_materialize_rejects_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looplab.runtime import workspace as ws_mod

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / ".gitignore").write_text("private.bin\n", encoding="utf-8")
    (repo / "private.bin").write_bytes(b"SECRET-SHOULD-NEVER-LEAK")
    (repo / "train.py").write_text("print('ok')\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "train.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    # P1-4a: timeout on --others -i must raise ADMISSION_REFUSED, NOT leak private.bin!
    real_git = ws_mod._git

    def timeout_on_ignored(source: Path, *args: str, **kwargs: Any) -> bytes:
        if "--others" in args and "-i" in args:
            raise subprocess.TimeoutExpired(["git", *args], 15)
        return real_git(source, *args, **kwargs)

    monkeypatch.setattr(ws_mod, "_git", timeout_on_ignored)
    with pytest.raises(ProtocolError) as exc_ign:
        snapshot_workspace(repo, tmp_path / "snap_ign")
    assert exc_ign.value.code == ErrorCode.ADMISSION_REFUSED

    # P1-4b: timeout on --cached must ALSO raise ADMISSION_REFUSED!
    def timeout_on_cached(source: Path, *args: str, **kwargs: Any) -> bytes:
        if args == ("ls-files", "--cached", "-z", "--", "."):
            raise subprocess.TimeoutExpired(["git", *args], 15)
        return real_git(source, *args, **kwargs)

    monkeypatch.setattr(ws_mod, "_git", timeout_on_cached)
    with pytest.raises(ProtocolError) as exc_cached:
        snapshot_workspace(repo, tmp_path / "snap_cached")
    assert exc_cached.value.code == ErrorCode.ADMISSION_REFUSED

    # P2-2: materialize_workspace must fail closed on tracked symlinks just like snapshot_workspace.
    monkeypatch.setattr(ws_mod, "_git", real_git)
    (repo / "link.py").symlink_to("train.py")
    subprocess.run(["git", "add", "link.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add tracked symlink"], cwd=repo, check=True)
    with pytest.raises(ProtocolError) as exc_mat:
        materialize_workspace(repo, "priv-ws", root=tmp_path / "worktrees")
    assert exc_mat.value.code == ErrorCode.INVALID_REQUEST
    assert "symbolic link" in str(exc_mat.value).lower()


# ---------------------------------------------------------------------------
# P1-5: submit_multi_arm retries must be idempotent (zero duplicate arms),
#       even after partial mid-batch interruption.
# ---------------------------------------------------------------------------
def test_kimi_p1_5_submit_multi_arm_idempotent_retry_and_partial_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(tmp_path / "state"))
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "run.py").write_text("print('hi')\n", encoding="utf-8")
    recipe = {
        "study_id": "kimi-ma",
        "eval_contract_id": "val_acc",
        "arms": [
            {"arm_id": "arm_a", "argv": ["python3", "run.py"], "overrides": {"--lr": "1e-3"}},
            {"arm_id": "arm_b", "argv": ["python3", "run.py"], "overrides": {"--lr": "2e-3"}},
        ],
    }
    with build_local_runtime(tmp_path / "state", volatile_demo=True) as runtime:
        client = _init_study(runtime, "kimi-ma")
        # 1) Simulate partial failure: arm_a lands, arm_b raises a transport error.
        real_invoke = client.invoke
        submit_count = {"n": 0}

        def flaky_invoke(verb: str, args: Any) -> Any:
            if verb == "submit":
                submit_count["n"] += 1
                if submit_count["n"] == 2:
                    raise ConnectionError("Simulated dropped socket after arm_a")
            return real_invoke(verb, args)

        client.invoke = flaky_invoke  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="already accepted: arm_a"):
            submit_multi_arm(client, recipe, workspace=ws, submission_id="wave-01")

        # 2) Restore transport and retry with the same submission_id -> NO duplicates!
        client.invoke = real_invoke  # type: ignore[method-assign]
        replies1 = submit_multi_arm(client, recipe, workspace=ws, submission_id="wave-01")
        replies2 = submit_multi_arm(client, recipe, workspace=ws, submission_id="wave-01")

        assert replies1["arm_a"].status == 200 and replies1["arm_b"].status == 200
        assert (
            replies1["arm_a"].body["response"]["attempt"]["attempt_id"]
            == replies2["arm_a"].body["response"]["attempt"]["attempt_id"]
        )
        assert (
            replies1["arm_b"].body["response"]["attempt"]["attempt_id"]
            == replies2["arm_b"].body["response"]["attempt"]["attempt_id"]
        )
        snap = client.status(study_id="kimi-ma", detail="full")
        assert len(snap["attempts"]) == 2


# ---------------------------------------------------------------------------
# P1-6: Re-adopting an exited observed PID without --exit-code MUST refuse
#       with INVALID_REQUEST and NOT mutate the existing attempt.
# ---------------------------------------------------------------------------
def test_kimi_p1_6_adopt_exited_pid_requires_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(tmp_path / "state"))
    run_dir = tmp_path / "ext_run"
    run_dir.mkdir()
    with build_local_runtime(tmp_path / "state", volatile_demo=True) as runtime:
        client = _init_study(runtime, "kimi-adopt")
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            out1 = StringIO()
            rc1 = cli.main(
                ["adopt", str(proc.pid), "--run-dir", str(run_dir), "--study-id", "kimi-adopt"],
                client=client, stdout=out1,
            )
            assert rc1 == 0
            attempt_id = json.loads(out1.getvalue())["submission"]["response"]["attempt"]["attempt_id"]
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        # Wait briefly until PID is definitely gone from OS table.
        time.sleep(0.05)

        # Finalizing WITHOUT --exit-code MUST fail non-zero with INVALID_REQUEST!
        out2 = StringIO()
        rc2 = cli.main(
            ["adopt", str(proc.pid), "--study-id", "kimi-adopt"],
            client=client, stdout=out2,
        )
        assert rc2 == 1
        err_body = json.loads(out2.getvalue())
        assert err_body["code"] == "INVALID_REQUEST"
        assert "--exit-code" in err_body["message"]
        # Existing attempt stayed intact (RUNNING, same attempt_id).
        snap = client.status(study_id="kimi-adopt", detail="full")
        assert len(snap["attempts"]) == 1
        assert snap["attempts"][0]["attempt_id"] == attempt_id
        assert snap["attempts"][0]["state"] == "RUNNING"

        # Now finalize WITH --exit-code 0 -> succeeds and transitions cleanly!
        out3 = StringIO()
        rc3 = cli.main(
            ["adopt", str(proc.pid), "--exit-code", "0", "--study-id", "kimi-adopt"],
            client=client, stdout=out3,
        )
        assert rc3 == 0
        final_attempt = json.loads(out3.getvalue())["submission"]["response"]["attempt"]
        assert final_attempt["attempt_id"] == attempt_id
        assert final_attempt["state"] == "SUCCEEDED"


# ---------------------------------------------------------------------------
# P1-7: Preflight parameter contracts must fail closed when pins/fields missing.
# ---------------------------------------------------------------------------
def test_kimi_p1_7_preflight_contracts_are_strict_fail_closed(tmp_path: Path) -> None:
    manifest_file = tmp_path / "params.json"
    manifest_file.write_text(
        json.dumps({"manifest": {"FROZEN": ["a.weight"], "TRAINABLE": ["b.weight"]}}),
        encoding="utf-8",
    )
    # Missing plan_meta when expected_plan_fp is specified MUST raise ValueError!
    with pytest.raises(ValueError, match="plan_meta"):
        param_groups_digest(manifest_file, expected_plan_fp="fp-12345")

    contract = ModelParamContract(
        profile_id="test",
        expected_frozen_names=("a.weight",),
        expected_trainable_count=1,
        manifest_sha256="a" * 64,
        expected_trainable_names=("b.weight",),
    )
    base_evidence = {
        "frozen_tensor_names": ["a.weight"],
        "optimizer_tensors": ["b.weight"],
    }
    # Missing param_manifest -> False
    assert matches_contract(base_evidence, contract, {"a.weight"}, {"b.weight"}) is False
    # Empty param_manifest -> False
    assert matches_contract({**base_evidence, "param_manifest": {}}, contract, {"a.weight"}, {"b.weight"}) is False
    # Missing manifest_sha256 when contract pins one -> False
    partial = {
        **base_evidence,
        "param_manifest": {"expected_frozen_names": ["a.weight"], "expected_trainable_count": 1},
    }
    assert matches_contract(partial, contract, {"a.weight"}, {"b.weight"}) is False
    # Complete matching evidence -> True
    complete = {
        **base_evidence,
        "param_manifest": {
            "expected_frozen_names": ["a.weight"],
            "expected_trainable_count": 1,
            "manifest_sha256": "a" * 64,
        },
    }
    assert matches_contract(complete, contract, {"a.weight"}, {"b.weight"}) is True


# ---------------------------------------------------------------------------
# P1-8: External pack installer errors are surfaced in /api/health and stderr
#       without breaking remaining packs or daemon boot.
# ---------------------------------------------------------------------------
def test_kimi_p1_8_external_pack_errors_visible_in_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.metadata as importlib_metadata

    class BrokenEP:
        name = "broken-pack"
        value = "broken_pkg:install"

        def load(self) -> Any:
            def _boom(_rt: Any) -> None:
                raise RuntimeError("simulated broken pack init")
            return _boom

    class GoodEP:
        name = "good-pack"
        value = "good_pkg:install"

        def load(self) -> Any:
            def _ok(rt: Any) -> None:
                rt.register_schema("good.pack/v1", {"type": "object"})
            return _ok

    real_eps = importlib_metadata.entry_points

    def fake_eps(*, group: str | None = None) -> Any:
        if group == "looplab.packs":
            return [BrokenEP(), GoodEP()]
        return real_eps(group=group) if group is not None else real_eps()

    monkeypatch.setattr(importlib_metadata, "entry_points", fake_eps)

    with build_local_runtime(tmp_path / "state", volatile_demo=True) as runtime:
        assert len(runtime.external_pack_errors) == 1
        assert runtime.external_pack_errors[0]["pack"] == "broken-pack"
        assert runtime.schema_verifier is not None
        assert "good.pack/v1" in runtime.schema_verifier._schemas

        app = runtime.create_http_app(auth=HeaderAuth(owners={"tok": runtime.owner}))
        with TestClient(app, headers={OWNER_HEADER: "tok"}) as http:
            resp = http.get("/api/health")
            assert resp.status_code == 200
            body = resp.json()
            assert body["ok"] is False
            assert len(body["external_pack_errors"]) == 1
            assert body["external_pack_errors"][0]["pack"] == "broken-pack"


# ---------------------------------------------------------------------------
# P2-8 & P2-9: Cancel-only amendment allowed during DRAINING; telemetry uses
#              sustained median SM% rather than a single spike.
# ---------------------------------------------------------------------------
def test_kimi_p2_8_cancel_only_amendment_allowed_in_draining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(tmp_path / "state"))
    with build_local_runtime(tmp_path / "state", volatile_demo=True) as runtime:
        client = _init_study(runtime, "kimi-drain")
        # Submit one stage that stays queued/running so finish transitions study to DRAINING.
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "sleep.py").write_text("import time; time.sleep(60)\n", encoding="utf-8")
        out_run = StringIO()
        assert cli.main(
            ["run", "--study-id", "kimi-drain", "--workspace", str(ws), "--cmd", "python3 sleep.py", "--no-wait"],
            client=client, stdout=out_run,
        ) == 0
        attempt_id = json.loads(out_run.getvalue())["attempt_id"]
        fin = client.invoke("finish", {
            "study_id": "kimi-drain", "intent": "complete", "summary": "drain test", "fact_refs": [],
        })
        assert fin.status == 200
        assert client.status(study_id="kimi-drain")["state"] == "DRAINING"

        # Non-cancel amendment (park) MUST still be rejected in DRAINING.
        bad = client.invoke("submit", {
            "study_id": "kimi-drain",
            "kind": "amend",
            "payload": {"reason": "cannot park in draining", "plan": {"attempts": {attempt_id: {"action": "park"}}}},
        })
        assert bad.status == 400

        # Cancel-only amendment MUST succeed in DRAINING and settle the study to COMPLETED!
        ok = client.invoke("submit", {
            "study_id": "kimi-drain",
            "kind": "amend",
            "payload": {"reason": "cancel hung run", "plan": {"attempts": {attempt_id: {"action": "cancel"}}}},
        })
        assert ok.status == 200
        runtime.tick()
        fin2 = client.invoke("finish", {
            "study_id": "kimi-drain", "intent": "complete", "summary": "drain test", "fact_refs": [],
        })
        assert fin2.status == 200
        assert client.status(study_id="kimi-drain")["state"] == "COMPLETED"


def test_kimi_p2_9_telemetry_uses_median_sm_not_single_peak() -> None:
    dmon = "\n".join([
        "# gpu sm mem",
        "0 5 10",
        "0 8 10",
        "0 95 10",  # single transient spike
        "0 6 10",
        "0 7 10",
    ])
    devices = "0, GPU-AAA, 40000, 80000\n"
    parsed = parse_gpu_telemetry(dmon, devices)
    assert parsed["max_sm_pct"] == 95
    assert parsed["median_sm_pct"] == 7
    assessed = assess_gpu_efficiency(parsed, min_sm_pct=40, min_vram_ratio=0.15)
    assert assessed["optimal"] is False
    assert any("median" in w.lower() for w in assessed["warnings"])
