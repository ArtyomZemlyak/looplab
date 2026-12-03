"""The real client start store must turn a busy cross-process lock into a receipt."""

import json
import multiprocessing

from looplab.events.eventstore import interprocess_lock
from looplab.harness import composite
from tests.test_harness_start_run import TASK, _api, _Server


def _hold_launch_lock(lock, ready, release):
    with interprocess_lock(lock, required=True, blocking=False):
        ready.set()
        if not release.wait(25):
            raise TimeoutError("test did not release the start lock")


def test_contended_start_returns_not_sent_and_exact_retry_launches_once(tmp_path):
    server = _Server()
    api = _api(server, tmp_path)
    # Seed the identity so the contended operation is the launch-body save.
    api.starts.save("run-id:contended-run", {"requested_run_id": "contended-run"})
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    holder = ctx.Process(target=_hold_launch_lock, args=(api.starts.directory / ".lock",
                                                        ready, release))
    holder.start()
    args = {"task": TASK, "key": "retry", "run_id": "contended-run", "wait_seconds": 0}
    try:
        assert ready.wait(15)
        result = composite.start_run(api, **args)
        assert not result["ok"]
        assert result["stopped_at"] == "save_request"
        step = result["steps"][-1]
        assert step["code"] == "start_request_lock_contended"
        assert step["outcome"] == "not_sent" and step["retryable"] is True
        assert server.starts == 0 and api.starts.saved("retry:start") is None
    finally:
        release.set()
        holder.join(10)
        if holder.is_alive():
            holder.terminate()
            holder.join(5)
    assert holder.exitcode == 0

    result = composite.start_run(api, **args)
    assert result["ok"], result
    preflights = [r.content for r in server.seen if r.url.path == "/api/start/preflight"]
    assert len(preflights) == 2 and preflights[0] == preflights[1]
    expected = json.loads(preflights[0]) | {"validation_token": "tok-1",
                                            "idempotency_key": "retry:start"}
    assert server.starts == 1
    assert api.starts.saved("retry:start") == expected
    assert json.loads(next(r.content for r in server.seen if r.url.path == "/api/start")) == expected
