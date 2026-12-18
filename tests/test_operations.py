"""Portable journal transport, client listeners and stage boundary integration."""

from contextlib import closing
from io import StringIO
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
from time import monotonic, sleep

import pytest

from looplab.adapters.authority import sqlite_store, state_backup
from looplab.adapters.sqlite import connect
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.sdk import HTTPTransport
from looplab.protocol import dto as d
from looplab.protocol.errors import ProtocolError
from looplab.runtime.managed_stage import ManagedStageFiles
from looplab.runtime.stage_dag import StageDAG
from looplab.web.attempt_evidence import _stage_files


def test_bundle_fuse_transport_restore_and_corruption(tmp_path, monkeypatch):
    root, remote, restored = (tmp_path / x for x in ("live", "remote", "restored"))
    with build_local_runtime(root, volatile_demo=True) as runtime:
        original = runtime.authority.health().store_incarnation_id
        remote.mkdir()
        vault = root / "domain_pack" / "vault"
        vault.mkdir(parents=True)
        (vault / "alpha.sqlite").write_bytes(b"excluded")
        with closing(connect(vault.parent / "pins.sqlite")) as db:
            db.execute("CREATE TABLE pins(id TEXT)")
            assert [db.execute("PRAGMA " + setting).fetchone()[0] for setting in (
                "journal_mode", "synchronous", "busy_timeout",
            )] == ["wal", 2, 15000]
        monkeypatch.setattr(sqlite_store, "_mounts", lambda: iter([(tmp_path, "tmpfs"), (remote, "fuse.geesefs")]))
        with pytest.raises(ProtocolError, match="fuse"):
            sqlite_store.SQLiteAuthorityStore(remote / "db")
        with monkeypatch.context() as scoped:
            scoped.setattr(os, "link", lambda *args: pytest.fail("hard link during export"))
            captured = StringIO()
            args = ["backup", "--state-dir", str(root), "--to", str(remote), "--volatile-demo"]
            assert cli.main(args, stdout=captured) == 0
            archive = Path(json.loads(captured.getvalue())["archive"])
        with pytest.raises(ProtocolError, match="fuse"):
            state_backup.restore_state_bundle(archive, remote / "new", volatile_demo=True)
        with tarfile.open(archive) as tar:
            paths = tar.getnames()
            assert "allocator.sqlite" in paths and "domain_pack/pins.sqlite" in paths
            assert not any("vault" in path for path in paths)
        output = StringIO()
        assert cli.main(["restore", str(remote), "--to", str(restored), "--volatile-demo"], stdout=output) == 0
        health = json.loads(output.getvalue())["health"]
        assert health["reconciliation_required"] and health["store_incarnation_id"] != original
        with pytest.raises(ValueError, match="new state"):
            state_backup.restore_state_bundle(archive, restored, volatile_demo=True)
        with archive.open("r+b") as stream:
            stream.write(b"!")
        with pytest.raises(ValueError, match="readback"):
            state_backup.restore_state_bundle(archive, tmp_path / "broken", volatile_demo=True)
        assert not (tmp_path / "broken").exists()


def test_publication_readback_failure_preserves_pointer(tmp_path, monkeypatch):
    source = tmp_path / "bundle"
    source.write_bytes(b"data")
    marker = tmp_path / "LATEST_SNAPSHOT.json"
    marker.write_text("before")
    digest = state_backup._digest(source)
    monkeypatch.setattr(state_backup, "_digest", lambda _: "invalid")
    with pytest.raises(ValueError, match="readback"):
        state_backup._publish(source, tmp_path, digest, "abc", 1, 5)
    assert marker.read_text() == "before" and not list(tmp_path.glob("*.part"))


def test_dual_listener_and_explicit_tcp_policy(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("SOCKET", "SERVICE_FACTORY", "OWNER_TOKEN", "WORKER_TOKEN"):
        monkeypatch.delenv("LOOPLAB_" + name, raising=False)
    base = ["ui", "--volatile-demo", "--state-dir", "state", "--socket", "ll.sock"]
    for flags, message in [
        (["--port", "8765"], "--allow-loopback-http"),
        (["--allow-loopback-http"], "TOKEN"),
        (["--host", "0.0.0.0", "--allow-loopback-http"], "loopback address"),
    ]:
        out = StringIO()
        assert cli.main([*base, *flags], stdout=out) == 1 and message in out.getvalue()
    with socket.socket() as test_socket:
        test_socket.bind(("127.0.0.1", 0))
        port = test_socket.getsockname()[1]
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "LOOPLAB_OWNER_TOKEN": "fixture"}
    with subprocess.Popen([sys.executable, "-m", "looplab.clients.cli", *base, "--port", str(port),
                           "--allow-loopback-http"], env=env) as server:
        try:
            deadline = monotonic() + 10
            while not Path("ll.sock").exists() and monotonic() < deadline and server.poll() is None:
                sleep(.04)
            assert server.poll() is None and Path("ll.sock").exists()
            url = f"http://127.0.0.1:{port}"
            for transport, status in (
                (HTTPTransport(unix_socket="ll.sock"), 200), (HTTPTransport(url), 401),
                (HTTPTransport(url, owner_token="fixture"), 200),
            ):
                assert transport.request("GET", "/api/overview").status == status
        finally:
            server.terminate()
            server.wait(timeout=10)
    assert not Path("ll.sock").exists()


