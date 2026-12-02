import hashlib
import json

from looplab.core.attempt_identity import resolved_launch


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
