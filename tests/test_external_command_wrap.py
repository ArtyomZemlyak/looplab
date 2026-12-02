"""Zero-rewrite external command execution and cross-process idempotency."""
from __future__ import annotations

import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from typer.testing import CliRunner

from looplab.cli import app
from looplab.engine.resources import PerDeviceGpuAllocator
from looplab.harness.external_attempts import (ExternalAttemptRefusal, _pid_alive, _receipt_path,
                                               wrap_command)
from tests._host_fixture import directory_link


def _script(tmp_path, body="print('done')"):
    path = tmp_path / "attempt.py"
    path.write_text(body, encoding="utf-8")
    return path


def _one_receipt(root: Path) -> dict:
    paths = list(root.glob("*/attempts/*.json"))
    assert len(paths) == 1
    return json.loads(paths[0].read_text())


def test_wrap_preserves_argv_cwd_exit_code_and_redacts_secrets(tmp_path, monkeypatch):
    script = _script(tmp_path, """import json, os, sys
with open(os.environ['WRAP_OUT'], 'w') as fh:
    json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(),
               'secret': os.environ.get('WRAP_TEST_SECRET')}, fh)
print('secret value: ' + os.environ.get('WRAP_TEST_SECRET', '<withheld>'))
sys.exit(17)
""")
    output = tmp_path / "observed.json"
    secret = "shapeless-supersecret"
    monkeypatch.setenv("WRAP_OUT", str(output))
    monkeypatch.setenv("WRAP_TEST_SECRET", secret)
    root = tmp_path / "runs"
    result = CliRunner().invoke(app, ["wrap", "--name", "demo", "--run-root", str(root),
                                      "--", sys.executable, str(script), "two words", "'quoted'"])
    assert result.exit_code == 17, result.output
    observed = json.loads(output.read_text())
    assert observed == {"argv": ["two words", "'quoted'"], "cwd": os.getcwd(), "secret": None}
    receipt = _one_receipt(root)
    assert receipt["argv"] == [sys.executable, str(script), "two words", "'quoted'"]
    assert receipt["cwd"] == os.getcwd() and receipt["exit_code"] == 17
    assert receipt["trust"] == "external_observed" and receipt["status"] == "failed"
    assert "WRAP_TEST_SECRET" in receipt["secret_env_names"]
    assert secret not in json.dumps(receipt)


def test_wrap_requires_no_task_yaml_no_llm_and_no_running_ui(tmp_path, monkeypatch):
    script = _script(tmp_path)
    monkeypatch.setattr("looplab.cli.make_llm_client",
                        lambda *args, **kwargs: (_ for _ in ()).throw(
                            AssertionError("LLM construction was not expected")))
    monkeypatch.setattr("looplab.serve.server.make_app",
                        lambda *args, **kwargs: (_ for _ in ()).throw(
                            AssertionError("UI construction was not expected")))
    root = tmp_path / "empty-runs"
    result = CliRunner().invoke(app, ["wrap", "--name", "standalone", "--run-root", str(root),
                                      "--", sys.executable, str(script)])
    assert result.exit_code == 0, result.output
    assert _one_receipt(root)["status"] == "succeeded"
    assert not list(root.rglob("*task*"))
    assert not list(root.rglob("config.snapshot.json"))


