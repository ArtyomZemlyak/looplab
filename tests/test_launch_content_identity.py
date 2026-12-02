import hashlib
import json
import sys

import pytest

from looplab.core.attempt_identity import resolved_launch
from looplab.harness.external_attempts import ExternalAttemptRefusal, wrap_command


def test_bind_local_script_source_config_and_allowlisted_env(tmp_path, monkeypatch):
    runner = tmp_path / "runner.sh"
    runner.write_text("echo 1")
    source = tmp_path / "src"
    source.mkdir()
    module = source / "trainer.py"
    module.write_text("x = 1")
    config = tmp_path / "fit.json"
    config.write_text('{"lr": 1}')
    evaluator = tmp_path / "eval.py"
    evaluator.write_text("x = 1")
    monkeypatch.setenv("SEED", "12")
    monkeypatch.setenv("PRIVATE_API_TOKEN", "a-secret-value-in-parent-env")

    def launch():
        return resolved_launch(
            argv=["bash", runner.name, "a-secret-value-in-parent-env"], cwd=tmp_path,
            env={}, config_files=[{"path": config.name,
                                   "sha256": hashlib.sha256(config.read_bytes()).hexdigest()}],
            data_slice={}, source_roots=["src"], evaluator_files=["eval.py"],
        )

    initial = launch()
    assert initial == launch()
    assert "a-secret-value-in-parent-env" not in json.dumps(initial)
    assert initial["env"] == {"SEED": "12"}
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "trainer.pyc").write_bytes(b"cache")
    assert launch() == initial

    previous = initial
    for path in (runner, module, config, evaluator):
        path.write_text(path.read_text().replace("1", "2"))
        updated = launch()
        assert previous["launch_sha256"] != updated["launch_sha256"]
        previous = updated
    monkeypatch.setenv("SEED", "13")
    assert launch()["launch_sha256"] != previous["launch_sha256"]


def test_inline_resolved_config_is_bound(tmp_path):
    kwargs = dict(argv=["bash", "-c", "true"], cwd=tmp_path, env={},
                  config_files=[], data_slice={})
    assert (resolved_launch(**kwargs, resolved_config={"depth": 1})["launch_sha256"]
            != resolved_launch(**kwargs, resolved_config={"depth": 2})["launch_sha256"])


def test_command_config_path_and_env_allowlist(tmp_path):
    cfg = tmp_path / "fit.json"
    cfg.write_text('{"lr": 1}')
    kwargs = dict(argv=["python", "fit.py", "--config=fit.json"], cwd=tmp_path,
                  env={"VARIANT": "x", "UNDECLARED": "y"}, env_allowlist=("VARIANT",),
                  config_files=[], data_slice={})
    first = resolved_launch(**kwargs)
    assert first["env"] == {"VARIANT": "x"}
    cfg.write_text('{"lr": 2}')
    assert first["launch_sha256"] != resolved_launch(**kwargs)["launch_sha256"]


def test_wrap_replay_refuses_changed_script_before_allocator(tmp_path):
    script = tmp_path / "runner.py"
    script.write_text("print('first')")
    kwargs = dict(name="content-bound", argv=[sys.executable, script.name], cwd=tmp_path,
                  run_root=tmp_path / "runs", idempotency_key="same-launch")
    first = wrap_command(**kwargs)
    assert first["status"] == "succeeded"
    script.write_text("print('second')")
    with pytest.raises(ExternalAttemptRefusal) as exc:
        wrap_command(**kwargs)
    assert exc.value.code == "idempotency_conflict"


def test_wrap_binds_declared_source_and_rejects_replay_after_edit(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    module = source / "trainer.py"
    module.write_text("VALUE = 1")
    kwargs = dict(name="source-bound", argv=[sys.executable, "-c", "pass"], cwd=tmp_path,
                  run_root=tmp_path / "runs", idempotency_key="same-source",
                  source_roots=["src"])
    assert wrap_command(**kwargs)["status"] == "succeeded"
    module.write_text("VALUE = 2")
    with pytest.raises(ExternalAttemptRefusal) as exc:
        wrap_command(**kwargs)
    assert exc.value.code == "idempotency_conflict"


def test_wrap_rechecks_content_after_lease_wait(tmp_path):
    script = tmp_path / "runner.py"
    script.write_text("import pathlib; pathlib.Path('ran').touch()")

    class Lease:
        physical_ids = ["GPU-fake"]
        cuda_visible_devices = "GPU-fake"
        group_env = {}
        released = False

        def release(self):
            self.released = True

    class Allocator:
        def __init__(self):
            self.lease = Lease()

        def acquire(self, **_kwargs):
            script.write_text("import pathlib; pathlib.Path('changed').touch()")
            return self.lease

        def cancel_pending(self):
            pass

    allocator = Allocator()
    with pytest.raises(ExternalAttemptRefusal) as exc:
        wrap_command(name="raced-content", argv=[sys.executable, script.name], cwd=tmp_path,
                     run_root=tmp_path / "runs", gpus="auto:1", profile="gpu-smoke",
                     allocator_factory=lambda _path: allocator, gpu_sampler=False)
    assert exc.value.code == "launch_content_changed"
    assert allocator.lease.released
    assert not (tmp_path / "ran").exists()
    assert not (tmp_path / "changed").exists()


def test_cli_launch_inputs_replay_and_refuse_source_edit(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from looplab.cli import app

    monkeypatch.chdir(tmp_path)
    source = tmp_path / "src"
    source.mkdir()
    module = source / "trainer.py"
    module.write_text("VALUE = 1")
    inputs = tmp_path / "launch.json"
    inputs.write_text(json.dumps({"source_roots": ["src"]}))
    args = ["wrap", "--name", "cli-content", "--run-root", str(tmp_path / "runs"),
            "--idempotency-key", "cli-key", "--launch-inputs", str(inputs),
            "--", sys.executable, "-c", "pass"]
    runner = CliRunner()
    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    assert json.loads(first.output)["replayed"] is False
    replay = runner.invoke(app, args)
    assert replay.exit_code == 0, replay.output
    assert json.loads(replay.output)["replayed"] is True
    module.write_text("VALUE = 2")
    changed = runner.invoke(app, args)
    assert changed.exit_code == 2
    assert "different invocation" in changed.output
    assert len(list((tmp_path / "runs").glob("*/attempts/*.json"))) == 1
