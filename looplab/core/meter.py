"""Deterministic, byte-bounded FreeHand status projection."""

from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from math import isfinite
from typing import TypeGuard, TypeVar

from looplab.protocol.dto import (
    Attempt, AttemptState, AuthoritySnapshot, CardState, EvalContract, Experiment, MeasurementValidity, Obligation,
    ObligationState, ProblemState, ProtocolRevision, StageRun, StageState, Study, StudyState, canonical_json,
)

METER_BYTE_LIMIT = 2048
_FIELD_BYTES = 80
_ELLIPSIS = "…"
_ELLIPSIS_BYTES = len(_ELLIPSIS.encode("utf-8"))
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

_ResumeHint = tuple[str, list[str], str, str | None]
_Row = TypeVar("_Row")


def _finite_number(value: object) -> TypeGuard[int | float]:
    return type(value) is int or type(value) is float and isfinite(value)


def _best_measurement(
    attempts: list[Attempt], experiments: Mapping[str, Experiment], contract: EvalContract | None, supplied: object,
) -> dict[str, object] | None:
    """Find the best comparable outcome and its designated control delta."""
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
        controls = [
            (row, score) for row, score in comparable
            if row.experiment_id == control_id and row.measurement_validity == best.measurement_validity
        ]
        if controls:
            _, control_metric = max(controls, key=lambda row: (row[0].attempt_no, row[0].attempt_id))
            # Finite operands can still yield an unrepresentable difference.
            with suppress(OverflowError):
                delta = metric - control_metric
    elif any(row.control_exp_id == best.experiment_id for row in experiments.values()):
        delta = 0
    result: dict[str, object] = {
        "id": best.attempt_id, "metric": metric, "tier": best.inferential_tier, "delta_vs_ctrl": delta,
    }
    if isinstance(supplied, Mapping) and supplied.get("id") == best.attempt_id:
        result.update({key: supplied[key] for key in ("delta_vs_ctrl", "ci95") if key in supplied})
    return result


def _stage_progress(stages: Iterable[StageRun]) -> tuple[list[StageRun], list[_ResumeHint]]:
    """Track physical slot occupancy and the latest usable resume point per attempt."""
    latest: dict[tuple[str, str], StageRun] = {}
    occupied = []
    for stage in stages:
        identity = (stage.attempt_id, stage.stage_id)
        if identity not in latest or stage.run_no > latest[identity].run_no:
            latest[identity] = stage
        if not stage.termination_confirmed and stage.state in _OCCUPIED_STAGES:
            occupied.append(stage)
    cached: dict[str, list[str]] = {}
    restart: dict[str, list[StageRun]] = {}
    for stage in latest.values():
        if stage.state in {StageState.SUCCEEDED, StageState.REUSED} and stage.output_manifest_ref:
            cached.setdefault(stage.attempt_id, []).append(stage.stage_id)
        if stage.state in _RESUMABLE_STAGES:
            restart.setdefault(stage.attempt_id, []).append(stage)
    resumable = []
    for attempt_id, candidates in sorted(restart.items()):
        completed = sorted(cached.get(attempt_id, ()))
        usable = [
            stage for stage in candidates if stage.checkpoint_ref or completed
            or stage.external_checkpoint.get("latest")
        ]
        if usable:
            stage = min(usable, key=lambda row: (
                row.state != StageState.READY,
                not (row.checkpoint_ref or row.external_checkpoint.get("latest")), row.stage_id,
            ))
            checkpoint = (stage.external_checkpoint.get("ref")
                          if stage.external_checkpoint.get("latest") else stage.checkpoint_ref)
            resumable.append((attempt_id, completed, stage.stage_id, checkpoint))
    return occupied, resumable