def test_windows_dead_pid_is_recoverable_even_without_a_start_time(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr("looplab.harness.external_attempts._windows_process_snapshot",
                        lambda _pid: (False, None))
    assert _pid_alive({"pid": 99999999, "pid_starttime": None}) is False


def test_windows_pid_reuse_and_unreadable_identity_fail_closed(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    snapshots = iter(((True, 200), (None, None), (True, 100)))
    monkeypatch.setattr("looplab.harness.external_attempts._windows_process_snapshot",
                        lambda _pid: next(snapshots))
    row = {"pid": 123, "pid_starttime": 100}
    assert _pid_alive(row) is False
    assert _pid_alive(row) is None
    assert _pid_alive(row) is True


def test_default_idempotency_key_includes_data_slice(tmp_path):
    script = _script(tmp_path)
    root = tmp_path / "runs"

    def invoke(fold):
        return wrap_command(name="shared-inputs", argv=[sys.executable, str(script)],
                            run_root=root, cwd=tmp_path, data_slice={"fold": fold})

    first = invoke("a")
    second = invoke("b")
    replay = invoke("a")
    assert first["spawned"] is True and second["spawned"] is True
    assert replay["spawned"] is False and replay["replayed"] is True
    assert len(list(root.glob("*/attempts/*.json"))) == 2


def test_lost_reply_and_concurrent_retry_with_same_key_spawn_once(tmp_path):
    script = _script(tmp_path, """import json, os, time
with open(os.environ['SPAWNS'], 'a') as fh:
    fh.write(json.dumps(os.getpid()) + '\\n')
time.sleep(0.4)
""")
    spawns = tmp_path / "spawns.jsonl"
    os.environ["SPAWNS"] = str(spawns)
    root = tmp_path / "runs"

    def invoke():
        return wrap_command(name="shared", argv=[sys.executable, str(script)], run_root=root,
                            idempotency_key="stable-key")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: invoke(), range(2)))
    assert first["exit_code"] == second["exit_code"] == 0
    assert {first["spawned"], second["spawned"]} == {True, False}
    assert len(spawns.read_text().splitlines()) == 1
    with pytest.raises(ExternalAttemptRefusal, match="different invocation"):
        wrap_command(name="shared", argv=[sys.executable, str(script), "changed"], run_root=root,
                     idempotency_key="stable-key")
    assert len(spawns.read_text().splitlines()) == 1


def test_gpu_profile_and_budget_refusal_fail_before_spawn(tmp_path, monkeypatch):
    script = _script(tmp_path)
    calls = []
    monkeypatch.setattr("looplab.harness.external_attempts.run_argv",
                        lambda *args, **kwargs: calls.append(args) or (0, "done", "", False))
    with pytest.raises(ExternalAttemptRefusal, match="invalid wrap profile"):
        wrap_command(name="bad-profile", argv=[sys.executable, str(script)],
                     run_root=tmp_path / "runs", profile=str(tmp_path / "missing.json"))
    assert calls == []
    with pytest.raises(ExternalAttemptRefusal, match="visible"):
        wrap_command(name="no-gpu", argv=[sys.executable, str(script)],
                     run_root=tmp_path / "runs", gpus="auto:1",
                     allocator_factory=lambda path: PerDeviceGpuAllocator(path, inventory=[]))
    assert calls == []

    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"wall_timeout_s": 10, "max_gpu_seconds": 5}))
    inventory = [{"index": 0, "uuid": "GPU-fake"}]
    with pytest.raises(ExternalAttemptRefusal, match="max_gpu_seconds"):
        wrap_command(name="over-budget", argv=[sys.executable, str(script)],
                     run_root=tmp_path / "runs", gpus="auto:1", profile=str(profile),
                     allocator_factory=lambda path: PerDeviceGpuAllocator(path, inventory=inventory))
    assert calls == []


def test_wrap_redacts_flag_values_and_key_but_preserves_execution(tmp_path):
    script = _script(tmp_path, """import sys
assert sys.argv[1:] == ['--password', 'short-secret', '--api-key=other-secret', '']
""")
    row = wrap_command(name="example", argv=[sys.executable, str(script), "--password",
                       "short-secret", "--api-key=other-secret", ""],
                       run_root=tmp_path, idempotency_key="private-retry-key")
    assert row["exit_code"] == 0
    assert row["argv"][-4:] == ["--password", "***", "--api-key=***", ""]
    persisted = json.dumps(_one_receipt(tmp_path))
    assert all(value not in persisted for value in ("short-secret", "other-secret",
                                                    "private-retry-key"))


