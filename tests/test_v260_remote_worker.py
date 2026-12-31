"""Integration tests for LoopLab v2.6.0 native remote HTTP worker and composite backend."""

from __future__ import annotations

import io
import json
from pathlib import Path
import re
import sys
import tarfile
import time
from urllib.error import HTTPError
import urllib.request

from fastapi.testclient import TestClient
import pytest

import looplab
from looplab.adapters.compute import (
    AcceleratorVendor, CompositeComputeBackend, GangResourceAllocator, LocalProcessBackend,
    RemoteHTTPComputeBackend, SimulatedAcceleratorProvider, WorkerHTTPApp, WorkerHTTPServer,
)
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.http_server import HeaderAuth
from looplab.clients.sdk import LoopLabClient
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError


def _wait_until(predicate, *, timeout_s: float = 15.0, poll_s: float = 0.05):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(poll_s)
    raise TimeoutError(f"Condition not met within {timeout_s}s")


def _wait_state(observe_fn, states: set[d.StageState], *, timeout_s: float = 15.0) -> d.ExecutionObservation:
    def _poll() -> d.ExecutionObservation | None:
        obs = observe_fn()
        return obs if obs.state in states else None

    return _wait_until(_poll, timeout_s=timeout_s)


def _make_grant(
    invocation_key: str,
    cwd: Path,
    argv: tuple[str, ...],
    *,
    resources: d.ResourceSpec | None = None,
    reservation_id: str = "res-1",
    fence: d.ExecutionFence | None = None,
    outputs: dict[str, str] | None = None,
    timeout_s: float | None = 30.0,
) -> d.ExecutionGrant:
    stage = d.StageSpec(
        stage_id="run",
        role="fit",
        argv=argv,
        cwd=str(cwd),
        outputs=outputs or {},
        resources=resources or d.ResourceSpec(),
        timeout_s=timeout_s,
    )
    return d.ExecutionGrant(
        invocation_key=invocation_key,
        request_digest=d.content_digest(stage),
        fence=fence or d.ExecutionFence("inc-v260", 1),
        reservation=d.ReservationRef(reservation_id),
        boundary=d.BoundaryRef("bnd-1"),
        stage=stage,
    )


def _no_proxy_request(
    url: str, *, method: str = "GET", headers: dict[str, str] | None = None, data: bytes | None = None,
):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    return opener.open(req, timeout=5.0)


def test_worker_auth_and_proxy_bypass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """1. Worker enforces strict Bearer auth (401) and client bypasses http_proxy."""
    token = "secret-worker-token-v260"
    sim = SimulatedAcceleratorProvider(AcceleratorVendor.NVIDIA_GPU, count=2)
    app = WorkerHTTPApp(
        host_id="node-remote",
        state_dir=tmp_path / "worker-state",
        token=token,
        inventory_provider=sim,
    )
    with WorkerHTTPServer(("127.0.0.1", 0), app) as srv:
        # Unauthenticated request must return 401
        with pytest.raises(HTTPError) as missing_exc:
            _no_proxy_request(f"{srv.url}/worker/health")
        assert missing_exc.value.code == 401

        # Wrong token must return 401
        with pytest.raises(HTTPError) as wrong_exc:
            _no_proxy_request(
                f"{srv.url}/worker/health",
                headers={"Authorization": "Bearer wrong-token"},
            )
        assert wrong_exc.value.code == 401

        # Non-Bearer auth must return 401
        with pytest.raises(HTTPError) as scheme_exc:
            _no_proxy_request(
                f"{srv.url}/worker/health",
                headers={"Authorization": f"Basic {token}"},
            )
        assert scheme_exc.value.code == 401

        # Poison proxy env vars: RemoteHTTPComputeBackend must bypass http_proxy completely
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

        client = RemoteHTTPComputeBackend(srv.url, token, "node-remote", state_dir=tmp_path / "client")
        health = client.health()
        assert health["ok"] is True
        assert health["host_id"] == "node-remote"
        assert health["version"] == looplab.__version__
        assert looplab.__version__ in {"2.6.0", "2.7.0", "2.7.1", "2.7.2", "2.7.3", "2.8.0"}
        accels = [row for row in health["inventory"] if row["kind"] == "accelerator"]
        assert len(accels) == 2
        assert all(row["node"] == "node-remote" and row["host_id"] == "node-remote" for row in accels)

        # Wrong token on client raises UNAUTHENTICATED
        bad_client = RemoteHTTPComputeBackend(srv.url, "bad-token", "node-remote")
        with pytest.raises(ProtocolError) as auth_err:
            bad_client.health()
        assert auth_err.value.code == ErrorCode.UNAUTHENTICATED