def _execution_activity(
    snapshot: AuthoritySnapshot, attempts: list[Attempt],
) -> tuple[int, Attempt | None, list[_ResumeHint]]:
    """Count active slots and choose the attempt whose contour the meter displays."""
    attempts_by_id = {row.attempt_id: row for row in attempts}
    active = [row for row in attempts if row.state in _ACTIVE_ATTEMPTS]
    stages = [row for row in snapshot.stages if row.attempt_id in attempts_by_id]
    occupied, resumable = _stage_progress(stages)
    staged_attempts = {row.attempt_id for row in stages}
    slots = len(occupied) + sum(row.attempt_id not in staged_attempts for row in active)
    display_attempt = active[-1] if active else None
    if occupied:
        display_attempt = attempts_by_id[max(stage.attempt_id for stage in occupied)]
    return slots, display_attempt, resumable


class _MeterOutput:
    """Compact fields and tentatively add optional data within the serialized byte budget."""

    def __init__(self, omitted_items: int) -> None:
        self.result: dict[str, object] = {}
        self.overflow = {"fields": 0, "items": omitted_items}

    def compact(self, value: object, limit: int = _FIELD_BYTES) -> str | int | float | bool | None:
        if isinstance(value, str):
            prefix = value[:limit].encode("utf-8", errors="replace").decode("utf-8")
            if len(value) <= limit and len(canonical_json(prefix)) <= limit:
                return prefix
            self.overflow["fields"] += 1
            while len(canonical_json(prefix)) + _ELLIPSIS_BYTES > limit:
                prefix = prefix[:-1]
            return prefix + _ELLIPSIS
        if value is None or isinstance(value, bool) or _finite_number(value) and abs(value) <= 10**30:
            return value
        self.overflow["fields"] += 1
        return None

    def _fits(self) -> bool:
        # Reserve room for the overflow counters to grow as fields are omitted.
        return len(canonical_json(self.result)) <= METER_BYTE_LIMIT - 32

    def add_field(self, target: dict[str, object], key: str, value: object) -> None:
        before = self.overflow["fields"]
        if key == "ci95" and isinstance(value, (tuple, list)) and len(value) == 2:
            target[key] = [self.compact(item, 32) for item in value]
        else:
            target[key] = self.compact(value)
        if not self._fits():
            del target[key]
            self.overflow["fields"] = before + 1

    def add_rows(self, target: list[object], rows: Iterable[_Row], compact_row: Callable[[_Row], object]) -> None:
        for row in rows:
            before = self.overflow.copy()
            self.overflow["items"] -= 1
            target.append(compact_row(row))
            if not self._fits():
                target.pop()
                self.overflow.update(before)
                break

    def resume_row(self, row: _ResumeHint) -> dict[str, object]:
        attempt_id, cached, stage_id, checkpoint = row
        self.overflow["items"] += max(0, len(cached) - 8)
        item: dict[str, object] = {
            "attempt": self.compact(attempt_id),
            "stages_cached": [self.compact(stage, 24) for stage in cached[:8]],
            "next": self.compact(stage_id, 48),
        }
        if checkpoint:
            item["checkpoint_ref"] = self.compact(checkpoint)
        return item

    def obligation_row(self, row: Obligation) -> dict[str, object]:
        return {"id": self.compact(row.obligation_id), "kind": self.compact(row.kind), "class": row.priority_class}


def gpu_accounting(attempts: Iterable[Attempt]) -> dict[str, float]:
    """Separate completed useful work and failed work without guessing pending outcomes."""
    total = useful = failed = 0.0
    for row in attempts:
        hours = row.device_hours_spent
        if not _finite_number(hours) or hours < 0:
            continue
        total += hours
        if row.state in {AttemptState.SUCCEEDED, AttemptState.REUSED}:
            useful += hours
        elif row.state in {AttemptState.FAILED, AttemptState.CRASHED, AttemptState.CANCELLED}:
            failed += hours
    return {"gpu_hours": total, "useful_gpu_hours": useful, "failed_gpu_hours": failed}


