"""Driven coverage of the host scorer's output-silence watchdog."""
import json
import sys

import pytest
from pydantic import ValidationError

from looplab.adapters.repo_task import HostScorerSpec, RepoTask
from looplab.cli import _load_task
from looplab.engine.eval_stages import EvalStagesMixin
from looplab.runtime.command_eval import run_command_eval


class _Stages(EvalStagesMixin):
    pass


@pytest.fixture
def make_pipeline(tmp_path):
    def make(body, *, window=None, deadline=3, neighbor=None):
        scorer = tmp_path / "scorer.py"
        scorer.write_text(body, encoding="utf-8")
        work = tmp_path / "workspace"
        work.mkdir()
        host = {"command": [sys.executable, str(scorer)], "timeout": deadline}
        if window is not None:
            host["stall_timeout"] = window
        ev = {"host_scorer": host, "metric": {"kind": "stdout_json", "key": "metric"}}
        if neighbor is not None:
            ev["stages"] = [{"name": "prepare", "command": [sys.executable, "-c", neighbor],
                             "timeout": 3}]
        task = RepoTask(id="stall", goal="test watchdog", editable_path=str(work), eval=ev)
        snapshot = tmp_path / "task.snapshot.json"
        snapshot.write_text(task.model_dump_json(), encoding="utf-8")
        recorded = json.loads(snapshot.read_text(encoding="utf-8"))
        host_snapshot = recorded["eval"]["host_scorer"]
        if window is None:
            assert "stall_timeout" not in host_snapshot
        else:
            assert host_snapshot["stall_timeout"] == window
        resumed = _load_task(snapshot, existing_run=True)
        assert resumed.eval.host_scorer.stall_timeout == window
        spec = resumed.eval_spec()
        stages = _Stages()._resolve_stages(str(work), spec, params={})
        if window is None:
            assert "stall_timeout" not in stages[-1]
        else:
            assert stages[-1]["stall_timeout"] == window
        return run_command_eval([], work, 3, spec["metric"], stages=stages, stall_cap=0.1)
    return make


@pytest.mark.parametrize("bad", [True, False, -1, float("nan"), float("inf"), 10**400, "0"])
def test_engine_and_runtime_ignore_corrupt_snapshot_stall_timeout(tmp_path, bad):
    scorer = tmp_path / "scorer.py"
    scorer.write_text("while True: pass", encoding="utf-8")
    work = tmp_path / "workspace"
    work.mkdir()
    spec = {
        "host_scorer": {"command": [sys.executable, str(scorer)], "timeout": 3,
                        "stall_timeout": bad},
        "metric": {"kind": "stdout_json", "key": "metric"},
    }
    stages = _Stages()._resolve_stages(str(work), spec, params={})
    assert "stall_timeout" not in stages[-1]
    stages[-1]["stall_timeout"] = bad
    result = run_command_eval([], work, 3, spec["metric"], stages=stages, stall_cap=0.1)
    assert result.failed_stage == "score" and result.stalled and not result.timed_out


@pytest.mark.parametrize("window", [-1, float("inf"), float("-inf"), float("nan")])
def test_stall_timeout_must_be_finite_and_nonnegative(window):
    with pytest.raises(ValidationError, match="stall_timeout"):
        HostScorerSpec(command=[sys.executable, "/opt/scorer.py"], stall_timeout=window)


@pytest.mark.parametrize("window", [1.5, 0])
def test_quiet_host_scorer_completes(make_pipeline, window):
    result = make_pipeline('import time; time.sleep(0.65); print(\'{"metric": 1}\')',
                           window=window)
    assert result.metric == 1
    assert not result.stalled and not result.timed_out


@pytest.mark.parametrize("window", [4, 0])
def test_host_override_keeps_hard_deadline(make_pipeline, window):
    result = make_pipeline("import time; time.sleep(10)", window=window, deadline=0.6)
    assert result.failed_stage == "score"
    assert result.timed_out and not result.stalled


@pytest.mark.parametrize("window", [1.5, 0])
def test_neighbor_keeps_global_cap(make_pipeline, window):
    result = make_pipeline('print(\'{"metric": 1}\')', window=window,
                           neighbor="import time; time.sleep(10)")
    assert result.failed_stage == "prepare"
    assert result.stalled and not result.timed_out
    assert "STALLED" in result.stderr


@pytest.mark.parametrize("window", [None, 0.4])
def test_silent_busy_host_stalls(make_pipeline, window):
    result = make_pipeline("while True: pass", window=window)
    assert result.failed_stage == "score"
    assert result.stalled and not result.timed_out
    assert "STALLED" in result.stderr
