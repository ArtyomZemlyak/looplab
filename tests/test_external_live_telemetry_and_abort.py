import os
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from looplab.harness import external_attempts
from looplab.harness.status_projection import attempt_status, discover_attempts


def test_running_log_step_and_incarnation_fenced_abort(tmp_path):
    with ThreadPoolExecutor() as pool:
        future = pool.submit(
            external_attempts.wrap_command, name="fit", run_root=tmp_path,
            argv=[sys.executable, "-u", "-c", "import time; print('step=5750'); time.sleep(20)"],
            telemetry_interval_s=0.01,
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not future.done():
            paths = discover_attempts(tmp_path, name="fit")
            if paths:
                status = attempt_status(paths[0])
                if status.get("step") == 5750:
                    break
            time.sleep(0.02)
        else:
            pytest.fail("live step was not visible")
        assert status["execution"] == "running"
        assert "step=5750" in status["log_tail"]
        with pytest.raises(external_attempts.ExternalAttemptRefusal, match="incarnation"):
            external_attempts.attempt_abort(paths[0], attempt_id=status["attempt_id"],
                                            expected_incarnation="stale")
        external_attempts.attempt_abort(paths[0], attempt_id=status["attempt_id"],
                                        expected_incarnation=status["incarnation"])
        assert future.result(timeout=5)["status"] == "aborted"


def test_stream_has_no_4096_tick_ceiling(tmp_path, monkeypatch):
    class Lease:
        physical_ids = ["GPU-fake"]
        cuda_visible_devices = ""

        def release(self):
            pass

    class Allocator:
        def acquire(self, **kwargs):
            return Lease()

        def cancel_pending(self):
            pass

    def execute(*args, **kwargs):
        receipt, = discover_attempts(tmp_path, name="fit")
        status = attempt_status(receipt)
        assert status["execution"] == "running"
        assert receipt.with_suffix(".combined.log").is_file()
        path = receipt.with_suffix(".telemetry.jsonl")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if path.read_bytes().count(b"\n") >= 5001:
                status = attempt_status(receipt)
                assert status["live_telemetry"]["devices"]["GPU-fake"]["sm_pct"] == 96
                return 0, "", "", False
            time.sleep(0.05)
        pytest.fail("wrap telemetry stopped before tick 5001")

    monkeypatch.setattr(external_attempts, "run_argv", execute)
    row = external_attempts.wrap_command(
        name="fit", argv=["fake"], run_root=tmp_path, gpus="auto:1", profile="gpu-smoke",
        allocator_factory=lambda _: Allocator(), telemetry_interval_s=0.00001,
        gpu_sampler=lambda _: {"GPU-fake": {"sm_pct": 96}},
    )
    assert row["gpu_telemetry"]["poll_ticks"] >= 5001


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux process identity")
def test_unsettled_descendants_have_bounded_wait(tmp_path):
    import fcntl

    from looplab.engine.resources import PerDeviceGpuLease

    lease_file = tmp_path / "fake-device.lock"
    locked = lease_file.open("w+b")
    fcntl.flock(locked, fcntl.LOCK_EX)

    class Allocator:
        def acquire(self, **kwargs):
            return PerDeviceGpuLease([{"uuid": "GPU-fake"}], [locked], None)

        def cancel_pending(self):
            pass

    child_pid = tmp_path / "pid"
    script = (
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], "
        "start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
        "time.sleep(0.7)\n"
    )
    try:
        start = time.monotonic()
        row = external_attempts.wrap_command(
            name="detached", run_root=tmp_path, descendant_settle_timeout=0.1,
            gpus="auto:1", profile="gpu-smoke", allocator_factory=lambda _: Allocator(),
            gpu_sampler=False,
            argv=[sys.executable, "-c", script, str(child_pid)],
        )
        assert time.monotonic() - start < 8
        assert row["status"] == "outcome_unknown"
        assert row["descendants_settled"] is False
        assert row["lease_released"] is False
        with lease_file.open("r+b") as contender:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        if child_pid.is_file():
            try:
                os.kill(int(child_pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
        locked.close()
    receipt, = discover_attempts(tmp_path, name="detached")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if attempt_status(receipt)["lease_released"] is True:
            return
        time.sleep(0.05)
    pytest.fail("quarantined lease was not reconciled after the child exited")


@pytest.mark.parametrize(("status", "attached", "clean"), [
    ("succeeded", False, True),
    ("succeeded", True, False),
    ("noop", False, False),
    ("rejected", False, False),
    ("failed", False, False),
    ("timed_out", False, False),
])
def test_finish_result_marks_only_settled_clean_finalization(status, attached, clean):
    from looplab.harness import composite

    class API:
        def run_progress(self, run_id, generation):
            assert (run_id, generation) == ("run", "generation")
            return {"status": 200, "body": {"finish_pending_nodes": 0}}

        def request(self, method, path, body, key):
            assert (method, path, key) == ("POST", "/api/runs/run/commands", "done:finalize")
            assert body == {"type": "run_abort", "expected_generation": "generation",
                            "data": {"reason": "all comparisons recorded"}}
            return {"status": 200, "body": {"id": "command", "status": status, "event_seq": 10,
                                            "attached": attached}}

    result = composite.finish_run(API(), "run", "generation", key="done",
                                  reason="all comparisons recorded")

    assert result["steps"][-1]["status"] == status
    assert result["completed_clean"] is clean
    if clean:
        assert result["finalized_reason"] == "all comparisons recorded"
        assert result["message"] == "run finalized cleanly"
    else:
        assert "finalized_reason" not in result


def test_pending_finalize_is_never_presented_as_clean(monkeypatch):
    from looplab.harness import composite

    class API:
        def run_progress(self, run_id, generation):
            return {"status": 200, "body": {}}

    monkeypatch.setattr(composite, "_command", lambda *args, **kwargs: {
        "status": 200, "body": {"status": "accepted"},
    })
    result = composite.finish_run(API(), "run", "generation", key="pending")
    assert result["ok"] and result["completed_clean"] is False
    assert "finalized_reason" not in result
