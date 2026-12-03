"""Attempt-fenced decisions for a trainer waiting at a cooperative checkpoint."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Callable

from looplab.core.artifact_manifest import verify_file
from looplab.core.atomicio import atomic_write_text
from looplab.core.gate_contract import canonical_digest
from looplab.core.jsonutil import strict_json_loads
from looplab.events.eventstore import interprocess_lock


def decide_midrun(
    journal: Path, checkpoint: dict, request: dict, *, workspace: Path,
    verify_restore: Callable[[dict], bool] | None = None,
    old_tree_exited: Callable[[], bool] | None = None,
    engineering_fields: frozenset[str] = frozenset(),
    expected_ranks: int = 1,
    emergency_rule: Callable[[dict], bool] | None = None,
    prior_gpu_hours: float | None = None,
) -> dict:
    """Commit one verdict per barrier. The caller supplies trusted runtime evidence verifiers."""
    if not isinstance(checkpoint, dict) or not isinstance(request, dict):
        raise ValueError("midrun checkpoint and request must be objects")
    subject = {key: checkpoint.get(key) for key in ("attempt_id", "incarnation", "arm_id", "step")}
    if (any(not isinstance(subject[k], str) or not subject[k]
            for k in ("attempt_id", "incarnation", "arm_id"))
            or type(subject["step"]) is not int or subject["step"] < 0
            or any(type(request.get(key)) is not type(value) or request[key] != value
                   for key, value in subject.items())):
        raise ValueError("midrun checkpoint subject mismatch")
    verdict = request.get("verdict")
    if verdict not in ("continue", "emergency_abort", "switch_runtime"):
        raise ValueError("invalid midrun verdict")
    if checkpoint.get("version") != 1:
        raise ValueError("unsupported midrun checkpoint version")
    ranks = checkpoint.get("rank_metrics")
    if (type(expected_ranks) is not int or not 1 <= expected_ranks <= 65536 or not isinstance(ranks, dict)
            or set(ranks) != {str(rank) for rank in range(expected_ranks)}
            or any(not isinstance(metrics, dict) or not metrics for metrics in ranks.values())):
        raise ValueError("midrun checkpoint lacks complete rank metrics")
    if verdict != "emergency_abort":
        try:
            finite = all(type(value) in (float, int) and math.isfinite(value)
                         for metrics in ranks.values() for value in metrics.values())
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError("nonfinite rank metrics block continuation")
    key = canonical_digest(subject)
    evidence = canonical_digest({"checkpoint": checkpoint, "request": request},
                                allow_nan=verdict == "emergency_abort")
    journal.mkdir(parents=True, exist_ok=True)
    path = journal / f"{key}.json"
    with interprocess_lock(path.with_suffix(".lock"), required=True):
        if path.exists():
            saved = strict_json_loads(path.read_bytes())
            if (not isinstance(saved, dict) or saved.get("version") != 1
                    or saved.get("verdict") != verdict
                    or any(saved.get(field) != value for field, value in subject.items())):
                raise ValueError("invalid recorded midrun verdict")
            if saved.get("evidence_sha256") != evidence:
                raise ValueError("midrun verdict already recorded with different evidence")
            return saved
        row = {"version": 1, **subject, "verdict": verdict, "evidence_sha256": evidence}
        if verdict == "emergency_abort" and (
            emergency_rule is None or emergency_rule(ranks) is not True
        ):
            raise ValueError("emergency abort requires a predeclared failure rule")
        if verdict == "switch_runtime":
            fullstate = checkpoint.get("fullstate")
            changes = request.get("changes")
            restore = request.get("restore")
            if not isinstance(fullstate, dict) or not isinstance(fullstate.get("sha256"), str):
                raise ValueError("runtime switch requires verified fullstate")
            verify_file(workspace.resolve(strict=True), fullstate)
            if not isinstance(changes, dict) or not changes or changes.keys() - engineering_fields:
                raise ValueError("runtime switch contains non-engineering changes")
            if (not isinstance(restore, dict) or restore.get("cuda_visible_devices") != ""
                    or restore.get("status") != "passed"
                    or restore.get("fullstate_sha256") != fullstate["sha256"]
                    or restore.get("changes_sha256") != canonical_digest(changes)
                    or not isinstance(restore.get("argv_sha256"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", restore["argv_sha256"])
                    or any(restore.get(key) != value for key, value in subject.items())
                    or verify_restore is None or verify_restore(restore) is not True):
                raise ValueError("runtime switch requires a bound, verified CPU restore receipt")
            if old_tree_exited is None or old_tree_exited() is not True:
                raise ValueError("old attempt tree exit is unconfirmed")
            row.update(resume_step=subject["step"] + 1, fullstate=fullstate, changes=changes,
                       prior_gpu_hours=prior_gpu_hours, argv_sha256=restore["argv_sha256"])
        atomic_write_text(path, json.dumps(row, sort_keys=True))
        return row


def launch_continuation(journal: Path, verdict: dict, *, workspace: Path,
                        prepare_argv: Callable[[dict], list[str]], **wrap_options) -> dict:
    """Launch a recorded switch under a deterministic key with trainer-specific restore argv."""
    from looplab.harness.external_attempts import wrap_command

    if not isinstance(verdict, dict):
        raise ValueError("runtime switch verdict must be an object")
    subject = {key: verdict.get(key) for key in ("attempt_id", "incarnation", "arm_id", "step")}
    key = canonical_digest(subject)
    saved = strict_json_loads((journal / f"{key}.json").read_bytes())
    if not isinstance(saved, dict) or saved != verdict or saved.get("verdict") != "switch_runtime":
        raise ValueError("runtime switch verdict is not recorded")
    verify_file(workspace.resolve(strict=True), saved["fullstate"])
    argv = prepare_argv(saved)
    if canonical_digest(argv) != saved["argv_sha256"]:
        raise ValueError("continuation argv differs from the verified CPU restore receipt")
    return wrap_command(argv=argv, cwd=workspace, arm_id=saved["arm_id"],
                        idempotency_key=f"midrun:{key}", continuation=saved, **wrap_options)