def test_cpu_wrap_disables_device_visibility_without_a_lease(tmp_path, monkeypatch):
    script = _script(tmp_path, "import os; assert os.environ['CUDA_VISIBLE_DEVICES'] == ''")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "fake-device")
    row = wrap_command(name="cpu", argv=[sys.executable, str(script)], run_root=tmp_path)
    assert row["exit_code"] == 0


def test_wrap_holds_fake_device_until_owned_descendants_exit(tmp_path, monkeypatch):
    from looplab.harness import external_attempts

    calls = []

    class Lease:
        cuda_visible_devices = "GPU-fake"
        physical_ids = ["GPU-fake"]

        def release(self):
            calls.append("release")

    class Allocator:
        def acquire(self, **kwargs):
            return Lease()

        def cancel_pending(self):
            pass

    def execute(*args, process_ownership, **kwargs):
        process_ownership["tracked"] = True
        return 0, "", "", False

    def alive(record):
        assert record["tracked"] is True
        calls.append("probe")
        return calls.count("probe") == 1

    monkeypatch.setattr(external_attempts, "run_argv", execute)
    monkeypatch.setattr("looplab.runtime.sandbox.process_ownership_alive", alive)
    result = wrap_command(name="tracked", argv=["example"], run_root=tmp_path, gpus="auto:1",
                          allocator_factory=lambda _: Allocator(), sleep=lambda _: None)
    assert calls == ["probe", "probe", "release"]
    assert result["process_exited"] is True and result["lease_released"] is True


def test_ordinal_gpu_selectors_bind_exact_cards_and_bad_config_fails_before_lease(
        tmp_path, monkeypatch):
    from looplab.harness import external_attempts

    inventory = [{"index": idx, "uuid": f"GPU-fake-{idx}"} for idx in range(4)]
    lease_path = tmp_path / "pool.lock"
    observed = {}

    def execute(argv, cwd, timeout, env, **kwargs):
        observed[argv[-1]] = env["CUDA_VISIBLE_DEVICES"]
        return 0, "", "", False

    monkeypatch.setattr(external_attempts, "run_argv", execute)
    r0 = wrap_command(name="ord-zero", argv=["cmd", "zero"], run_root=tmp_path / "runs",
                      gpus="0", cwd=tmp_path,
                      allocator_factory=lambda _: PerDeviceGpuAllocator(lease_path, inventory=inventory))
    r2 = wrap_command(name="ord-two", argv=["cmd", "two"], run_root=tmp_path / "runs",
                      gpus="2", cwd=tmp_path,
                      allocator_factory=lambda _: PerDeviceGpuAllocator(lease_path, inventory=inventory))
    assert r0["devices"] == ["GPU-fake-0"] and observed["zero"] == "GPU-fake-0"
    assert r2["devices"] == ["GPU-fake-2"] and observed["two"] == "GPU-fake-2"

    lease_calls = []
    with pytest.raises(ExternalAttemptRefusal, match="invalid config file"):
        wrap_command(name="bad-cfg", argv=["cmd"], run_root=tmp_path / "runs",
                     gpus="0", cwd=tmp_path,
                     config_files=[{"path": "missing.yaml", "sha256": "0" * 64}],
                     allocator_factory=lambda _: lease_calls.append(1))
    assert lease_calls == []
    assert not list((tmp_path / "runs" / "bad-cfg").rglob("*.json"))


def test_crash_during_spawn_still_records_lease_released_after_quarantine(tmp_path, monkeypatch):
    from looplab.harness import external_attempts

    events = []

    class Lease:
        cuda_visible_devices = "GPU-fake-0"
        physical_ids = ["GPU-fake-0"]

        def release(self):
            events.append("release")

    class Allocator:
        def acquire(self, **kwargs):
            return Lease()

        def cancel_pending(self):
            pass

    def boom(*args, **kwargs):
        raise RuntimeError("transport failed mid-execution")

    monkeypatch.setattr(external_attempts, "run_argv", boom)
    monkeypatch.setattr("looplab.runtime.sandbox.process_ownership_alive", lambda _: False)
    with pytest.raises(ExternalAttemptRefusal, match="before terminal"):
        wrap_command(name="crashed", argv=["example"], run_root=tmp_path, gpus="auto:1",
                     idempotency_key="crash-key", allocator_factory=lambda _: Allocator())
    assert events == ["release"]
    receipt = _one_receipt(tmp_path)
    assert receipt["status"] == "outcome_unknown"
    assert receipt["lease_released"] is True and receipt["devices"] == ["GPU-fake-0"]


