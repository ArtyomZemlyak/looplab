import threading

from looplab.harness.stage_dag import run_stage_dag


def test_ready_child_does_not_wait_for_unrelated_branch(tmp_path):
    child_started = threading.Event()
    stages = [
        {"id": "a", "argv": ["a"], "outputs": ["a"]},
        {"id": "b", "argv": ["b"], "outputs": ["b"]},
        {"id": "bootstrap", "argv": ["bootstrap"], "needs": ["a"], "outputs": ["bundle"]},
    ]

    def run(name, **kwargs):
        if name == "b":
            assert child_started.wait(5)
        if name == "bootstrap":
            assert kwargs["gpus"] == "auto:0"
            (tmp_path / "bundle").mkdir()
            (tmp_path / "bundle" / "result").write_text("ok")
            child_started.set()
        else:
            (tmp_path / name).write_text("ok")
        return {"status": "succeeded", "exit_code": 0}

    manifest = {"version": 1, "inputs": {"dataset_schema": "s", "dataset_cutoff": "c",
                                       "checkpoint": None}, "stages": stages}
    journal = tmp_path / "journal"
    first = run_stage_dag(manifest, tmp_path, journal, parallel=2, runner=run)
    assert first["bootstrap"]["artifacts"][0]["kind"] == "directory"
    assert all(row["status"] == "succeeded" for row in first.values())
    second = run_stage_dag(manifest, tmp_path, journal, runner=run)
    assert all(row["reused"] for row in second.values())


def test_ram_envelope_and_retry_only_failed_score(tmp_path):
    lock = threading.Lock()
    active = peak = 0
    calls = []
    failed = True
    pair = threading.Barrier(2)
    stages = [{"id": "fit", "argv": ["fit"], "outputs": ["fit"]}]
    stages.extend({"id": f"score{i}", "argv": ["score"], "needs": ["fit"],
                   "outputs": [f"score{i}"], "resources": {"ram_mb": 400}}
                  for i in range(10))

    def run(name, **kwargs):
        nonlocal active, peak
        with lock:
            calls.append(name)
            active += 1
            peak = max(peak, active)
        if name != "fit" and failed:
            pair.wait(timeout=5)
        with lock:
            active -= 1
        if failed and name == "score4":
            return {"status": "failed", "exit_code": 1}
        (tmp_path / name).write_text("ok")
        return {"status": "succeeded", "exit_code": 0}

    manifest = {"version": 1, "inputs": {"dataset_schema": "s", "dataset_cutoff": "c",
                                       "checkpoint": None}, "stages": stages,
                "resources": {"ram_mb": 1000}}
    journal = tmp_path / "journal"
    first = run_stage_dag(manifest, tmp_path, journal, runner=run)
    assert peak == 2 and first["score4"]["status"] == "failed"
    failed = False
    calls.clear()
    second = run_stage_dag(manifest, tmp_path, journal, runner=run)
    assert calls == ["score4"]
    assert second["score4"]["status"] == "succeeded"
