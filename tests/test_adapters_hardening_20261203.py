"""Regressions for malformed stage inputs and adapter errors."""
import csv
import json
import os
import subprocess
import sys

import pytest
from pydantic import ValidationError

from looplab.adapters.mlebench_real import MLEBenchRealTask
from looplab.adapters.repo_task import RepoTask
from looplab.runtime.command_eval import validate_stages


def test_overflowing_json_stage_timeout_refuses_pipeline():
    stages = json.loads(
        '[{"name":"train","command":["python","train.py"],"timeout":1' + "0" * 400 + "}]"
    )
    cleaned, error = validate_stages(stages)
    assert cleaned is None
    assert "timeout" in error and "train" in error


def test_cyclic_scorer_symlink_has_validation_error(tmp_path):
    scorer = tmp_path / "score.py"
    try:
        scorer.symlink_to(scorer.name)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(ValidationError, match="host_scorer program .*cannot be resolved"):
        RepoTask(id="t", editable_path=str(repo),
                 eval={"host_scorer": {"command": [sys.executable, str(scorer)]}})


def test_mlebench_preview_keeps_header_when_csv_field_exceeds_parser_limit(tmp_path, monkeypatch):
    (tmp_path / "train.csv").write_text(
        "text,label\n" + "x" * (csv.field_size_limit() + 1) + ",y\n", encoding="utf-8")
    (tmp_path / "sample_submission.csv").write_text("id,label\n0,0\n", encoding="utf-8")
    monkeypatch.setattr(MLEBenchRealTask, "_public_dir", lambda self: tmp_path)
    task = MLEBenchRealTask.model_construct(competition="fixture")
    preview = task._schema_preview("sample_submission.csv")
    assert "text,label\n(preview unavailable)" in preview
    assert "id,label\n0,0" in preview


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFOs")
def test_scorer_receipt_refuses_fifo_without_waiting_for_a_writer(tmp_path):
    scorer = tmp_path / "score.py"
    os.mkfifo(scorer)
    proc = subprocess.run(
        [sys.executable, "-c",
         "import sys; from looplab.runtime.command_eval import host_scorer_receipt; "
         "receipt = host_scorer_receipt([sys.executable, sys.argv[1]], '.'); "
         "assert receipt['program_sha256'] is None",
         str(scorer)],
        check=True, capture_output=True, timeout=10,
    )
    assert not proc.stdout