@pytest.mark.parametrize("key", ["LOOPLAB_STAGE_ID", "CUDA_VISIBLE_DEVICES", "GPU_DEVICE_ORDINAL", "A-B", "1INVALID"])
def test_environment_fences(tmp_path, key):
    spec = d.StageSpec("fit", "fit", ("true",), env={key: "x"})
    assert not spec.valid_environment()
    with pytest.raises(ProtocolError):
        StageDAG([spec], cache_dir=tmp_path)


def test_managed_stage_output_size_and_manifests(tmp_path):
    with build_local_runtime(tmp_path / "s", volatile_demo=True) as rt:
        files = ManagedStageFiles(tmp_path, rt.artifacts, max_output_bytes=4)
        work = tmp_path / "invocation/work"
        work.mkdir(parents=True)
        spec = d.StageSpec("test", "fit", ("true",), outputs={"log": "stdout.log"})
        stage = d.StageRun("a", "test", 1, "fit", "invocation", spec=spec)
        event = d.ExecutionObservation("invocation", d.ExecutionFence("s", 1), d.StageState.SUCCEEDED)
        log = work / "stdout.log"
        log.write_text("large")
        assert files.settle(stage, event, rt.owner)[0].state == d.StageState.FAILED
        log.write_text("okay")
        result, (ref,) = files.settle(stage, event, rt.owner)
        with rt.artifacts.open(ref, None, rt.owner) as stream:
            manifest = json.load(stream)
        assert manifest["stage_id"] == "test" and manifest["attempt_id"] == "a"
        from dataclasses import replace
        from looplab.runtime.stage_dag import _put_json

        for invocation, expected in (("invocation", 1), ("wrong", 0)):
            old = _put_json(rt.artifacts, rt.owner, {"invocation": invocation, "outputs": manifest["outputs"]})
            bound = replace(stage, output_manifest_ref=old.sha256)
            assert len(list(_stage_files(rt.artifacts, bound, rt.owner))) == expected
        assert result.output_manifest_ref == ref.sha256


@pytest.mark.parametrize("lost_result", [False, True])
def test_observation_replay_heartbeat_and_recover_all(tmp_path, monkeypatch, lost_result):
    from tests.test_runtime_supervisor import _snapshot, _start, _submit, _until

    root = tmp_path / "state"
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LOOPLAB_SERVICE_FACTORY", raising=False)
    with build_local_runtime(root, volatile_demo=True) as rt:
        _start(rt)
        _submit(rt, tmp_path, ("fit", "printf x >> ran; while [ ! -f done ]; do sleep .05; done"))
        seen = []
        observe = rt.service.observe_stage

        def record(update, access):
            receipt = observe(update, access)
            seen.append((update, receipt))
            return receipt

        monkeypatch.setattr(rt.service, "observe_stage", record)
        try:
            _until(lambda: _snapshot(rt).stages[0].state == d.StageState.RUNNING, tick=rt.tick)
            stage = _snapshot(rt).stages[0]
            _until(lambda: any((root / "processes").glob("*.heartbeat")))
            heartbeat = next((root / "processes").glob("*.heartbeat"))
            assert json.loads(heartbeat.read_bytes())["elapsed_s"] >= 0
            from looplab.clients.http_server import HeaderAuth
            from looplab.clients.sdk import OWNER_HEADER
            from looplab.web.app import create_app
            from tests.test_clients_and_delivery import TestClient

            app = create_app(rt.service, auth=HeaderAuth(owners={"fixture": rt.owner}))
            with TestClient(app, headers={OWNER_HEADER: "fixture"}) as http:
                info = http.get("/api/attempts/attempt").json()
                assert info["telemetry"]["fit"]["elapsed_s"] >= 0
            for update, receipt in seen:
                assert update.idempotency_key.startswith("supervisor:observe:")
                assert observe(update, rt.supervisor.access) == receipt
            assert seen and _snapshot(rt).stages[0] == stage
        finally:
            (tmp_path / "done").touch()
        _until(lambda: any((root / "processes").glob("*.result")))

    def invoke(flag):
        out = StringIO()
        args = ["recover-local", "--state-dir", str(root), "--volatile-demo", "--socket", "ctl.sock", flag]
        assert cli.main(args, stdout=out) == 0, out.getvalue()
        return json.loads(out.getvalue())["stages"]

    rows = invoke("--list")
    assert len(rows) == 1 and rows[0]["pid"] > 0 and rows[0]["invocation_key"] == stage.invocation_key
    if lost_result:
        from looplab.adapters.compute import local_process

        read = local_process._read

        def missing_result(path):
            if path.suffix == ".result":
                return None
            if path.suffix == ".heartbeat":
                return {"elapsed_s": 89.5}
            return read(path)

        monkeypatch.setattr(local_process, "_read", missing_result)
        with build_local_runtime(root, volatile_demo=True) as recovered:
            lookup = recovered.supervisor._lookup(stage)
            _until(lambda: recovered.compute.reconcile(lookup).state == d.StageState.UNKNOWN)
            observed = recovered.compute.reconcile(lookup)
            assert observed.state == d.StageState.CRASHED and observed.elapsed_s == 89.5
        assert invoke("--all")[0]["state"] == d.StageState.CRASHED
    else:
        assert invoke("--all")[0]["state"] == d.StageState.SUCCEEDED
    assert invoke("--all") == [] and (tmp_path / "ran").read_text() == "x"


