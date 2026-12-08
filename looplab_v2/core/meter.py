"""Deterministic, byte-bounded FreeHand status projection."""

from collections.abc import Mapping
from math import isfinite

from looplab_v2.protocol.dto import (
    AttemptState, AuthoritySnapshot, CardState, MeasurementValidity, ObligationState, ProblemState,
    StageState, canonical_json,
)

METER_BYTE_LIMIT = 2048
_FIELD_BYTES = 80
_ACTIVE_OBLIGATIONS = {
    ObligationState.PENDING, ObligationState.CLAIMED, ObligationState.RUNNING,
    ObligationState.RETRY_WAIT, ObligationState.NEEDS_BACKFILL,
}
_ACTIVE_ATTEMPTS = {AttemptState.STARTING, AttemptState.RUNNING, AttemptState.UNKNOWN}
_OCCUPIED_STAGES = {StageState.GRANTED, StageState.STARTING, StageState.RUNNING, StageState.EXITED, StageState.UNKNOWN}
_RESUMABLE_STAGES = {StageState.READY, StageState.FAILED, StageState.CRASHED, StageState.CANCELLED}
_VALID_MEASUREMENTS = {MeasurementValidity.VALID_OBSERVED, MeasurementValidity.VALID_PROTECTED}
_OPEN_PROBLEMS = {ProblemState.SUSPECTED, ProblemState.PROVEN, ProblemState.PARTIALLY_MITIGATED, ProblemState.REOPENED}
_PRIORITY = {"must": 0, "should": 1, "info": 2}


def _finite_number(value: object) -> bool:
    return type(value) is int or type(value) is float and isfinite(value)


def _best_measurement(attempts, experiments, contract, supplied):
    if contract is None:
        return None
    comparable = [
        (attempt, metric) for attempt in attempts
        if (experiment := experiments.get(attempt.experiment_id)) is not None
        and experiment.eval_contract == contract
        and attempt.measurement_validity in _VALID_MEASUREMENTS
        and attempt.state in {AttemptState.SUCCEEDED, AttemptState.REUSED}
        and _finite_number(metric := attempt.metrics.get(contract.endpoint))
    ]
    if not comparable:
        return None
    direction = 1 if contract.direction == "min" else -1
    best, metric = min(comparable, key=lambda row: (direction * row[1], row[0].attempt_id))
    control_id = experiments[best.experiment_id].control_exp_id
    delta = None
    if control_id is not None:
        controls = [(row, score) for row, score in comparable if row.experiment_id == control_id
                    and row.measurement_validity == best.measurement_validity]
        if controls:
            _, control_metric = min(controls, key=lambda row: (row[0].attempt_no, row[0].attempt_id))
            try:
                delta = metric - control_metric
            except OverflowError:
                pass  # The source values can be finite while their difference is unrepresentable.
    elif any(row.control_exp_id == best.experiment_id for row in experiments.values()):
        delta = 0
    result = {"id": best.attempt_id, "metric": metric, "tier": best.inferential_tier, "delta_vs_ctrl": delta}
    if isinstance(supplied, Mapping) and supplied.get("id") == best.attempt_id:
        result.update({key: supplied[key] for key in ("delta_vs_ctrl", "ci95") if key in supplied})
    return result


def _stage_progress(stages):
    latest = {}
    occupied = []
    for stage in stages:
        identity = (stage.attempt_id, stage.stage_id)
        if identity not in latest or stage.run_no > latest[identity].run_no:
            latest[identity] = stage
        if not stage.termination_confirmed and stage.state in _OCCUPIED_STAGES:
            occupied.append(stage)
    cached, restart = {}, {}
    for stage in latest.values():
        if stage.state in {StageState.SUCCEEDED, StageState.REUSED} and stage.output_manifest_ref:
            cached.setdefault(stage.attempt_id, []).append(stage.stage_id)
        if stage.state in _RESUMABLE_STAGES:
            restart.setdefault(stage.attempt_id, []).append(stage)
    resumable = []
    for attempt_id, candidates in sorted(restart.items()):
        completed = sorted(cached.get(attempt_id, ()))
        usable = [stage for stage in candidates if stage.checkpoint_ref or completed]
        if usable:
            stage = min(usable, key=lambda row: (row.state != StageState.READY, not row.checkpoint_ref, row.stage_id))
            resumable.append((attempt_id, completed, stage.stage_id, stage.checkpoint_ref))
    return occupied, resumable


