import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from looplab.core import runtime_build


def test_installed_copy_without_dot_git_reports_exact_package_digest_and_worker_stamp(tmp_path):
    package = tmp_path / "looplab"
    package.mkdir()
    (package / "__init__.py").touch()
    core = package / "core"
    core.mkdir()
    shutil.copyfile(runtime_build.__file__, core / "runtime_build.py")
    digest = runtime_build.package_digest(package)
    (package / "build-stamp.json").write_text(json.dumps(
        {"package_sha256": digest, "git_head": "1" * 40}))
    child = subprocess.check_output(
        [sys.executable, "-c", "import json; from looplab.core.runtime_build import "
         "attempt_runtime_builds; print(json.dumps(attempt_runtime_builds()))"],
        cwd=tmp_path, env={**os.environ, **runtime_build.worker_build_environment()})
    row = json.loads(child)
    assert row["worker"]["package_sha256"] == digest
    assert row["worker"]["git_head"] == "1" * 40
    assert row["api"]["package_sha256"] == runtime_build.runtime_build_info()["package_sha256"]


def test_moving_disk_git_head_never_mutates_loaded_process_stamp_or_restarts_active_run(tmp_path):
    before = runtime_build.runtime_build_info()
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("1" * 40)
    first = runtime_build.runtime_build_info()
    (git / "HEAD").write_text("2" * 40)
    assert runtime_build.runtime_build_info() == first == before
    assert len(before["package_sha256"]) == 64


def test_rollout_fences_the_declared_run_set(tmp_path):
    import pytest

    from looplab.core.errors import ConfigRefusal
    from looplab.events.eventstore import interprocess_lock
    from looplab.maintenance.idle_rollout import idle_rollout

    old = runtime_build.runtime_build_info()["package_sha256"]
    with interprocess_lock(tmp_path / "engine.lock", required=True):
        with pytest.raises(ConfigRefusal, match="live engine"):
            with idle_rollout([tmp_path], expected_old=old, expected_new="f" * 64):
                pytest.fail("active engine admitted for rollout")
    with idle_rollout([tmp_path], expected_old=old, expected_new="f" * 64) as plan:
        assert plan["offline_run_count"] == 1