def test_wrap_refuses_symlinked_attempts_dir_receipt_and_midflight_replacement(tmp_path):
    """P1-05 regression: symlinked `<name>`, `<name>/attempts`, receipt `.json` / `.lock`, or
    mid-flight directory replacement are refused fail-closed without writing outside `run_root`."""
    outside = tmp_path / "outside_escape"
    outside.mkdir()
    run_root = tmp_path / "runs"
    run_root.mkdir()
    script = _script(tmp_path, "print('should_not_escape')")

    # 1. `<run_root>/<name>/attempts` symlinked outside `run_root`
    (run_root / "sym-attempts").mkdir()
    directory_link(run_root / "sym-attempts" / "attempts", outside)
    with pytest.raises(ExternalAttemptRefusal) as err_att:
        wrap_command(name="sym-attempts", argv=[sys.executable, str(script)], run_root=run_root)
    assert err_att.value.code == "receipt_path_unsafe"
    assert list(outside.iterdir()) == []

    # 2. `<run_root>/<name>` symlinked outside `run_root`
    directory_link(run_root / "sym-parent", outside)
    with pytest.raises(ExternalAttemptRefusal) as err_par:
        wrap_command(name="sym-parent", argv=[sys.executable, str(script)], run_root=run_root)
    assert err_par.value.code == "receipt_path_unsafe"
    assert list(outside.iterdir()) == []

    # 3. Pre-planted file links require symlink privilege on Windows; directory/reparse cases above
    # and the mid-flight case below remain active on every platform.
    if os.name != "nt":
        from looplab.harness.external_attempts import _digest
        plain_att = run_root / "sym-file" / "attempts"
        plain_att.mkdir(mode=0o700, parents=True)
        receipt_name = f"{_digest('fixed-key')[:32]}.json"
        target_secret = outside / "victim.json"
        (plain_att / receipt_name).symlink_to(target_secret)
        with pytest.raises(ExternalAttemptRefusal) as err_rec:
            wrap_command(
                name="sym-file",
                argv=[sys.executable, str(script)],
                run_root=run_root,
                idempotency_key="fixed-key",
            )
        assert err_rec.value.code == "receipt_path_unsafe"
        assert not target_secret.exists()

        (plain_att / receipt_name).unlink()
        (plain_att / f"{receipt_name}.lock").symlink_to(outside / "victim.lock")
        with pytest.raises(ExternalAttemptRefusal) as err_lck:
            wrap_command(
                name="sym-file",
                argv=[sys.executable, str(script)],
                run_root=run_root,
                idempotency_key="fixed-key",
            )
        assert err_lck.value.code == "receipt_path_unsafe"
        assert list(outside.iterdir()) == []

    # 4. Mid-flight replacement of `attempts/` while child runs refuses terminal write outside `run_root`
    import shutil
    from looplab.harness import external_attempts

    race_root = tmp_path / "race_runs"
    race_root.mkdir()
    real_run_argv = external_attempts.run_argv

    def swap_attempts_during_run(*args, **kwargs):
        res = real_run_argv(*args, **kwargs)
        att_dir = race_root / "raced" / "attempts"
        shutil.rmtree(att_dir)
        directory_link(att_dir, outside)
        return res

    old_fn = external_attempts.run_argv
    external_attempts.run_argv = swap_attempts_during_run
    try:
        with pytest.raises(ExternalAttemptRefusal) as err_race:
            wrap_command(name="raced", argv=[sys.executable, str(script)], run_root=race_root)
        assert err_race.value.code == "receipt_path_unsafe"
    finally:
        external_attempts.run_argv = old_fn
    assert list(outside.iterdir()) == []