def test_journal_and_wire_reject_malformed_data():
    from looplab.protocol.commands import decode_value

    with pytest.raises(TypeError, match="keys must be strings"):
        d.StageSpec("test", "fit", env={12: "x"})
    spec = d.StageSpec("test", "fit")
    body = json.loads(sqlite_store._record(spec))
    body["value"].pop("env")
    assert sqlite_store._read_record(d.StageSpec, json.dumps(body)) == spec
    assert "env" not in d.to_wire(spec)
    with pytest.raises(ValueError):
        decode_value(d.StageSpec, {"stage_id": "test", "role": "fit", "env": {"A": 42}})
    for fields in ('"timeout_s":1e999,', '"stage_id":"overwritten",'):
        bad = json.dumps(body).replace('"value": {', '"value": {' + fields, 1)
        with pytest.raises(ProtocolError, match="malformed"):
            sqlite_store._read_record(d.StageSpec, bad)


def test_stage_environment_in_yaml_and_ledger(tmp_path):
    from looplab.protocol import commands as c
    from tests.test_runtime_supervisor import OWNER, _start

    manifest = tmp_path / "stages.yaml"

    def parse(**options):
        row = {"id": "fit", "role": "fit", **options}
        manifest.write_text(json.dumps({"api_version": "looplab.stages/v1", "stages": [row]}))
        return StageDAG.from_yaml(manifest, cache_dir=tmp_path / "cache").stages

    run = {"argv": ["true"], "env": {"VAR": "val"}}
    stages = parse(run=run)
    assert stages == parse(run={"argv": ["true"]}, env=run["env"])
    assert d.content_digest(stages) != d.content_digest(parse(run={"argv": ["true"]}))
    with pytest.raises(ProtocolError):
        parse(run=run, env={"VAR": "other"})
    with build_local_runtime(tmp_path / "state", volatile_demo=True) as runtime:
        _start(runtime)
        invalid = d.StageSpec("fit", "fit", ("true",), env={"LOOPLAB_STAGE_ID": "other"})
        payload = c.ExperimentPayload("exp", "att", "arm", "eval", "src", "cfg", (invalid,))
        receipt = runtime.service.submit(c.SubmitExperiment("study", payload), OWNER)
        assert receipt.error.code == "INVALID_REQUEST"


def test_snapshot_rotation_prefers_sequence_over_coarse_mtime_and_long_paths(tmp_path):
    from looplab.clients.http_server import validate_tcp
    from looplab.protocol import commands as c

    with pytest.raises(ValueError, match="loopback address"):
        validate_tcp("localhost", 8765, None, None, True)

    deep_dir = "/" + "/".join(["segment_" + str(idx) for idx in range(35)])
    assert len(deep_dir) > 300
    decoded = c.decode_value(c.AdoptPayload, {
        "experiment_id": "e", "attempt_id": "a", "arm_name": "arm", "eval_contract_id": "open",
        "source_digest": "s", "applied_config_digest": "c", "observed_run_dir": deep_dir,
    })
    assert decoded.observed_run_dir == deep_dir

    source = tmp_path / "bundle.tar"
    source.write_bytes(b"archive-bytes")
    digest = state_backup._digest(source)
    remote = tmp_path / "remote"
    fixed_ns = 1_700_000_000 * 10**9
    for seq in (8, 9, 10):
        published = Path(state_backup._publish(source, remote, digest, "inc1", seq, keep=3))
        os.utime(published, ns=(fixed_ns, fixed_ns))
    latest = Path(state_backup._publish(source, remote, digest, "inc1", 11, keep=2))
    os.utime(latest, ns=(fixed_ns, fixed_ns))
    remaining = sorted(item.name for item in remote.glob("snap-*.tar"))
    assert remaining == [f"snap-inc1-10-{digest}.tar", f"snap-inc1-11-{digest}.tar"]