def _resources(
    output: _MeterOutput, observed: Mapping[str, object], attempts: list[Attempt],
    revision: ProtocolRevision | None, slots: int,
) -> dict[str, object]:
    """Project resource observations with authority accounting as the fallback."""
    def number(key: str, fallback: float | None = None) -> str | int | float | bool | None:
        value = observed.get(key, fallback)
        return output.compact(value if _finite_number(value) or value is None else fallback)

    return {
        "active_slots": slots,
        "active": output.compact(observed.get("active", slots), 40),
        "free_slots": number("free_slots"),
        "gpu_h_spent": number("gpu_h_spent", sum(row.device_hours_spent for row in attempts)),
        "gpu_h_reserved": number("gpu_h_reserved", sum(
            max(0, row.estimated_device_hours - row.device_hours_spent) for row in attempts
            if row.pending_cost_invocations or row.state in _ACTIVE_ATTEMPTS | {
                AttemptState.QUEUED, AttemptState.READY, AttemptState.EXITED,
            }
        )),
        "gpu_h_cap": number("gpu_h_cap", revision.budget.device_hours_cap if revision else None),
        "usd_spent": number("usd_spent", sum(row.usd_spent for row in attempts)),
        "usd_cap": number("usd_cap", revision.budget.usd_cap if revision else None),
    }


def _queue(
    snapshot: AuthoritySnapshot, study: Study, revision: ProtocolRevision | None,
    pending: list[Obligation], output: _MeterOutput,
) -> dict[str, object]:
    """Summarize card preparation and its outstanding obligations."""
    cards = [row for row in snapshot.cards if row.study_id == study.study_id]
    cards = [row for row in cards if not row.plan.get("parked")]
    preparing = sum(row.state == CardState.PREPARING for row in cards)
    prepared = sum(row.state == CardState.PREPARED for row in cards)
    prefetch = sum(row.kind == "prepare_card" for row in pending)
    return {
        "prepared_cards": prepared,
        "preparing_cards": preparing,
        "prefetch_depth": output.compact(revision.prefetch_depth) if revision else 0,
        "prefetch_queued": prepared + preparing + prefetch,
    }


def _open_problems(snapshot: AuthoritySnapshot, study: Study) -> list[str]:
    """List unresolved problems with occurrences in the selected study."""
    local_ids = {
        row.problem_id for row in snapshot.occurrences
        if row.study_id == study.study_id and row.namespace_id == study.namespace_id
    }
    return sorted(
        row.problem_id for row in snapshot.problems
        if row.state in _OPEN_PROBLEMS and row.namespace_id == study.namespace_id and row.problem_id in local_ids
    )