def build_meter(snapshot: AuthoritySnapshot, study_id: str | None = None, *, scope_key: str = "default") -> dict:
    """Return a JSON object bounded when serialized with canonical_json."""
    study = next((row for row in sorted(snapshot.studies, key=lambda row: row.study_id)
                  if study_id is None or row.study_id == study_id), None)
    if study is None:
        return {"study": None, "overflow": {"fields": 0, "items": 0}}

    attempts = sorted((row for row in snapshot.attempts if row.study_id == study.study_id),
                      key=lambda row: row.attempt_id)
    attempts_by_id = {row.attempt_id: row for row in attempts}
    active = [row for row in attempts if row.state in _ACTIVE_ATTEMPTS]
    stages = [row for row in snapshot.stages if row.attempt_id in attempts_by_id]
    occupied, resumable = _stage_progress(stages)
    staged_attempts = {row.attempt_id for row in stages}
    slots = len(occupied) + sum(row.attempt_id not in staged_attempts for row in active)

    rev = next((row for row in snapshot.revisions
                if (row.study_id, row.protocol_rev) == (study.study_id, study.protocol_rev)), None)
    contracts = rev.eval_contracts if rev else ()
    experiments = {row.experiment_id: row for row in snapshot.experiments if row.study_id == study.study_id}
    observed_resources = snapshot.resource_meter
    observed_science = snapshot.science_meter
    best = _best_measurement(attempts, experiments, contracts[0] if contracts else None, observed_science.get("best"))

    local_problem_ids = {row.problem_id for row in snapshot.occurrences if row.study_id == study.study_id
                         and row.namespace_id == study.namespace_id}
    problems = sorted(row.problem_id for row in snapshot.problems if row.state in _OPEN_PROBLEMS
                      and row.namespace_id == study.namespace_id and row.problem_id in local_problem_ids)
    pending = sorted((row for row in snapshot.obligations
                      if row.study_id == study.study_id and row.state in _ACTIVE_OBLIGATIONS),
                     key=lambda row: (_PRIORITY[row.priority_class], row.obligation_id))
    cards = [row for row in snapshot.cards if row.study_id == study.study_id]
    preparing = sum(row.state == CardState.PREPARING for row in cards)
    prepared = sum(row.state == CardState.PREPARED for row in cards)
    prefetch = sum(row.kind == "prepare_card" for row in pending)
    overflow = {"fields": 0, "items": len(resumable) + len(problems) + len(pending)}

    def compact(value, limit=_FIELD_BYTES):
        if isinstance(value, str):
            prefix = value[:limit].encode("utf-8", errors="replace").decode("utf-8")
            if len(value) <= limit and len(canonical_json(prefix)) <= limit:
                return prefix
            overflow["fields"] += 1
            while len(canonical_json(prefix)) + len("…".encode("utf-8")) > limit:
                prefix = prefix[:-1]
            return prefix + "…"
        if value is None or type(value) is bool or _finite_number(value) and abs(value) <= 10**30:
            return value
        overflow["fields"] += 1
        return None

    def resource_number(key, fallback=None):
        value = observed_resources.get(key, fallback)
        return compact(value if _finite_number(value) or value is None else fallback)

    display_attempt = active[-1] if active else None
    if occupied:
        display_attempt = attempts_by_id[max(stage.attempt_id for stage in occupied)]
    mode = study.mode if display_attempt is None else f"{study.mode}:{display_attempt.isolation_attestation.contour}"
    resources = {
        "active_slots": slots, "active": compact(observed_resources.get("active", slots), 40),
        "free_slots": resource_number("free_slots"),
        "gpu_h_spent": resource_number("gpu_h_spent", sum(row.device_hours_spent for row in attempts)),
        "gpu_h_cap": resource_number("gpu_h_cap", rev.budget.device_hours_cap if rev else None),
        "usd_spent": resource_number("usd_spent", sum(row.usd_spent for row in attempts)),
        "usd_cap": resource_number("usd_cap", rev.budget.usd_cap if rev else None),
    }
    science = {"attempts": len(attempts), **{key: compact(observed_science.get(key), 48)
                                           for key in ("alpha_remaining", "alpha_waves_left", "lockbox")}}
    if best is not None:
        science["best"] = {"id": compact(best["id"]), "metric": compact(best["metric"]),
                           "tier": compact(best["tier"], 48), "delta_vs_ctrl": compact(best["delta_vs_ctrl"], 48)}
    result = {
        "study": compact(study.study_id), "domain": compact(study.domain_id), "state": compact(study.state, 32),
        "protocol_rev": compact(study.protocol_rev), "driver_term": compact(study.driver_term),
        "mode": compact(mode, 48), "guidance": compact(study.guidance_dial, 32),
        "resources": resources, "science": science, "resumable": [], "resumable_count": len(resumable),
        "guards": {
            "scope_key": compact(scope_key, 48), "open_problems": [],
            "kill_list_active": sum(row.active and row.guard_kind == "KILL_LIST_BAN" and
                                    (row.namespace_id, row.domain_id, row.scope_key) ==
                                    (study.namespace_id, study.domain_id, scope_key) for row in snapshot.guards),
            "blocking_gates": sum(row.blocks_transition is not None for row in pending),
        },
        "queue": {"prepared_cards": prepared, "preparing_cards": preparing,
                  "prefetch_depth": compact(rev.prefetch_depth) if rev else 0,
                  "prefetch_queued": prepared + preparing + prefetch, "pending_obligations": []},
        "overflow": overflow,
    }

    def fits():
        # Allow room for the overflow counters to grow as fields are omitted.
        return len(canonical_json(result)) <= METER_BYTE_LIMIT - 32

    def add_field(target, key, value):
        before = overflow["fields"]
        if key == "ci95" and isinstance(value, (tuple, list)) and len(value) == 2:
            target[key] = [compact(item, 32) for item in value]
        else:
            target[key] = compact(value)
        if not fits():
            del target[key]
            overflow["fields"] = before + 1

    def add_rows(target, rows, compact_row):
        for row in rows:
            before = overflow.copy()
            overflow["items"] -= 1
            target.append(compact_row(row))
            if not fits():
                target.pop()
                overflow.update(before)
                break

    def resume_row(row):
        attempt_id, cached, stage_id, checkpoint = row
        overflow["items"] += max(0, len(cached) - 8)
        item = {"attempt": compact(attempt_id), "stages_cached": [compact(stage, 24) for stage in cached[:8]],
                "next": compact(stage_id, 48)}
        if checkpoint:
            item["checkpoint_ref"] = compact(checkpoint)
        return item

    add_rows(result["resumable"], resumable[:1], resume_row)
    if "pool" in observed_resources:
        add_field(resources, "pool", observed_resources["pool"])
    if best and "ci95" in best:
        add_field(science["best"], "ci95", best["ci95"])
    if display_attempt or attempts:
        add_field(result, "provenance", (display_attempt or attempts[-1]).provenance_level.value.lower())
    add_field(result, "next_hint", "Wait for admitted work to settle." if slots else "Peek at the next obligation.")
    add_rows(result["resumable"], resumable[1:] if result["resumable"] else (), resume_row)
    add_rows(result["guards"]["open_problems"], problems, compact)
    add_rows(result["queue"]["pending_obligations"], pending, lambda row: {
        "id": compact(row.obligation_id), "kind": compact(row.kind), "class": row.priority_class,
    })
    return result


def meter_bytes(snapshot: AuthoritySnapshot, study_id: str | None = None, *, scope_key: str = "default") -> bytes:
    return canonical_json(build_meter(snapshot, study_id, scope_key=scope_key))