def test_worker_snapshot_cas_cache_and_path_traversal_guard(tmp_path: Path) -> None:
    """2. HEAD/POST snapshots cache by digest and reject path traversal / escaping symlinks."""
    token = "snap-token-v260"
    app = WorkerHTTPApp(host_id="node-snap", state_dir=tmp_path / "worker", token=token)
    src_dir = tmp_path / "src"
    (src_dir / "pkg").mkdir(parents=True)
    (src_dir / "pkg" / "run.py").write_text("print('hello snapshot')\n", encoding="utf-8")
    (src_dir / "extra_config.json").write_text('{"k": 1}\n', encoding="utf-8")

    with WorkerHTTPServer(("127.0.0.1", 0), app) as srv:
        backend = RemoteHTTPComputeBackend(srv.url, token, "node-snap")
        digest1, hit1 = backend.ensure_snapshot(src_dir)
        assert hit1 is False
        assert len(digest1) == 64
        assert (tmp_path / "worker" / "cas" / digest1 / "pkg" / "run.py").is_file()
        assert (tmp_path / "worker" / "cas" / digest1 / "extra_config.json").is_file()

        # Repeat must be a cache hit via HEAD (no re-upload)
        digest2, hit2 = backend.ensure_snapshot(src_dir)
        assert digest2 == digest1
        assert hit2 is True

        # Path traversal in digest rejected with 400
        with pytest.raises(HTTPError) as bad_dig:
            _no_proxy_request(
                f"{srv.url}/worker/snapshots/not-a-digest",
                method="HEAD",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert bad_dig.value.code == 400

        # Malicious tar with ../escape.txt must be rejected with 400 and never written outside CAS
        evil_buf = io.BytesIO()
        with tarfile.open(fileobj=evil_buf, mode="w:gz") as tf:
            info = tarfile.TarInfo(name="../escape.txt")
            payload = b"pwned"
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        evil_bytes = evil_buf.getvalue()
        fake_digest = "a" * 64
        with pytest.raises(HTTPError) as trav_err:
            _no_proxy_request(
                f"{srv.url}/worker/snapshots/{fake_digest}",
                method="POST",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/gzip",
                    "Content-Length": str(len(evil_bytes)),
                },
                data=evil_bytes,
            )
        assert trav_err.value.code == 400
        assert not (tmp_path / "worker" / "cas" / "escape.txt").exists()

        # Malicious tar with escaping symlink must be rejected with 400
        sym_buf = io.BytesIO()
        with tarfile.open(fileobj=sym_buf, mode="w") as tf:
            sym = tarfile.TarInfo(name="badlink")
            sym.type = tarfile.SYMTYPE
            sym.linkname = "../../outside"
            tf.addfile(sym)
        sym_bytes = sym_buf.getvalue()
        fake_digest2 = "b" * 64
        with pytest.raises(HTTPError) as sym_err:
            _no_proxy_request(
                f"{srv.url}/worker/snapshots/{fake_digest2}",
                method="POST",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/x-tar",
                    "Content-Length": str(len(sym_bytes)),
                },
                data=sym_bytes,
            )
        assert sym_err.value.code == 400


