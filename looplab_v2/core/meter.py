"""Deterministic, byte-bounded FreeHand status projection."""

from collections.abc import Mapping, Sequence
from math import isfinite

from looplab_v2.protocol.dto import (
    AttemptState, AuthoritySnapshot, MeasurementValidity, ObligationState, ProblemState, StageState,
    canonical_json,
)

METER_BYTE_LIMIT = 2048
_FIELD_BYTES = 192
_ACTIVE_OBLIGATIONS = {
    ObligationState.PENDING, ObligationState.CLAIMED, ObligationState.RUNNING,
    ObligationState.RETRY_WAIT, ObligationState.NEEDS_BACKFILL,
}
_RESOURCE_KEYS = ("pool", "active", "free_slots", "gpu_h_spent", "gpu_h_cap", "usd_spent", "usd_cap")
_SCIENCE_KEYS = ("alpha_waves_left", "lockbox")
_BEST_KEYS = ("id", "metric", "delta_vs_ctrl", "ci95", "tier")


def build_meter(snapshot: AuthoritySnapshot, study_id: str | None = None) -> dict:
    """Return a JSON object bounded when serialized with canonical_json."""
    study = next((row for row in sorted(snapshot.studies, key=lambda row: row.study_id)
                  if study_id is None or row.study_id == study_id), None)
    if study is None:
        return {"study": None, "overflow": {"fields": 0, "items": 0}}
    attempts = sorted((row for row in snapshot.attempts if row.study_id == study.study_id),
                      key=lambda row: row.attempt_id)
    rev = next((row for row in snapshot.revisions
                if row.study_id == study.study_id and row.protocol_rev == study.protocol_rev), None)
    experiments = {row.experiment_id: row for row in snapshot.experiments if row.study_id == study.study_id}
    ranked = []
    baseline = rev.eval_contracts[0] if rev and rev.eval_contracts else None
    if baseline:
        for attempt in attempts:
            experiment = experiments.get(attempt.experiment_id)
            value = attempt.metrics.get(baseline.endpoint)
            if experiment is None or experiment.eval_contract != baseline or (
                attempt.measurement_validity not in {MeasurementValidity.VALID_OBSERVED, MeasurementValidity.VALID_PROTECTED}
            ) or attempt.state not in {AttemptState.SUCCEEDED, AttemptState.REUSED} or (
                type(value) not in (int, float) or not isfinite(value)
            ):
                continue
            ranked.append((value if baseline.direction == "min" else -value, attempt, value))
    best = None
    if ranked:
        _, attempt, value = min(ranked, key=lambda row: (row[0], row[1].attempt_id))
        best = {"id": attempt.attempt_id, "metric": value, "tier": attempt.inferential_tier}
    supplied_best = snapshot.science_meter.get("best")
    if best and isinstance(supplied_best, Mapping) and supplied_best.get("id") == best["id"]:
        best.update({key: supplied_best[key] for key in ("delta_vs_ctrl", "ci95") if key in supplied_best})
    resources = {
        "gpu_h_spent": sum(row.device_hours_spent for row in attempts),
        "usd_spent": sum(row.usd_spent for row in attempts),
        "gpu_h_cap": rev.budget.device_hours_cap if rev else None,
        "usd_cap": rev.budget.usd_cap if rev else None,
        **{key: snapshot.resource_meter[key] for key in _RESOURCE_KEYS if key in snapshot.resource_meter},
    }
    cached: dict[str, list[str]] = {}
    next_stage: dict[str, str] = {}
    attempt_ids = {row.attempt_id for row in attempts}
    for stage in snapshot.stages:
        if stage.attempt_id not in attempt_ids:
            continue
        if stage.state in {StageState.SUCCEEDED, StageState.REUSED} and stage.output_manifest_ref:
            cached.setdefault(stage.attempt_id, []).append(stage.stage_id)
        if stage.state == StageState.READY:
            next_stage[stage.attempt_id] = min(stage.stage_id, next_stage.get(stage.attempt_id, stage.stage_id))
    problems = sorted(row.problem_id for row in snapshot.problems if row.state in {
        ProblemState.SUSPECTED, ProblemState.PROVEN, ProblemState.PARTIALLY_MITIGATED, ProblemState.REOPENED,
    } and (study.study_id, row.problem_id) in {
        (item.study_id, item.problem_id) for item in snapshot.occurrences
    })
    pending = sorted((row for row in snapshot.obligations
                      if row.study_id == study.study_id and row.state in _ACTIVE_OBLIGATIONS),
                     key=lambda row: ({"must": 0, "should": 1, "info": 2}[row.priority_class], row.obligation_id))
    resumable = [
        {"attempt": attempt_id, "stages_cached": sorted(cached[attempt_id]), "next": next_stage[attempt_id]}
        for attempt_id in sorted(cached.keys() & next_stage.keys())
    ]
    open_rows = {
        "resumable": resumable,
        "problems": problems,
        "pending": [{"id": row.obligation_id, "kind": row.kind, "class": row.priority_class} for row in pending],
    }
    overflow = {"fields": 0, "items": sum(map(len, open_rows.values()))}

    def compact(value):
        if isinstance(value, str):
            data = value.encode("utf-8", errors="replace")
            if len(data) > _FIELD_BYTES:
                overflow["fields"] += 1
                return data[:_FIELD_BYTES - 3].decode("utf-8", errors="ignore") + "…"
            return data.decode("utf-8")
        if value is None or type(value) in (bool, float, int):
            if type(value) in (float, int) and (not isfinite(value) or abs(value) > 10**30):
                overflow["fields"] += 1
                return None
            return value
        if isinstance(value, Mapping):
            return {key: compact(item) for key, item in value.items()}
        if isinstance(value, Sequence):
            overflow["items"] += max(0, len(value) - 8)
            return [compact(item) for item in value[:8]]
        overflow["fields"] += 1
        return None

    result = {
        "study": compact(study.study_id), "domain": compact(study.domain_id), "state": study.state,
        "protocol_rev": compact(study.protocol_rev), "driver_term": compact(study.driver_term),
        "resources": {}, "science": {"attempts": len(attempts)}, "resumable": [],
        "guards": {"open_problems": [], "kill_list_active": sum(
            row.active and row.guard_kind == "KILL_LIST_BAN" and row.domain_id == study.domain_id
            and row.namespace_id == study.namespace_id for row in snapshot.guards
        ), "blocking_gates": sum(row.blocks_transition is not None for row in pending)},
        "queue": {"prepared_cards": sum(row.study_id == study.study_id and row.state == "PREPARED"
                                       for row in snapshot.cards), "pending_obligations": []},
        "overflow": overflow,
    }
    # The required identity fields can each contain long JSON escape sequences.
    while len(canonical_json(result)) > METER_BYTE_LIMIT:
        key = max(("study", "domain"), key=lambda item: len(canonical_json(result[item])))
        result[key] = result[key][:len(result[key]) // 2]
        overflow["fields"] += 1

    def add_field(target: dict, key: str, value: object) -> None:
        target[key] = compact(value)
        if len(canonical_json(result)) > METER_BYTE_LIMIT - 32:
            del target[key]
            overflow["fields"] += 1

    active = next((attempt for attempt in reversed(attempts)
                   if attempt.state in {AttemptState.STARTING, AttemptState.RUNNING, AttemptState.UNKNOWN}), None)
    mode = study.mode if not active else f"{study.mode}:{active.isolation_attestation.contour}"
    add_field(result, "mode", mode)
    add_field(result, "guidance", study.guidance_dial)
    if active or attempts:
        add_field(result, "provenance", (active or attempts[-1]).provenance_level.value.lower())
    for key in _RESOURCE_KEYS:
        if key in resources:
            add_field(result["resources"], key, resources[key])
    if best:
        add_field(result["science"], "best", {key: best[key] for key in _BEST_KEYS if key in best})
    for key in _SCIENCE_KEYS:
        if key in snapshot.science_meter:
            add_field(result["science"], key, snapshot.science_meter[key])
    hint = "Wait for admitted work to settle." if active else "Peek at the next obligation."
    add_field(result, "next_hint", hint)
    targets = {"resumable": result["resumable"], "problems": result["guards"]["open_problems"],
               "pending": result["queue"]["pending_obligations"]}
    for key, rows in open_rows.items():
        target = targets[key]
        for row in rows:
            before = overflow.copy()
            overflow["items"] -= 1
            target.append(compact(row))
            if len(canonical_json(result)) > METER_BYTE_LIMIT - 32:
                target.pop()
                overflow.update(before)
                break
    return result


def meter_bytes(snapshot: AuthoritySnapshot, study_id: str | None = None) -> bytes:
    return canonical_json(build_meter(snapshot, study_id))