def build_meter(
    snapshot: AuthoritySnapshot, study_id: str | None = None, *, scope_key: str = "default",
    reporting_debt: Mapping[str, object] | None = None,
    gate_summary: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Return a JSON object bounded when serialized with canonical_json."""
    if study_id is not None:
        study = next((row for row in snapshot.studies if row.study_id == study_id), None)
    elif snapshot.studies:
        active_states = {StageState.RUNNING, StageState.STARTING, StageState.GRANTED, StageState.READY}
        attempt_study = {row.attempt_id: row.study_id for row in snapshot.attempts}
        active_by_study: dict[str, int] = {}
        for st in snapshot.stages:
            if st.state in active_states:
                sid = attempt_study.get(st.attempt_id)
                if sid is not None:
                    active_by_study[sid] = active_by_study.get(sid, 0) + 1
        attempts_by_study: dict[str, int] = {}
        for att in snapshot.attempts:
            attempts_by_study[att.study_id] = attempts_by_study.get(att.study_id, 0) + 1
        study = max(
            enumerate(snapshot.studies),
            key=lambda pair: (
                active_by_study.get(pair[1].study_id, 0),
                1 if pair[1].state == StudyState.OPEN else 0,
                attempts_by_study.get(pair[1].study_id, 0),
                pair[0],
            ),
        )[1]
    else:
        study = None
    if study is None:
        return {"study": None, "overflow": {"fields": 0, "items": 0}}

    attempts = sorted(
        (row for row in snapshot.attempts if row.study_id == study.study_id), key=lambda row: row.attempt_id,
    )
    slots, display_attempt, resumable = _execution_activity(snapshot, attempts)
    revision = next((row for row in snapshot.revisions
                     if (row.study_id, row.protocol_rev) == (study.study_id, study.protocol_rev)), None)
    contracts = revision.eval_contracts if revision else ()
    experiments = {row.experiment_id: row for row in snapshot.experiments if row.study_id == study.study_id}
    best = None
    for contract in sorted(contracts, key=lambda row: row.inferential_tier != "EXPLORATORY"):
        best = _best_measurement(attempts, experiments, contract, snapshot.science_meter.get("best"))
        if best is not None:
            break

    problems = _open_problems(snapshot, study)
    pending = sorted(
        (row for row in snapshot.obligations if row.study_id == study.study_id and row.state in _ACTIVE_OBLIGATIONS),
        key=lambda row: (_PRIORITY[row.priority_class], row.obligation_id),
    )
    output = _MeterOutput(len(resumable) + len(problems) + len(pending))
    compact = output.compact
    mode = study.mode if display_attempt is None else f"{study.mode}:{display_attempt.isolation_attestation.contour}"
    resources = _resources(output, snapshot.resource_meter, attempts, revision, slots)
    science: dict[str, object] = {"attempts": len(attempts)}
    for key in ("alpha_remaining", "alpha_waves_left", "lockbox"):
        science[key] = compact(snapshot.science_meter.get(key), 48)
    best_summary: dict[str, object] = {}
    if best is not None:
        best_summary = {"id": compact(best["id"]), "metric": compact(best["metric"]),
                        "tier": compact(best["tier"], 48), "delta_vs_ctrl": compact(best["delta_vs_ctrl"], 48)}
        science["best"] = best_summary
    resume_rows: list[object] = []
    problem_rows: list[object] = []
    obligation_rows: list[object] = []
    result = output.result
    result.update({
        "study": compact(study.study_id), "domain": compact(study.domain_id), "state": compact(study.state, 32),
        "protocol_rev": compact(study.protocol_rev), "driver_term": compact(study.driver_term),
        "mode": compact(mode, 48), "guidance": compact(study.guidance_dial, 32),
        "resources": resources, "science": science, "resumable": resume_rows, "resumable_count": len(resumable),
        "guards": {
            "scope_key": compact(scope_key, 48), "open_problems": problem_rows,
            "kill_list_active": sum(row.active and row.guard_kind == "KILL_LIST_BAN" and
                                    (row.namespace_id, row.domain_id, row.scope_key) ==
                                    (study.namespace_id, study.domain_id, scope_key) for row in snapshot.guards),
            "blocking_gates": sum(row.blocks_transition is not None for row in pending),
        },
        "queue": {**_queue(snapshot, study, revision, pending, output), "pending_obligations": obligation_rows},
        "overflow": output.overflow,
    })
    accounting = gpu_accounting(attempts)
    accounting.pop("gpu_hours")
    for key, value in accounting.items():
        output.add_field(resources, key, value)
    output.add_rows(resume_rows, resumable[:1], output.resume_row)
    if display_attempt:
        if display_attempt.observed_process:
            output.add_field(resources, "observed_accelerators", display_attempt.observed_accelerator_count)
        output.add_field(resources, "active_attempt", display_attempt.attempt_id)
        active_stages = [
            row for row in snapshot.stages
            if row.attempt_id == display_attempt.attempt_id
            and not row.termination_confirmed
            and row.state in _OCCUPIED_STAGES
        ]
        active_stage = max(active_stages, key=lambda row: (row.run_no, row.stage_id)) if active_stages else None
        prog_stage = display_attempt.progress.get("stage_id")
        if active_stage is None or prog_stage in {None, active_stage.stage_id}:
            for key in ("step", "total_steps", "eta_s", "sec_per_step", "timeout_risk"):
                if key in display_attempt.progress:
                    output.add_field(resources, key, display_attempt.progress[key])
        if active_stage is not None:
            output.add_field(resources, "active_stage", active_stage.stage_id)
    att_by_id = {row.attempt_id: row for row in attempts}
    latest_occupied: dict[tuple[str, str], StageRun] = {}
    for st_item in snapshot.stages:
        if st_item.attempt_id in att_by_id and not st_item.termination_confirmed and st_item.state in _OCCUPIED_STAGES:
            st_key = (st_item.attempt_id, st_item.stage_id)
            if st_key not in latest_occupied or st_item.run_no > latest_occupied[st_key].run_no:
                latest_occupied[st_key] = st_item
    if latest_occupied:
        compact_runs: list[dict[str, object]] = []
        for st_row in sorted(latest_occupied.values(), key=lambda r: (r.attempt_id, r.stage_id))[:4]:
            att_obj = att_by_id.get(st_row.attempt_id)
            exp_obj = experiments.get(att_obj.experiment_id) if att_obj is not None else None
            arm_lbl = exp_obj.arm_name if exp_obj is not None else st_row.attempt_id
            run_entry: dict[str, object] = {
                "attempt": compact(st_row.attempt_id, 32),
                "arm": compact(arm_lbl, 24),
                "stage": compact(st_row.stage_id, 24),
            }
            if att_obj is not None and att_obj.progress.get("stage_id") in {None, st_row.stage_id}:
                for pk in ("step", "total_steps", "eta_s", "timeout_risk"):
                    if pk in att_obj.progress:
                        run_entry[pk] = compact(att_obj.progress[pk])
            compact_runs.append(run_entry)
        resources["active_runs"] = compact_runs
        if not output._fits():
            del resources["active_runs"]
            output.overflow["fields"] += 1
    if "pool" in snapshot.resource_meter:
        output.add_field(resources, "pool", snapshot.resource_meter["pool"])
    if best is not None and "ci95" in best:
        output.add_field(best_summary, "ci95", best["ci95"])
    if isinstance(gate_summary, Mapping) and gate_summary:
        compact_gate: dict[str, object] = {}
        for gk in (
            "gate_id", "attempt_id", "status",
            "layer_a_passed", "layer_a_total",
            "layer_b_passed", "layer_b_total",
        ):
            if gk in gate_summary and gate_summary[gk] is not None:
                compact_gate[gk] = compact(gate_summary[gk], 32)
        if compact_gate:
            science["gates"] = compact_gate
            if not output._fits():
                del science["gates"]
                output.overflow["fields"] += 1
    provenance_rank = {
        "UNMANAGED_ADOPTED": 0,
        "WRAPPED_OBSERVED": 1,
        "STAGED_VERIFIED": 2,
        "ISOLATED_ATTESTED": 3,
    }
    provenance_attempt = (
        display_attempt
        if display_attempt is not None and display_attempt.state in _ACTIVE_ATTEMPTS
        else max(attempts, key=lambda row: provenance_rank.get(row.provenance_level.value, 0), default=None)
    )
    if provenance_attempt is not None:
        output.add_field(result, "provenance", provenance_attempt.provenance_level.value.lower())
    compact_debt: dict[str, object] | None = None
    if isinstance(reporting_debt, Mapping) and reporting_debt:
        compact_debt = {
            str(k): compact(v, 32)
            for k, v in reporting_debt.items()
            if k in {"status", "report_stale", "open", "admitted", "settled", "age_h", "max_h"}
        }
        raw_tmap = reporting_debt.get("targets")
        if isinstance(raw_tmap, Mapping) and raw_tmap:
            compact_debt["targets"] = {
                compact(str(tk), 40): compact(str(tv), 16)
                for tk, tv in list(raw_tmap.items())[:6]
            }
    elif isinstance(snapshot.reporting_debt, Mapping) and snapshot.reporting_debt:
        rd_src = snapshot.reporting_debt
        rd_targets = rd_src.get("by_target") if isinstance(rd_src.get("by_target"), Mapping) else {}
        if rd_src.get("has_debt") or rd_src.get("report_stale") or rd_src.get("last_published_at_utc") is not None or rd_targets:
            compact_debt = {
                "status": compact(str(rd_src.get("status") or "FRESH"), 24),
                "report_stale": bool(rd_src.get("report_stale")),
                "open": int(rd_src.get("pending_obligations_count") or 0),
                "admitted": int(rd_src.get("pending_admitted_count") or 0),
                "settled": int(rd_src.get("pending_settled_count") or 0),
            }
            if _finite_number(rd_src.get("report_age_hours")):
                compact_debt["age_h"] = rd_src["report_age_hours"]
            if _finite_number(rd_src.get("max_silence_hours")):
                compact_debt["max_h"] = rd_src["max_silence_hours"]
            if rd_targets:
                compact_debt["targets"] = {
                    compact(str(tk), 40): compact(str(tv.get("status") or "FRESH"), 16)
                    for tk, tv in list(rd_targets.items())[:6]
                    if isinstance(tv, Mapping)
                }
    else:
        open_rep = [ob for ob in pending if ob.kind == "report_publication"]
        if open_rep:
            admitted_set: set[str] = set()
            settled_set: set[str] = set()
            stale_flag = False
            for ob in open_rep:
                ctx = ob.envelope.context
                admitted_set.update(str(x) for x in (ctx.get("admitted_attempt_ids") or ()) if str(x))
                settled_set.update(str(x) for x in (ctx.get("settled_attempt_ids") or ()) if str(x))
                if ctx.get("report_stale") is True:
                    stale_flag = True
            compact_debt = {
                "status": "REPORT_STALE" if stale_flag else "DEBT",
                "report_stale": stale_flag,
                "open": len(open_rep),
                "admitted": len(admitted_set),
                "settled": len(settled_set),
            }
    if compact_debt is not None:
        result["reporting_debt"] = compact_debt
        if not output._fits() and "targets" in compact_debt:
            trimmed = {k: v for k, v in compact_debt.items() if k != "targets"}
            result["reporting_debt"] = trimmed
        if not output._fits():
            del result["reporting_debt"]
            output.overflow["fields"] += 1
    if compact_debt is not None and compact_debt.get("report_stale"):
        next_hint = "REPORT_STALE: update report & run ll report record."
    elif compact_debt is not None and int(compact_debt.get("settled") or 0) > 0:
        next_hint = "Report debt: settled attempts pending publication."
    elif study.state in {StudyState.COMPLETED, StudyState.ABORTED}:
        next_hint = "Study is closed; inspect lineage."
    elif slots:
        next_hint = "Wait for admitted work to settle."
    else:
        next_hint = "Peek at the next obligation."
    output.add_field(result, "next_hint", next_hint)
    if resume_rows:
        output.add_rows(resume_rows, resumable[1:], output.resume_row)
    output.add_rows(problem_rows, problems, compact)
    output.add_rows(obligation_rows, pending, output.obligation_row)
    if revision and revision.experiment_strategy:
        output.add_field(science, "strategy", revision.experiment_strategy.get("mode", "freehand"))
    parked = sum(row.plan.get("parked", False) and row.state == AttemptState.READY for row in attempts)
    parked += sum(
        row.plan.get("parked", False) and row.state in {
            CardState.DRAFT, CardState.PREPARING, CardState.PREPARED, CardState.STALE,
        }
        for row in snapshot.cards if row.study_id == study.study_id
    )
    if parked:
        output.add_field(result["queue"], "parked", parked)
    if revision and revision.protocol_rev > 1:
        output.add_field(science, "reason", revision.reason)
    if revision and revision.runtime_gate:
        output.add_field(science, "fidelity", revision.runtime_gate["status"])
        output.add_field(science, "git_head_sha", revision.runtime_gate["git_head_sha"])
    if len(canonical_json(result)) > METER_BYTE_LIMIT:
        raise ValueError("Compact meter exceeded its serialization budget")
    return result


def meter_bytes(snapshot: AuthoritySnapshot, study_id: str | None = None, *, scope_key: str = "default") -> bytes:
    return canonical_json(build_meter(snapshot, study_id, scope_key=scope_key))