def test_remote_e2e_launch_observe_outputs_metrics_and_logs(tmp_path: Path) -> None:
    """3. Full E2E launch via RemoteHTTPComputeBackend syncs outputs/metrics JSON and serves logs."""
    token = "e2e-token-v260"
    app = WorkerHTTPApp(host_id="node-e2e", state_dir=tmp_path / "worker", token=token)
    local_work = tmp_path / "local_stage"
    local_work.mkdir()
    script = local_work / "train_job.py"
    script.write_text(
        "import json, os, pathlib\n"
        "print('remote-line-1: host=' + os.environ.get('LOOPLAB_HOST_ID', ''))\n"
        "print('remote-line-2: done')\n"
        "pathlib.Path('out').mkdir(exist_ok=True)\n"
        "pathlib.Path('out/receipt.json').write_text(json.dumps({'ok': True, 'val': 42}))\n"
        "mpath = pathlib.Path(os.environ['LOOPLAB_METRICS_PATH'])\n"
        "mpath.write_text(json.dumps({'score': 0.9125, 'loss': 0.12}))\n",
        encoding="utf-8",
    )

    with WorkerHTTPServer(("127.0.0.1", 0), app) as srv:
        backend = RemoteHTTPComputeBackend(srv.url, token, "node-e2e", state_dir=tmp_path / "client")
        grant = _make_grant(
            "inv-e2e-1",
            local_work,
            (sys.executable, "train_job.py"),
            outputs={"receipt": "out/receipt.json"},
        )
        receipt = backend.launch(grant)
        assert receipt.ref.invocation_key == "inv-e2e-1"

        lookup = d.ExecutionLookup("inv-e2e-1", grant.fence, receipt.ref)
        obs = _wait_state(lambda: backend.observe(lookup), {d.StageState.SUCCEEDED, d.StageState.FAILED})
        assert obs.state == d.StageState.SUCCEEDED
        assert obs.exit_code == 0
        assert obs.release_proof is not None

        # Outputs and metrics synced back to local disk without shared filesystem
        synced_receipt = json.loads((local_work / "out" / "receipt.json").read_text(encoding="utf-8"))
        assert synced_receipt == {"ok": True, "val": 42}
        synced_metrics = json.loads((local_work / "metrics.json").read_text(encoding="utf-8"))
        assert synced_metrics == {"score": 0.9125, "loss": 0.12}

        # Logs readable over HTTP
        logs = backend.read_logs("inv-e2e-1", tail=10)
        assert "remote-line-1: host=node-e2e" in logs["text"]
        assert "remote-line-2: done" in logs["text"]
        assert logs["exit_code"] == 0

        tail = backend.read_log_tail("inv-e2e-1", max_lines=1)
        assert tail is not None and "remote-line-2: done" in tail

        # Traversal in logs path rejected
        with pytest.raises(HTTPError) as log_trav:
            _no_proxy_request(
                f"{srv.url}/worker/logs/..%2Fetc%2Fpasswd",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert log_trav.value.code == 400


def test_remote_cancel_and_live_extend_timeout(tmp_path: Path) -> None:
    """4. Remote cancel and live extend_timeout work over HTTP."""
    token = "ctl-token-v260"
    app = WorkerHTTPApp(host_id="node-ctl", state_dir=tmp_path / "worker", token=token)
    work = tmp_path / "work"
    work.mkdir()
    (work / "sleeper.py").write_text(
        "import sys, time\n"
        "dur = float(sys.argv[1])\n"
        "print(f'sleeping {dur}', flush=True)\n"
        "time.sleep(dur)\n"
        "print('woke up', flush=True)\n",
        encoding="utf-8",
    )

    with WorkerHTTPServer(("127.0.0.1", 0), app) as srv:
        backend = RemoteHTTPComputeBackend(srv.url, token, "node-ctl", state_dir=tmp_path / "client")

        # Part A: live extend_timeout prevents a 0.9s timeout on a 1.3s job
        grant_ext = _make_grant(
            "inv-extend-1",
            work,
            (sys.executable, "sleeper.py", "1.3"),
            timeout_s=0.9,
        )
        rec_ext = backend.launch(grant_ext)
        assert backend.extend_timeout("inv-extend-1", grant_ext.fence, 10.0) is True
        lookup_ext = d.ExecutionLookup("inv-extend-1", grant_ext.fence, rec_ext.ref)
        obs_ext = _wait_state(
            lambda: backend.reconcile(lookup_ext),
            {d.StageState.SUCCEEDED, d.StageState.FAILED, d.StageState.CANCELLED},
            timeout_s=12.0,
        )
        assert obs_ext.state == d.StageState.SUCCEEDED
        assert obs_ext.timed_out is False

        # Part B: cancel terminates a 60s job quickly
        grant_can = _make_grant(
            "inv-cancel-1",
            work,
            (sys.executable, "sleeper.py", "60"),
            reservation_id="res-2",
            timeout_s=120.0,
        )
        rec_can = backend.launch(grant_can)
        _wait_state(
            lambda: backend.reconcile(d.ExecutionLookup("inv-cancel-1", grant_can.fence, rec_can.ref)),
            {d.StageState.RUNNING},
        )
        cancel_receipt = backend.cancel(rec_can.ref, grant_can.fence)
        assert cancel_receipt.requested is True
        obs_can = _wait_state(
            lambda: backend.reconcile(d.ExecutionLookup("inv-cancel-1", grant_can.fence, rec_can.ref)),
            {d.StageState.CANCELLED, d.StageState.FAILED},
            timeout_s=10.0,
        )
        assert obs_can.state == d.StageState.CANCELLED
        assert obs_can.release_proof is not None


def test_composite_multihost_gang_placement_and_parallel_launch(tmp_path: Path) -> None:
    """5. CompositeComputeBackend + GangResourceAllocator keeps 2gpu gangs strictly single-host and runs in parallel."""
    token = "comp-token-v260"
    local_sim = SimulatedAcceleratorProvider(AcceleratorVendor.NVIDIA_GPU, count=2)
    remote_sim = SimulatedAcceleratorProvider(AcceleratorVendor.NVIDIA_GPU, count=2)
    worker_app = WorkerHTTPApp(
        host_id="node-b",
        state_dir=tmp_path / "worker-b",
        token=token,
        inventory_provider=remote_sim,
    )
    work_a = tmp_path / "work_a"
    work_b = tmp_path / "work_b"
    work_a.mkdir()
    work_b.mkdir()
    code = (
        "import json, os, pathlib, time\n"
        "time.sleep(0.3)\n"
        "pathlib.Path('result.json').write_text(json.dumps({\n"
        "    'host_id': os.environ.get('LOOPLAB_HOST_ID', 'local'),\n"
        "    'cuda': os.environ.get('CUDA_VISIBLE_DEVICES', ''),\n"
        "    'gpu_indices': os.environ.get('LOOPLAB_GPU_INDICES', ''),\n"
        "}))\n"
    )
    (work_a / "job.py").write_text(code, encoding="utf-8")
    (work_b / "job.py").write_text(code, encoding="utf-8")

    with WorkerHTTPServer(("127.0.0.1", 0), worker_app) as srv:
        composite = CompositeComputeBackend(
            local=None,
            local_inventory=local_sim,
            state_dir=tmp_path / "ctrl-procs",
        )
        composite.register_worker(srv.url, token, "node-b", verify=True)
        allocator = GangResourceAllocator(composite, database=tmp_path / "alloc.sqlite")
        local_backend = LocalProcessBackend(tmp_path / "ctrl-procs", allocator=allocator)
        composite.attach_local(local_backend)
        composite.attach_allocator(allocator)

        pool = d.PoolRef("local")
        inv = allocator.inventory(pool)
        # 4gpu single-node request MUST NOT split across 2+2 hosts!
        plan_4gpu = allocator.plan(d.ResourceSpec(topology="4gpu"), inv)
        assert isinstance(plan_4gpu, d.NoPlacement)

        # Explicit host_id="node-b" places strictly on node-b
        plan_explicit = allocator.plan(d.ResourceSpec(topology="2gpu", host_id="node-b"), inv)
        assert isinstance(plan_explicit, d.AllocationPlan)
        by_id = {row["id"]: row for row in inv.resources}
        assert {by_id[rid]["node"] for rid in plan_explicit.resource_ids} == {"node-b"}

        # Reserve two 2gpu gangs without specifying host_id: one lands on local, one on node-b (0 cross-host splits!)
        req_2gpu = d.ResourceSpec(topology="2gpu")
        p1 = allocator.plan(req_2gpu, allocator.inventory(pool))
        assert isinstance(p1, d.AllocationPlan)
        r1 = allocator.reserve(p1, d.ActionKey("gang-1"))
        nodes_1 = {row["node"] for row in allocator.leased_resources(r1.ref)}
        assert len(nodes_1) == 1

        p2 = allocator.plan(req_2gpu, allocator.inventory(pool))
        assert isinstance(p2, d.AllocationPlan)
        r2 = allocator.reserve(p2, d.ActionKey("gang-2"))
        nodes_2 = {row["node"] for row in allocator.leased_resources(r2.ref)}
        assert len(nodes_2) == 1
        assert nodes_1 | nodes_2 == {"local", "node-b"}

        # Launch BOTH stages in parallel
        g1 = _make_grant(
            "inv-gang-1", work_a, (sys.executable, "job.py"),
            resources=req_2gpu, reservation_id=r1.ref.reservation_id, outputs={"res": "result.json"},
        )
        g2 = _make_grant(
            "inv-gang-2", work_b, (sys.executable, "job.py"),
            resources=req_2gpu, reservation_id=r2.ref.reservation_id, outputs={"res": "result.json"},
        )
        l1 = composite.launch(g1)
        l2 = composite.launch(g2)

        o1 = _wait_state(
            lambda: composite.reconcile(d.ExecutionLookup("inv-gang-1", g1.fence, l1.ref)),
            {d.StageState.SUCCEEDED},
        )
        o2 = _wait_state(
            lambda: composite.reconcile(d.ExecutionLookup("inv-gang-2", g2.fence, l2.ref)),
            {d.StageState.SUCCEEDED},
        )
        assert o1.state == d.StageState.SUCCEEDED and o2.state == d.StageState.SUCCEEDED

        res_a = json.loads((work_a / "result.json").read_text(encoding="utf-8"))
        res_b = json.loads((work_b / "result.json").read_text(encoding="utf-8"))
        assert {res_a["host_id"], res_b["host_id"]} == {"local", "node-b"}
        assert len(res_a["cuda"].split(",")) == 2
        assert len(res_b["cuda"].split(",")) == 2

        # Verify route persistence across CompositeComputeBackend restart
        routes_file = tmp_path / "ctrl-procs" / "remote_routes.json"
        assert routes_file.is_file()
        restarted = CompositeComputeBackend(
            local=local_backend,
            local_inventory=local_sim,
            state_dir=tmp_path / "ctrl-procs",
            allocator=allocator,
        )
        assert restarted.route_for("inv-gang-1") in {"local", "node-b"}
        assert restarted.route_for("inv-gang-2") in {"local", "node-b"}
        assert {restarted.route_for("inv-gang-1"), restarted.route_for("inv-gang-2")} == {"local", "node-b"}
        allocator.close()


def test_composite_survives_offline_remote_worker(tmp_path: Path) -> None:
    """6. Offline remote worker degrades gracefully while local host keeps running."""
    token = "resil-token-v260"
    local_sim = SimulatedAcceleratorProvider(AcceleratorVendor.NVIDIA_GPU, count=1)
    remote_sim = SimulatedAcceleratorProvider(AcceleratorVendor.NVIDIA_GPU, count=2)
    worker_app = WorkerHTTPApp(
        host_id="node-flaky",
        state_dir=tmp_path / "worker-flaky",
        token=token,
        inventory_provider=remote_sim,
    )
    srv = WorkerHTTPServer(("127.0.0.1", 0), worker_app).start_background()
    composite = CompositeComputeBackend(
        local=None, local_inventory=local_sim, state_dir=tmp_path / "ctrl",
    )
    composite.register_worker(srv.url, token, "node-flaky", verify=True)
    allocator = GangResourceAllocator(composite, database=tmp_path / "alloc.sqlite")
    local_backend = LocalProcessBackend(tmp_path / "ctrl", allocator=allocator)
    composite.attach_local(local_backend)
    composite.attach_allocator(allocator)

    # Confirm both hosts visible initially
    pool = d.PoolRef("local")
    assert {r["node"] for r in allocator.inventory(pool).resources} == {"local", "node-flaky"}

    # Shut down remote worker!
    srv.stop()

    # Inventory must NOT crash; local remains available and remote is marked offline
    inv_after = allocator.inventory(pool)
    assert {r["node"] for r in inv_after.resources} == {"local"}
    workers_status = composite.list_workers(refresh=False)
    assert len(workers_status) == 1
    assert workers_status[0]["host_id"] == "node-flaky"
    assert workers_status[0]["status"] == "offline"

    # Local stage still reserves and executes cleanly
    plan = allocator.plan(d.ResourceSpec(topology="1gpu"), inv_after)
    assert isinstance(plan, d.AllocationPlan)
    lease = allocator.reserve(plan, d.ActionKey("local-ok"))
    work = tmp_path / "local-work"
    work.mkdir()
    grant = _make_grant(
        "inv-local-ok",
        work,
        (sys.executable, "-c", "print('local-alive')"),
        resources=d.ResourceSpec(topology="1gpu"),
        reservation_id=lease.ref.reservation_id,
    )
    launched = composite.launch(grant)
    obs = _wait_state(
        lambda: composite.reconcile(d.ExecutionLookup("inv-local-ok", grant.fence, launched.ref)),
        {d.StageState.SUCCEEDED},
    )
    assert obs.state == d.StageState.SUCCEEDED
    allocator.close()


def test_no_local_compute_and_dynamic_workers_api_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """7. --no-local-compute full managed study execution + owner-only /api/workers + ll worker attach."""
    token = "api-worker-token-v260"
    tok_file = tmp_path / "worker.token"
    tok_file.write_text(token + "\n", encoding="utf-8")

    # Poison proxy to verify attach + control plane -> worker calls ignore http_proxy
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")

    remote_sim = SimulatedAcceleratorProvider(AcceleratorVendor.NVIDIA_GPU, count=2)
    worker_app = WorkerHTTPApp(
        host_id="remote-gpu",
        state_dir=tmp_path / "worker-gpu",
        token=token,
        inventory_provider=remote_sim,
    )
    with WorkerHTTPServer(("127.0.0.1", 0), worker_app) as srv:
        # Build runtime with enable_local_compute=False (matches `ll serve --no-local-compute`)
        runtime = build_local_runtime(
            tmp_path / "ctrl-state",
            volatile_demo=True,
            enable_local_compute=False,
        )
        try:
            owner_ctx = runtime.owner
            worker_ctx = d.AccessContext(
                "api-worker", runtime.namespace_id, "api-worker", "worker",
                capabilities=("read", "claim", "ack"),
            )
            auth = HeaderAuth(
                owners={"owner-tok": owner_ctx},
                workers={"worker-tok": worker_ctx},
            )
            app = runtime.create_http_app(auth=auth)
            client = TestClient(app)

            # Unauthenticated -> 401
            assert client.get("/api/workers").status_code == 401
            assert client.post(
                "/api/workers", json={"url": srv.url, "host_id": "remote-gpu", "token": token},
            ).status_code == 401

            # Non-owner (worker token) -> 403
            assert client.get("/api/workers", headers={"X-LoopLab-Worker": "worker-tok"}).status_code == 403
            assert client.post(
                "/api/workers",
                headers={"X-LoopLab-Worker": "worker-tok"},
                json={"url": srv.url, "host_id": "remote-gpu", "token": token},
            ).status_code == 403

            # Owner GET initially empty with local_enabled=False
            r_init = client.get("/api/workers", headers={"X-LoopLab-Owner": "owner-tok"})
            assert r_init.status_code == 200
            init_body = r_init.json()
            assert init_body["local_enabled"] is False
            assert init_body["workers"] == []

            # Owner POST dynamically attaches remote worker without restarting server
            r_add = client.post(
                "/api/workers",
                headers={"X-LoopLab-Owner": "owner-tok"},
                json={"url": srv.url, "host_id": "remote-gpu", "token": token},
            )
            assert r_add.status_code == 200
            added = r_add.json()["worker"]
            assert added["host_id"] == "remote-gpu"
            assert added["status"] == "online"
            assert added["accelerators"] == 2
            assert "token" not in added

            # Owner GET lists the attached worker
            r_list = client.get("/api/workers", headers={"X-LoopLab-Owner": "owner-tok"})
            assert r_list.status_code == 200
            assert len(r_list.json()["workers"]) == 1
            assert r_list.json()["workers"][0]["host_id"] == "remote-gpu"

            # Verify CLI `ll worker attach` & `ll worker list` work cleanly against in-process client
            sdk_client = LoopLabClient(runtime.service, runtime.owner)
            out_buf = io.StringIO()
            rc = cli.main(
                [
                    "worker", "attach", "--url", srv.url, "--host-id", "remote-gpu",
                    "--token-file", str(tok_file), "--json",
                ],
                client=sdk_client,
                stdout=out_buf,
            )
            assert rc == 0
            attach_payload = json.loads(out_buf.getvalue())
            assert attach_payload["worker"]["host_id"] == "remote-gpu"

            list_buf = io.StringIO()
            assert cli.main(["worker", "list", "--json"], client=sdk_client, stdout=list_buf) == 0
            assert json.loads(list_buf.getvalue())["workers"][0]["host_id"] == "remote-gpu"

            # Verify CLI parser accepts `ll serve --no-local-compute --worker ... --worker-token-file ...`
            parsed = cli._parser().parse_args([
                "serve", "--no-local-compute",
                "--worker", f"remote-gpu={srv.url}",
                "--worker-token-file", str(tok_file),
            ])
            assert parsed.no_local_compute is True
            assert parsed.workers == [f"remote-gpu={srv.url}"]
            assert parsed.worker_token_file == tok_file

            # Run a full managed LoopLab study/attempt strictly on the remote worker via Supervisor!
            ws = tmp_path / "project_ws"
            ws.mkdir()
            (ws / "run_remote.py").write_text(
                "import json, os, pathlib\n"
                "print('managed-remote-log: host=' + os.environ.get('LOOPLAB_HOST_ID', ''))\n"
                "pathlib.Path('artifact.json').write_text(json.dumps({'trained_on': os.environ['LOOPLAB_HOST_ID']}))\n"
                "pathlib.Path(os.environ['LOOPLAB_METRICS_PATH']).write_text(json.dumps({'val_acc': 0.88}))\n",
                encoding="utf-8",
            )
            from looplab.runtime.managed_stage import capture_source

            src_ref = capture_source(ws, runtime.artifacts, runtime.owner, excluded=set())
            contract = d.EvalContract("eval-acc", "a" * 64, "rel-1", "val_acc")
            start_rec = runtime.service.start(
                c.StartCommand(
                    create_spec=c.CreateStudySpec("study-remote", "remote-task"),
                    domain="generic",
                    protocol=c.ProtocolSpec(eval_contracts=(contract,)),
                    idempotency_key="start-remote-1",
                ),
                runtime.owner,
            )
            assert start_rec.http_status == 200
            stage = d.StageSpec(
                stage_id="fit",
                role="fit",
                argv=(sys.executable, "run_remote.py"),
                cwd=".",
                outputs={"artifact": "artifact.json"},
                resources=d.ResourceSpec(topology="1gpu"),
                timeout_s=30.0,
            )
            submit_rec = runtime.service.submit(
                c.SubmitExperiment(
                    study_id="study-remote",
                    protocol_rev=1,
                    driver_term=1,
                    payload=c.ExperimentPayload(
                        experiment_id="exp-1",
                        attempt_id="att-remote-1",
                        arm_name="arm-remote",
                        eval_contract_id=contract.eval_contract_id,
                        source_digest=src_ref.sha256,
                        applied_config_digest=d.content_digest((stage,)),
                        stages=(stage,),
                        source_ref=src_ref,
                    ),
                    idempotency_key="submit-remote-1",
                ),
                runtime.owner,
            )
            assert submit_rec.http_status == 200

            def _tick_until_done():
                runtime.tick()
                snap = runtime.service.status(c.StatusCommand("study-remote", "full"), runtime.owner)
                att = next(a for a in snap.attempts if a.attempt_id == "att-remote-1")
                return att if att.state in {d.AttemptState.SUCCEEDED, d.AttemptState.FAILED} else None

            final_att = _wait_until(_tick_until_done, timeout_s=15.0, poll_s=0.1)
            assert final_att.state == d.AttemptState.SUCCEEDED
            assert final_att.metrics.get("val_acc") == 0.88

            # Verify transparent remote log reading via GET /api/attempts/{id}/logs
            r_logs = client.get(
                "/api/attempts/att-remote-1/logs",
                headers={"X-LoopLab-Owner": "owner-tok"},
            )
            assert r_logs.status_code == 200
            assert "managed-remote-log: host=remote-gpu" in r_logs.json()["text"]
        finally:
            runtime.close()


def test_v260_purity_zero_domain_words_zero_new_core_or_sqlite() -> None:
    """8. Enforce golden kernel constraints: 0 domain words, +0 core entities, +0 SQLite DBs."""
    root = Path(__file__).resolve().parents[1]
    looplab_dir = root / "looplab"
    remote_mod = (looplab_dir / "adapters" / "compute" / "remote_worker.py").read_text(encoding="utf-8")

    # +0 SQLite databases in remote_worker.py
    assert "sqlite3" not in remote_mod
    assert "connect_journal" not in remote_mod

    # 0 forbidden domain/project/framework words anywhere in looplab/
    forbidden = re.compile(
        r"(?<![^\W_])(?:"
        + "ut" + "1|"
        + "sam" + "okat|"
        + "fri" + "da|"
        + "qw" + "en|"
        + "dark" + "store|"
        + "minione" + "rec"
        + r")(?![^\W_])",
        re.IGNORECASE,
    )
    hits: list[str] = []
    for path in sorted(looplab_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if forbidden.search(line):
                hits.append(f"{path.relative_to(root)}:{lineno}")
    assert not hits, f"Forbidden domain terms found: {hits}"

    # Core directory contains only the original 7 canonical modules (+0 new core files)
    core_files = sorted(p.name for p in (looplab_dir / "core").glob("*.py"))
    assert core_files == [
        "__init__.py", "leases.py", "meter.py", "policy.py", "ports.py", "service.py", "state_machine.py",
    ]
    assert looplab.__version__ in {"2.6.0", "2.7.0", "2.7.1", "2.7.2", "2.7.3", "2.8.0"}


def test_remote_multistage_dag_with_stage_inputs_and_snapshot_include(tmp_path: Path) -> None:
    """9. Multi-stage DAG (producer -> consumer) transfers stage inputs and snapshot_include files over HTTP."""
    token = "dag-token-v260"
    remote_sim = SimulatedAcceleratorProvider(AcceleratorVendor.NVIDIA_GPU, count=2)
    worker_app = WorkerHTTPApp(
        host_id="node-dag",
        state_dir=tmp_path / "worker-dag",
        token=token,
        inventory_provider=remote_sim,
    )
    ws = tmp_path / "ws_dag"
    ws.mkdir()
    (ws / ".gitignore").write_text("included_cfg.json\n", encoding="utf-8")
    (ws / "included_cfg.json").write_text(json.dumps({"scale": 3}), encoding="utf-8")
    (ws / "stage_fit.py").write_text(
        "import json, pathlib\n"
        "cfg = json.loads(pathlib.Path('included_cfg.json').read_text())\n"
        "pathlib.Path('preds.json').write_text(json.dumps({'pred': 7 * cfg['scale']}))\n",
        encoding="utf-8",
    )
    (ws / "stage_eval.py").write_text(
        "import json, os, pathlib\n"
        "inp = json.loads(pathlib.Path(os.environ['LOOPLAB_INPUT_PREDS']).read_text())\n"
        "score = inp['pred'] / 25.0\n"
        "pathlib.Path(os.environ['LOOPLAB_METRICS_PATH']).write_text(json.dumps({'metric_x': score}))\n",
        encoding="utf-8",
    )

    from looplab.runtime.managed_stage import capture_source

    with WorkerHTTPServer(("127.0.0.1", 0), worker_app) as srv:
        runtime = build_local_runtime(
            tmp_path / "ctrl-dag",
            volatile_demo=True,
            enable_local_compute=False,
            remote_workers=[{"host_id": "node-dag", "url": srv.url, "token": token}],
        )
        try:
            src_ref = capture_source(
                ws, runtime.artifacts, runtime.owner, excluded=set(), snapshot_include=("included_cfg.json",),
            )
            contract = d.EvalContract("eval-x", "b" * 64, "rel-1", "metric_x")
            assert runtime.service.start(
                c.StartCommand(
                    create_spec=c.CreateStudySpec("study-dag", "dag-task"),
                    domain="generic",
                    protocol=c.ProtocolSpec(eval_contracts=(contract,)),
                    idempotency_key="start-dag-1",
                ),
                runtime.owner,
            ).http_status == 200
            st_fit = d.StageSpec(
                stage_id="fit",
                role="fit",
                argv=(sys.executable, "stage_fit.py"),
                cwd=".",
                outputs={"preds": "preds.json"},
                resources=d.ResourceSpec(topology="1gpu"),
                timeout_s=30.0,
            )
            st_eval = d.StageSpec(
                stage_id="eval",
                role="postprocess",
                argv=(sys.executable, "stage_eval.py"),
                cwd=".",
                needs=("fit",),
                inputs={"preds": "stage:fit/preds"},
                resources=d.ResourceSpec(topology="1gpu"),
                timeout_s=30.0,
            )
            assert runtime.service.submit(
                c.SubmitExperiment(
                    study_id="study-dag",
                    protocol_rev=1,
                    driver_term=1,
                    payload=c.ExperimentPayload(
                        experiment_id="exp-dag",
                        attempt_id="att-dag-1",
                        arm_name="arm-dag",
                        eval_contract_id=contract.eval_contract_id,
                        source_digest=src_ref.sha256,
                        applied_config_digest=d.content_digest((st_fit, st_eval)),
                        stages=(st_fit, st_eval),
                        source_ref=src_ref,
                    ),
                    idempotency_key="submit-dag-1",
                ),
                runtime.owner,
            ).http_status == 200

            def _tick_dag():
                runtime.tick()
                snap = runtime.service.status(c.StatusCommand("study-dag", "full"), runtime.owner)
                att = next(a for a in snap.attempts if a.attempt_id == "att-dag-1")
                return att if att.state in {d.AttemptState.SUCCEEDED, d.AttemptState.FAILED} else None

            final_att = _wait_until(_tick_dag, timeout_s=15.0, poll_s=0.1)
            assert final_att.state == d.AttemptState.SUCCEEDED
            assert final_att.metrics.get("metric_x") == pytest.approx(21 / 25.0)
        finally:
            runtime.close()
