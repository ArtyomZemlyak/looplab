"""Read projections and authenticated controls for the three-screen UI."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from graphlib import CycleError, TopologicalSorter
from math import isfinite
from pathlib import Path
from string import hexdigits
import time
from typing import Protocol

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, Response

from looplab.adapters.delivery.outbox_publisher import (
    ApprovalSelection, PublicationJob, PublicationOutbox, PublicationStatus,
)
from looplab.clients import http_server
from looplab.core.meter import build_meter
from looplab.core.ports import BladeRegistry
from looplab.core.service import KernelService
from looplab.core.state_machine import TERMINAL_ATTEMPTS, TERMINAL_OBLIGATIONS, TERMINAL_STUDIES
from looplab.protocol import dto as d
from looplab.protocol.commands import AmendPayload, StatusCommand, SubmitAmend
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.web.approval_controls import decide, human_acceptance
from looplab.web.attempt_evidence import read_evidence
from looplab.web.static_ui import HTML

_SHELVES = ("Blocking Gates", "Advisory", "Parallel Background & Cron")
_ENFORCEMENT = {"off", "async", "advisory", "blocking"}
_APIS = {"/", "/overview", "/pipeline", "/approvals"}


class Director(Protocol):
    def view(self, access: d.AccessContext, study_id: str | None) -> Mapping: ...
    def set(self, access: d.AccessContext, study_id: str | None, blade_id: str, enforcement: str) -> object: ...


class RegistryDirector:
    """Adapt the built-in blade registry to the dashboard's active policy."""

    def __init__(self, service: KernelService, registry: BladeRegistry) -> None:
        self.service = service
        self.registry = registry

    def _policy(self, access: d.AccessContext, study_id: str | None) -> d.PolicySnapshot | None:
        snapshot = self.service.status(StatusCommand(study_id, "full"), access)
        if not snapshot.studies:
            return None
        if study_id is None and len(snapshot.studies) != 1:
            raise _refuse("Select a study to view its pipeline")
        study = snapshot.studies[0]
        for revision in snapshot.revisions:
            if (revision.study_id, revision.protocol_rev) == (study.study_id, study.protocol_rev):
                return d.PolicySnapshot(revision)
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The active protocol revision is unavailable")

    def view(self, access: d.AccessContext, study_id: str | None) -> Mapping:
        from looplab.blades.pipeline_view import pipeline_view

        policy = self._policy(access, study_id)
        if policy is None:
            return _empty_pipeline()
        return pipeline_view(self.registry, policy, namespace_id=access.namespace_id)

    def set(self, access: d.AccessContext, study_id: str | None, blade_id: str, enforcement: str) -> object:
        from looplab.blades.pipeline_view import set_enforcement

        policy = self._policy(access, study_id)
        if policy is None:
            raise _refuse("Select a study to configure its pipeline")
        if not policy.revision.blade_manifests:
            return set_enforcement(self.registry, policy, blade_id, enforcement, d.OwnerGrant(access))
        receipt = self.service.submit(SubmitAmend(
            policy.revision.study_id,
            AmendPayload("Director blade enforcement", blade_enforcement={blade_id: enforcement}),
            protocol_rev=policy.revision.protocol_rev,
        ), access)
        if error := receipt.error:
            raise ProtocolError(error.code, error.message, retryable=error.retryable)
        revision = receipt.response["protocol"]
        return {"blade_id": blade_id, "enforcement": enforcement, "protocol_rev": revision.protocol_rev}


def _empty_pipeline() -> dict:
    return {"shelves": [{"name": name, "blades": []} for name in _SHELVES]}


def _refuse(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.INVALID_REQUEST, message)


def _require_owner(access: d.AccessContext) -> None:
    if access.role != "owner":
        raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "An authenticated owner is required")


def _badges(row: d.Attempt) -> dict:
    return {"execution": row.execution_outcome or row.state, "measurement": row.measurement_validity,
            "implementation": row.implementation_assessment, "science": row.scientific_assessment,
            "tier": row.inferential_tier, "provenance": row.provenance_level}


def _input_artifacts(stages: tuple[d.StageRun, ...]) -> dict[str, set[str]]:
    artifacts: dict[str, set[str]] = defaultdict(set)
    for stage in stages:
        if stage.spec is None:
            continue
        for value in stage.spec.inputs.values():
            if isinstance(value, d.ArtifactRef):
                digest = value.sha256
            elif isinstance(value, Mapping):
                digest = value.get("sha256")
            elif isinstance(value, str):
                digest = value.removeprefix("artifact:").removeprefix("sha256:")
            else:
                continue
            if isinstance(digest, str) and len(digest) == 64 and all(char in hexdigits for char in digest):
                artifacts[stage.attempt_id].add(digest.lower())
    return artifacts


def graph_projection(snapshot: d.AuthoritySnapshot, meter: Mapping, *, collapse: bool = True) -> dict:
    """Pack dependency depths into bands of two, with up to three columns per cluster."""
    rows = {row.attempt_id: row for row in snapshot.attempts}
    experiments = {row.experiment_id: row for row in snapshot.experiments}
    studies = {row.study_id: row for row in snapshot.studies}
    from looplab.runtime.lineage import project_lineage

    lineage = project_lineage(snapshot)
    projected = {row["id"]: row for row in lineage["nodes"] if row["kind"] == "attempt"}
    parents = {identity: set() for identity in rows}
    for edge in lineage["edges"]:
        if (
            edge["type"] in {"derived_from", "stack", "compared_to"}
            and edge["from"] in rows
            and edge["to"] in rows
        ):
            parents[edge["to"]].add(edge["from"])
    inputs = _input_artifacts(snapshot.stages)
    sorter = TopologicalSorter({attempt_id: sorted(sources) for attempt_id, sources in parents.items()})
    depths, ancestry, grouped = {}, {}, {}
    # Frozen parents and controls are admitted before their children. Consume the graph
    # iteratively so a long chain does not depend on Python's recursion limit.
    try:
        sorter.prepare()
    except CycleError as error:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The attempt dependency graph contains a cycle") from error
    while ready := sorter.get_ready():
        for attempt_id in ready:
            dependencies = parents[attempt_id]
            depths[attempt_id] = 1 + max((depths[parent] for parent in dependencies), default=-1)
            row = rows[attempt_id]
            produced = {ref.sha256 for parent in dependencies for ref in rows[parent].artifact_refs}
            roots = (inputs.get(attempt_id, set()) - produced) | {
                ref for parent in dependencies for ref in ancestry[parent]
            }
            if row.attempt_kind == "adopted":
                roots.update(ref.sha256 for ref in row.artifact_refs)
            ancestors = tuple(sorted(roots))
            ancestry[attempt_id] = ancestors
            group = ("artifact", ancestors) if ancestors else ("scope", row.study_id, getattr(
                experiments.get(row.experiment_id), "scope_key", "default",
            ))
            key = (depths[attempt_id] // 2, group)
            grouped.setdefault(key, []).append(row)
        sorter.done(*ready)
    bands = defaultdict(list)
    best = (meter.get("science", {}).get("best") or {}).get("id")
    champion = {best} if best in rows else set()
    pending = list(champion)
    while pending:
        for parent in parents[pending.pop()] - champion:
            champion.add(parent)
            pending.append(parent)
    running_stage_by_attempt: dict[str, str] = {}
    for st in snapshot.stages:
        if st.state in {d.StageState.RUNNING, d.StageState.STARTING}:
            running_stage_by_attempt[st.attempt_id] = st.stage_id
    for (band, group), members in grouped.items():
        finished = all(row.state in TERMINAL_ATTEMPTS and row.study_id in studies
                       and studies[row.study_id].state in TERMINAL_STUDIES for row in members)
        key = d.content_digest((band, group))
        label = ("Artifacts " + ", ".join(ref[:10] for ref in group[1][:3])) if group[0] == "artifact" else group[-1]
        bands[band].append({
            "id": key, "label": label, "columns": 3,
            "artifact_refs": group[1] if group[0] == "artifact" else [],
            "study_ids": sorted({row.study_id for row in members}),
            "collapsed": collapse and finished and len(members) >= 3
            and not any(member.attempt_id in champion for member in members),
            "attempts": [{"id": row.attempt_id, "study_id": row.study_id, "badges": _badges(row),
                          "plan_status": projected[row.attempt_id]["plan_status"],
                          "plan": row.plan, "runtime_gate": row.runtime_gate,
                          "git_head_sha": row.git_provenance.get("git_head_sha"),
                          "eval_contract_id": projected[row.attempt_id].get("eval_contract_id"),
                          "launch_overrides": row.launch_overrides,
                          "progress": dict(row.progress) if row.progress else {},
                          "active_stage": running_stage_by_attempt.get(row.attempt_id),
                          "is_anchor": projected.get(row.attempt_id, {}).get("is_anchor", False),
                          "role": projected.get(row.attempt_id, {}).get("role", "standalone"),
                          "arm": experiments[row.experiment_id].arm_name if row.experiment_id in experiments
                          else row.experiment_id} for row in members],
        })
    return {
        "bands": [{"depth": band, "groups": groups} for band, groups in sorted(bands.items())],
        "strategy_summary": lineage["strategy_summary"],
        "strategy_summaries": lineage["strategy_summaries"],
        "edges": [{"from": parent, "to": target} for target, sources in parents.items() for parent in sorted(sources)],
    }


def mount_json_projections(
    app: FastAPI,
    service: KernelService,
    *,
    director: Director | None = None,
    publications: PublicationOutbox | None = None,
    attempt_detail: Callable[[d.Attempt, d.AccessContext], Mapping] | None = None,
    approve_obligation: Callable[[d.Obligation, d.AccessContext, Mapping], object] | None = None,
    run_blade: Callable[[d.AccessContext, str, str, str, d.JSONMap], object] | None = None,
) -> None:
    """Mount JSON projection and pipeline routes idempotently on headless or UI FastAPI apps."""
    if getattr(app.state, "_looplab_json_projections_mounted", False):
        return
    app.state._looplab_json_projections_mounted = True
    service._accept.setdefault(d.AcceptanceMode.HUMAN_APPROVAL, human_acceptance)
    if director is None and callable(getattr(service.blades, "active", None)):
        director = RegistryDirector(service, service.blades)
    _mount_overview(app, service, attempt_detail)
    _mount_pipeline(app, service, director)
    if run_blade is not None:
        @app.post("/api/blades/{blade_id:path}/run", include_in_schema=False)
        async def trigger_blade(request: Request, blade_id: str) -> Response:
            actor = _access(request)
            _require_owner(actor)
            arguments = await http_server.read_arguments(request)
            study, action = arguments.get("study_id"), arguments.get("action_id")
            inputs = arguments.get("inputs", {})
            if (
                set(arguments) - {"study_id", "action_id", "inputs"}
                or not isinstance(study, str)
                or not study
                or not isinstance(action, str)
                or not isinstance(inputs, Mapping)
            ):
                raise _refuse("Provide the study, action ID, and optional input object")
            deliveries = await run_in_threadpool(run_blade, actor, study, blade_id, action, inputs)
            return http_server.json_response({"deliveries": deliveries})
    _mount_approval_inbox(app, service, publications)
    _mount_approval_actions(app, service, publications, approve_obligation)
    _mount_knowledge(app, service)


def create_app(
    service: KernelService, *, auth: http_server.HeaderAuth | None = None, director: Director | None = None,
    publications: PublicationOutbox | None = None,
    attempt_detail: Callable[[d.Attempt, d.AccessContext], Mapping] | None = None,
    approve_obligation: Callable[[d.Obligation, d.AccessContext, Mapping], object] | None = None,
    run_blade: Callable[[d.AccessContext, str, str, str, d.JSONMap], object] | None = None,
) -> FastAPI:
    """Compose the authenticated dashboard and the protocol command routes."""
    app = http_server.create_app(service, auth=auth)
    _mount_screens(app)
    mount_json_projections(
        app,
        service,
        director=director,
        publications=publications,
        attempt_detail=attempt_detail,
        approve_obligation=approve_obligation,
        run_blade=run_blade,
    )
    return app


def _access(request: Request) -> d.AccessContext:
    return request.app.state.auth(request)


def _snapshot(service: KernelService, actor: d.AccessContext, study: str | None = None) -> d.AuthoritySnapshot:
    return service.status(StatusCommand(study, "full"), actor)


def _mount_screens(app: FastAPI) -> None:
    """Serve the dashboard shell at each screen URL."""

    def _index(request: Request) -> Response:
        return HTMLResponse(HTML, headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            ),
        })

    for path in sorted(_APIS):
        app.add_api_route(path, _index, methods=["GET"], include_in_schema=False)


def _cluster_active_slots(snapshot: d.AuthoritySnapshot) -> int:
    open_studies = {row.study_id for row in snapshot.studies if row.state == d.StudyState.OPEN}
    open_attempts = {row.attempt_id for row in snapshot.attempts if row.study_id in open_studies}
    active_states = {
        d.StageState.RUNNING, d.StageState.STARTING, d.StageState.GRANTED, d.StageState.READY,
    }
    return sum(
        1 for st in snapshot.stages
        if st.attempt_id in open_attempts and st.state in active_states
    )


def _is_finite_num(value: object) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def _build_leaderboard(snapshot: d.AuthoritySnapshot, study_id: str | None) -> list[dict[str, object]]:
    if not study_id:
        return []
    study = next((row for row in snapshot.studies if row.study_id == study_id), None)
    if study is None:
        return []
    revision = next(
        (row for row in snapshot.revisions if (row.study_id, row.protocol_rev) == (study.study_id, study.protocol_rev)),
        None,
    )
    contracts = list(revision.eval_contracts) if revision is not None else []
    exps = {row.experiment_id: row for row in snapshot.experiments if row.study_id == study_id}
    for exp in exps.values():
        if not any(c.eval_contract_id == exp.eval_contract.eval_contract_id for c in contracts):
            contracts.append(exp.eval_contract)
    attempts = [row for row in snapshot.attempts if row.study_id == study_id and row.state != d.AttemptState.SUPERSEDED]
    stages_by_attempt: dict[str, list[d.StageRun]] = defaultdict(list)
    for st in snapshot.stages:
        stages_by_attempt[st.attempt_id].append(st)
    valid_vals = {d.MeasurementValidity.VALID_OBSERVED, d.MeasurementValidity.VALID_PROTECTED}
    success_states = {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED}
    stage_success = {d.StageState.SUCCEEDED, d.StageState.REUSED}
    anchor_id = revision.experiment_strategy.get("anchor_attempt_id") if revision is not None else None
    control_exp_ids = {exp.control_exp_id for exp in exps.values() if exp.control_exp_id}

    def _measure_for_contract(att: d.Attempt, contract: d.EvalContract) -> tuple[dict[str, object], str, str] | None:
        cid = contract.eval_contract_id
        ref = f"contract:{cid}"
        direct = [
            st for st in stages_by_attempt.get(att.attempt_id, ())
            if st.role == "score" and st.state in stage_success and st.spec is not None
            and st.spec.evaluator_ref == ref and st.metrics
        ]
        if direct:
            chosen = max(direct, key=lambda s: (s.run_no, s.stage_id))
            return dict(chosen.metrics), d.MeasurementValidity.VALID_OBSERVED.value, att.scientific_assessment.value
        children = [
            row for row in attempts
            if row.attempt_kind == "eval" and row.parent_attempt_id == att.attempt_id
            and row.state in success_states and row.measurement_validity in valid_vals
            and row.experiment_id in exps
            and exps[row.experiment_id].eval_contract.eval_contract_id == cid
        ]
        if children:
            best_child = max(children, key=lambda r: (r.attempt_no, r.attempt_id))
            sci = (
                best_child.scientific_assessment.value
                if best_child.scientific_assessment != d.ScientificAssessment.PENDING
                else att.scientific_assessment.value
            )
            return dict(best_child.metrics), best_child.measurement_validity.value, sci
        exp = exps.get(att.experiment_id)
        if exp is not None and exp.eval_contract.eval_contract_id == cid:
            return dict(att.metrics), att.measurement_validity.value, att.scientific_assessment.value
        return None

    primary_attempts = [row for row in attempts if row.attempt_kind != "eval"]
    # Index latest control measurement per (control_exp_id, contract_id).
    ctrl_values: dict[tuple[str, str], float | int] = {}
    for cid_exp in control_exp_ids:
        ctrl_atts = [r for r in primary_attempts if r.experiment_id == cid_exp and r.state in success_states]
        if not ctrl_atts:
            continue
        latest_ctrl = max(ctrl_atts, key=lambda r: (r.attempt_no, r.attempt_id))
        for contract in contracts:
            measured = _measure_for_contract(latest_ctrl, contract)
            if measured is not None:
                val = measured[0].get(contract.endpoint)
                if _is_finite_num(val):
                    ctrl_values[(cid_exp, contract.eval_contract_id)] = val

    rows: list[dict[str, object]] = []
    for att in primary_attempts:
        exp = exps.get(att.experiment_id)
        if exp is None:
            continue
        is_anchor = bool(
            att.attempt_id == anchor_id
            or att.plan.get("is_anchor") is True
            or att.experiment_id in control_exp_ids
        )
        for contract in contracts:
            measured = _measure_for_contract(att, contract)
            if measured is None:
                continue
            metrics_map, validity, sci = measured
            raw_val = metrics_map.get(contract.endpoint)
            val = raw_val if _is_finite_num(raw_val) else None
            delta = None
            if val is not None and exp.control_exp_id:
                ctrl_val = ctrl_values.get((exp.control_exp_id, contract.eval_contract_id))
                if ctrl_val is not None:
                    diff = val - ctrl_val
                    if _is_finite_num(diff):
                        delta = -diff if contract.direction == "min" else diff
            rows.append({
                "attempt_id": att.attempt_id,
                "arm": exp.arm_name,
                "wave_id": exp.wave_id,
                "is_anchor": is_anchor,
                "eval_contract_id": contract.eval_contract_id,
                "endpoint": contract.endpoint,
                "direction": contract.direction,
                "value": val,
                "delta_vs_ctrl": delta,
                "measurement_validity": validity,
                "scientific_assessment": sci,
                "metrics": {k: v for k, v in metrics_map.items() if _is_finite_num(v)},
            })

    def _sort_key(row: dict[str, object]) -> tuple[object, ...]:
        valid_rank = 0 if row["measurement_validity"] in {"VALID_OBSERVED", "VALID_PROTECTED"} else 1
        val = row["value"]
        score_rank = (
            (val if row["direction"] == "min" else -val)
            if _is_finite_num(val) else float("inf")
        )
        return (0 if row["is_anchor"] else 1, valid_rank, str(row["eval_contract_id"]), score_rank, str(row["attempt_id"]))

    rows.sort(key=_sort_key)
    return rows


def _format_resource_summary(stage: d.StageRun) -> str:
    if stage.spec is None:
        return "—"
    res = stage.spec.resources
    cpu = res.cpu_cores
    accel = res.accelerator_count
    vendor = res.accelerator_vendor or "accel"
    if accel > 0:
        base = f"{accel}×{vendor} · {cpu} CPU"
    else:
        base = f"0 accel · {cpu} CPU"
    if stage.reserved_resource_ids:
        accel_ids = [rid for rid in stage.reserved_resource_ids if not rid.startswith(("cpu:", "ram:"))]
        if accel_ids:
            base += f" [{', '.join(accel_ids)}]"
    return base


def _build_stage_views(
    service: KernelService, stages: list[d.StageRun], telemetry_map: Mapping[str, object],
) -> tuple[list[d.StageRun], list[dict[str, object]]]:
    specs = tuple(st.spec for st in stages if st.spec is not None)
    order_index: dict[str, int] = {}
    levels: dict[str, int] = {}
    if specs:
        try:
            topo = service._rules.state_machine.stage_order(specs)
            order_index = {sid: idx for idx, sid in enumerate(topo)}
            spec_by_id = {sp.stage_id: sp for sp in specs}
            for sid in topo:
                sp = spec_by_id.get(sid)
                levels[sid] = (
                    0 if sp is None or not sp.needs
                    else 1 + max((levels.get(n, 0) for n in sp.needs), default=0)
                )
        except Exception:  # noqa: BLE001
            pass
    ordered = sorted(
        stages,
        key=lambda st: (order_index.get(st.stage_id, len(order_index) + 1), st.stage_id, st.run_no),
    )
    views: list[dict[str, object]] = []
    for st in ordered:
        duration_s: float | None = None
        if st.started_at_utc is not None and st.finished_at_utc is not None:
            duration_s = round(max(0.0, (st.finished_at_utc - st.started_at_utc).total_seconds()), 2)
        elif st.stage_id in telemetry_map and telemetry_map[st.stage_id] is not None:
            elapsed = getattr(telemetry_map[st.stage_id], "elapsed_s", None)
            if _is_finite_num(elapsed):
                duration_s = round(float(elapsed), 2)
        ext = st.external_checkpoint if isinstance(st.external_checkpoint, Mapping) else {}
        err = ext.get("preparation_error") or ext.get("settlement_error")
        is_timed_out = bool(ext.get("timed_out"))
        log_tail: str | None = None
        logs_cmd: str | None = None
        if st.state in {d.StageState.FAILED, d.StageState.CRASHED}:
            logs_cmd = f"ll logs {st.attempt_id} --stage {st.stage_id}"
            read_tail = getattr(service.compute, "read_log_tail", None)
            if callable(read_tail):
                with suppress(Exception):
                    log_tail = read_tail(st.invocation_key, max_bytes=4096, max_lines=20)
        view_entry: dict[str, object] = {
            "stage_id": st.stage_id,
            "role": st.role,
            "state": st.state.value,
            "display_state": "TIMED_OUT" if is_timed_out else st.state.value,
            "timed_out": is_timed_out,
            "needs": list(st.spec.needs) if st.spec is not None else [],
            "level": levels.get(st.stage_id, 0),
            "duration_s": duration_s,
            "resource_summary": _format_resource_summary(st),
            "exit_code": st.exit_code,
            "evaluator_ref": st.spec.evaluator_ref if st.spec is not None else None,
            "error": str(err) if err else None,
        }
        if logs_cmd:
            view_entry["logs_cmd"] = logs_cmd
        if log_tail:
            view_entry["log_tail"] = log_tail
        views.append(view_entry)
    return ordered, views


def _resolve_stage_log_file(app: FastAPI, service: KernelService, invocation_key: str) -> Path | None:
    custody = getattr(service.compute, "_custody", None)
    proc_dir: Path | None = getattr(custody, "path", None)
    if proc_dir is None:
        raw_sdir = getattr(app.state, "state_dir", None)
        if raw_sdir:
            proc_dir = Path(str(raw_sdir)) / "processes"
    if proc_dir is None or not Path(proc_dir).is_dir():
        return None
    candidate = Path(proc_dir) / (d.content_digest(invocation_key) + ".log")
    if candidate.is_symlink() or not candidate.is_file():
        return None
    return candidate


def _build_active_runs(
    app: FastAPI, service: KernelService, snapshot: d.AuthoritySnapshot,
) -> list[dict[str, object]]:
    attempts_by_id = {row.attempt_id: row for row in snapshot.attempts}
    exps_by_id = {row.experiment_id: row for row in snapshot.experiments}
    active_states = {d.StageState.RUNNING, d.StageState.STARTING, d.StageState.GRANTED}
    rows: list[dict[str, object]] = []
    now_ts = time.time()
    for st in snapshot.stages:
        if st.state not in active_states or st.termination_confirmed:
            continue
        att = attempts_by_id.get(st.attempt_id)
        if att is None:
            continue
        exp = exps_by_id.get(att.experiment_id)
        arm_name = exp.arm_name if exp is not None else att.attempt_id
        raw_prog = dict(att.progress) if isinstance(att.progress, Mapping) else {}
        prog_matches = raw_prog.get("stage_id") in {None, st.stage_id}
        prog = raw_prog if prog_matches else {}
        log_file = _resolve_stage_log_file(app, service, st.invocation_key)
        log_age_s: float | None = None
        if log_file is not None:
            try:
                log_age_s = round(max(0.0, now_ts - float(log_file.stat().st_mtime)), 1)
            except OSError:
                log_age_s = None
        if log_age_s is None and _is_finite_num(prog.get("last_log_age_s")):
            log_age_s = float(prog["last_log_age_s"])
        elapsed_s: float | None = None
        if st.started_at_utc is not None:
            from datetime import datetime, timezone

            elapsed_s = round(max(0.0, (datetime.now(timezone.utc) - st.started_at_utc).total_seconds()), 1)
        rows.append({
            "study_id": att.study_id,
            "attempt_id": att.attempt_id,
            "arm": arm_name,
            "stage_id": st.stage_id,
            "invocation_key": st.invocation_key,
            "role": st.role,
            "state": st.state.value,
            "resource_summary": _format_resource_summary(st),
            "step": prog.get("step"),
            "total_steps": prog.get("total_steps"),
            "loss": prog.get("loss"),
            "sec_per_step": prog.get("sec_per_step"),
            "eta_s": prog.get("eta_s"),
            "timeout_risk": bool(prog.get("timeout_risk")),
            "elapsed_s": elapsed_s,
            "last_log_age_s": log_age_s,
        })
    rows.sort(key=lambda r: (0 if r["state"] == "RUNNING" else 1, str(r["study_id"]), str(r["arm"])))
    return rows


def _mount_overview(
    app: FastAPI, service: KernelService,
    attempt_detail: Callable[[d.Attempt, d.AccessContext], Mapping] | None,
) -> None:
    """Register the study overview and attempt inspector."""
    from looplab.runtime.compare import compare_attempts

    @app.get("/api/overview", include_in_schema=False)
    def overview(request: Request, study_id: str | None = None, collapse: bool = True,
                 scope: str = "default") -> Response:
        from looplab.core.policy import compact_reporting_debt_for_meter

        actor = _access(request)
        full = _snapshot(service, actor, study_id)
        compact_debt = compact_reporting_debt_for_meter(full.reporting_debt)
        meter = build_meter(full, study_id, scope_key=scope, reporting_debt=compact_debt)
        if study_id is None:
            cluster_slots = _cluster_active_slots(full)
        else:
            count_fn = getattr(service.authority, "count_active_stages", None)
            if callable(count_fn):
                cluster_slots = int(count_fn(actor.namespace_id))
            else:
                cluster_slots = _cluster_active_slots(_snapshot(service, actor, None))
        selected_study = study_id or (meter.get("study") if isinstance(meter.get("study"), str) else None)
        comparison_matrix: dict[str, object] | None = None
        if selected_study:
            try:
                comp = compare_attempts(full, default_study_id=selected_study)
                if comp.get("rows") and comp.get("metrics"):
                    comparison_matrix = comp
            except Exception:  # noqa: BLE001
                comparison_matrix = None
        return http_server.json_response({
            "meter": meter,
            "cluster_active_slots": cluster_slots,
            "studies": full.studies,
            "active_runs": _build_active_runs(app, service, full),
            "leaderboard": _build_leaderboard(full, selected_study),
            "comparison_matrix": comparison_matrix,
            "graph": graph_projection(full, meter, collapse=collapse),
            "reporting_debt": full.reporting_debt,
            "cursor": full.cursor,
        })

    @app.get("/api/compare", include_in_schema=False)
    def compare_route(
        request: Request,
        study_id: str | None = None,
        vs: str | None = None,
        attempts: str | None = None,
        metrics: str | None = None,
    ) -> Response:
        actor = _access(request)
        full = _snapshot(service, actor, None if vs and ":" in vs else study_id)
        if vs and ":" in vs and study_id:
            # Ensure cross-study anchor and target study are both present via full namespace snapshot
            full = _snapshot(service, actor, None)
        target_list = [tok.strip() for tok in (attempts or "").split(",") if tok.strip()]
        metric_list = [tok.strip() for tok in (metrics or "").split(",") if tok.strip()] or None
        result = compare_attempts(
            full, target_list, anchor_ref=vs, default_study_id=study_id, metrics=metric_list,
        )
        return http_server.json_response(result)

    @app.get("/api/runs", include_in_schema=False)
    def runs_route(
        request: Request,
        study_id: str | None = None,
        active: bool = False,
        failed: bool = False,
        all: bool = False,
        limit: int = 25,
        stages: bool = False,
    ) -> Response:
        from looplab.runtime.runs_view import build_runs_payload, collect_service_gpu_devices

        actor = _access(request)
        full = _snapshot(service, actor, study_id)
        devs = collect_service_gpu_devices(service)
        ext_pubs = service._external_publications(actor.namespace_id, study_id)
        payload = build_runs_payload(
            full,
            telemetry_devices=devs,
            study_id=study_id,
            active_only=bool(active),
            failed_only=bool(failed),
            show_all=bool(all),
            limit=max(1, min(500, int(limit))),
            include_stages=bool(stages),
            now_utc=service._authority_now(),
            reporting_config=getattr(service, "_reporting_config", None),
            external_publications=ext_pubs,
        )
        return http_server.json_response(payload)

    @app.get("/api/leaderboard", include_in_schema=False)
    def leaderboard_route(
        request: Request,
        study_id: str | None = None,
        anchor: str | None = None,
        vs: str | None = None,
        sort_by: str | None = None,
        direction: str | None = None,
        gate: str | None = None,
        include_partial_valid: bool = False,
        limit: int = 30,
    ) -> Response:
        from contextlib import suppress
        from looplab.runtime.compare import build_leaderboard
        from looplab.runtime.project_config import discover_project_config

        actor = _access(request)
        eff_anchor = anchor or vs
        full = _snapshot(service, actor, None if (eff_anchor and ":" in eff_anchor) else study_id)
        if eff_anchor and ":" in eff_anchor and study_id:
            full = _snapshot(service, actor, None)
        gate_spec: Mapping[str, object] | None = None
        ws_raw = getattr(app.state, "workspace", None)
        if ws_raw:
            with suppress(Exception):
                cfg = discover_project_config(Path(str(ws_raw)))
                if gate:
                    if gate not in cfg.gates:
                        raise _refuse(f"Gate {gate!r} not found in .looplab/gates.yaml")
                    gate_spec = cfg.gates[gate]
                elif len(cfg.gates) == 1:
                    gate_spec = next(iter(cfg.gates.values()))
        elif gate:
            raise _refuse("Server has no configured workspace to resolve named gate; pass gate via CLI --gates")
        payload = build_leaderboard(
            full,
            study_id=study_id,
            anchor_ref=eff_anchor,
            sort_by=sort_by,
            direction=direction,
            gate_spec=gate_spec,
            include_partial_valid=bool(include_partial_valid),
            limit=max(1, min(500, int(limit))),
        )
        return http_server.json_response(payload)

    @app.get("/api/attempts/{attempt_id:path}", include_in_schema=False)
    def attempt(request: Request, attempt_id: str) -> Response:
        actor = _access(request)
        full = _snapshot(service, actor)
        row = next((item for item in full.attempts if item.attempt_id == attempt_id), None)
        if row is None:
            raise _refuse("Attempt is unavailable")
        experiment = next((item for item in full.experiments if item.experiment_id == row.experiment_id), None)
        raw_stages = [stage for stage in full.stages if stage.attempt_id == attempt_id]
        telemetry = getattr(service.compute, "telemetry", None)
        telemetry_map: dict[str, object] = {}
        if callable(telemetry):
            for stage in raw_stages:
                if stage.state != d.StageState.RUNNING or not stage.execution_fence:
                    continue
                try:
                    native = d.ExecutionRef(**stage.native_handle) if stage.native_handle else None
                    lookup = d.ExecutionLookup(stage.invocation_key, stage.execution_fence, native)
                    telemetry_map[stage.stage_id] = telemetry(lookup)
                except (OSError, ValueError, ProtocolError):
                    telemetry_map[stage.stage_id] = None
        stages, stage_views = _build_stage_views(service, raw_stages, telemetry_map)
        response = {
            "attempt": row, "experiment": experiment, "badges": _badges(row),
            "stages": stages,
            "stage_views": stage_views,
            "parent": row.parent_attempt_id,
            "parents": row.parent_attempt_ids or ((row.parent_attempt_id,) if row.parent_attempt_id else ()),
            "telemetry": telemetry_map,
            **read_evidence(service, full, row, experiment, stages, actor),
        }
        if attempt_detail is not None:
            detail = attempt_detail(row, actor)
            response.update({key: detail[key] for key in ("diff", "logs", "cohorts") if key in detail})
        return http_server.json_response(response)


def _mount_pipeline(app: FastAPI, service: KernelService, director: Director | None) -> None:
    """Register the pipeline projection and its owner controls."""

    @app.get("/api/pipeline", include_in_schema=False)
    def pipeline(request: Request, study_id: str | None = None) -> Response:
        actor = _access(request)
        _snapshot(service, actor, study_id)
        payload = director.view(actor, study_id) if director is not None else _empty_pipeline()
        return http_server.json_response({**payload, "can_configure": director is not None and actor.role == "owner"})

    @app.post("/api/pipeline/{blade_id:path}/enforcement", include_in_schema=False)
    @app.put("/api/pipeline/{blade_id:path}", include_in_schema=False)
    async def set_pipeline(request: Request, blade_id: str, study_id: str | None = None) -> Response:
        actor = _access(request)
        _require_owner(actor)
        arguments = await http_server.read_arguments(request)
        mode = arguments.get("enforcement")
        if set(arguments) != {"enforcement"} or not isinstance(mode, str) or mode not in _ENFORCEMENT:
            raise _refuse("Choose off, async, advisory, or blocking")
        if director is None:
            raise _refuse("No Director is configured")
        await run_in_threadpool(_snapshot, service, actor, study_id)
        return http_server.json_response(await run_in_threadpool(director.set, actor, study_id, blade_id, mode))


def _publication_obligation(job: PublicationJob, full: d.AuthoritySnapshot) -> d.Obligation:
    """Derive the approval envelope from the draft and its recorded protocol revision."""
    namespace = job.draft.target.namespace_id
    subject = "publication:" + d.content_digest((namespace, job.key))
    saved = next((row for row in full.obligations if row.obligation_id == subject), None)
    study = next((row for row in full.studies if row.study_id == job.draft.study_id), None)
    context = {"draft": job.draft, "action_id": job.key.action_id}
    envelope = d.TaskEnvelope(subject, job.draft.digest,
                              saved.envelope.protocol_rev if saved else (study.protocol_rev if study else 1),
                              "looplab.human_approval/v1", d.to_wire(context))
    return d.Obligation(subject, namespace, job.draft.study_id, "publication_approval",
                        envelope, acceptance=d.AcceptanceMode.HUMAN_APPROVAL)


def _mount_approval_inbox(
    app: FastAPI, service: KernelService, publications: PublicationOutbox | None,
) -> None:
    """Register the owner inbox for kernel approvals and publication previews."""

    @app.get("/api/approvals", include_in_schema=False)
    def approvals(request: Request, study_id: str | None = None) -> Response:
        actor = _access(request)
        _require_owner(actor)
        full = _snapshot(service, actor, study_id)
        obligations = [{"obligation": ob, "preview_digest": d.content_digest(ob.envelope)}
                       for ob in full.obligations if ob.acceptance == d.AcceptanceMode.HUMAN_APPROVAL
                       and ob.state not in TERMINAL_OBLIGATIONS and ob.kind != "publication_approval"]
        drafts, delivery = [], []
        if publications is not None:
            for job in publications.jobs(actor.namespace_id):
                if study_id is not None and job.draft.study_id != study_id:
                    continue
                if job.status != PublicationStatus.AWAITING_APPROVAL:
                    delivery.append(job)
                    continue
                ob = _publication_obligation(job, full)
                drafts.append({"job": job, "preview_digest": job.draft.digest, "obligation_id": ob.obligation_id,
                               "decision_digest": d.content_digest(ob.envelope)})
        return http_server.json_response({"obligations": obligations, "publications": drafts,
                                         "delivery": delivery[-10:][::-1], "can_acknowledge": True})


def _read_publication_selection(
    publications: PublicationOutbox, actor: d.AccessContext, full: d.AuthoritySnapshot, item: object, decision: str,
) -> tuple[d.Obligation, ApprovalSelection]:
    """Fence a displayed preview against the current publication row."""
    if (not isinstance(item, dict)
        or set(item) != {"action_id", "revision", "preview_digest"}
        or not isinstance(item["action_id"], str) or type(item["revision"]) is not int
        or not isinstance(item["preview_digest"], str)):
        raise _refuse("The decision must bind the displayed publication and revision")
    job = publications.get(actor.namespace_id, d.ActionKey(item["action_id"]))
    settled = {
        PublicationStatus.APPROVED, PublicationStatus.WRITING, PublicationStatus.VERIFYING,
        PublicationStatus.PUBLISHED, PublicationStatus.PARTIAL, PublicationStatus.CONFLICT, PublicationStatus.UNKNOWN,
    }
    if decision == "reject":
        settled = {PublicationStatus.REJECTED}
    # Drafts are immutable and always enter the approval inbox at revision one.
    if (item["revision"] != 1 or job.draft.digest != item["preview_digest"]
        or job.status not in settled | {PublicationStatus.AWAITING_APPROVAL}):
        raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Review the current publication before deciding")
    return _publication_obligation(job, full), ApprovalSelection(job.key, item["revision"], item["preview_digest"])


def _acknowledge(
    service: KernelService, actor: d.AccessContext, obligation_id: str, decision: str, digest: str,
    publication: d.Obligation | None = None,
) -> d.CommandReceipt:
    """Record the decision and verify that the kernel settled a publication approval."""
    receipt = decide(service, actor, obligation_id, decision, digest, publication=publication)
    if detail := receipt.error:
        raise ProtocolError(detail.code, detail.message, retryable=detail.retryable, guard_id=detail.guard_id,
                            evidence_ref=detail.evidence_ref, owner_override=detail.owner_override)
    if publication is not None:
        expected = d.ObligationState.SATISFIED if decision == "approve" else d.ObligationState.FAILED
        obligation = d.to_wire(receipt.response).get("obligation")
        if not isinstance(obligation, Mapping) or obligation.get("state") != expected:
            raise ProtocolError(
                ErrorCode.PROTOCOL_REV_CONFLICT, "The kernel did not accept the publication decision",
            )
    return receipt


def _record_batch(
    service: KernelService, publications: PublicationOutbox, actor: d.AccessContext, selections: list[object],
) -> tuple[PublicationJob, ...]:
    """Validate every selected preview before recording any batch decisions."""
    full = _snapshot(service, actor)
    rows = [_read_publication_selection(publications, actor, full, item, "approve") for item in selections]
    if len({selection.key for _, selection in rows}) != len(rows):
        raise _refuse("Select distinct publication previews")
    for obligation, _ in rows:
        digest = d.content_digest(obligation.envelope)
        _acknowledge(service, actor, obligation.obligation_id, "approve", digest, obligation)
    return publications.approve_many([selection for _, selection in rows], actor)


def _record_decision(
    service: KernelService, publications: PublicationOutbox | None, actor: d.AccessContext,
    obligation_id: str, arguments: Mapping[str, object],
) -> tuple[d.CommandReceipt, PublicationJob | None]:
    """Settle a kernel approval and update the outbox for a publication decision."""
    decision, digest = arguments.get("decision"), arguments.get("preview_digest")
    if not isinstance(decision, str) or decision not in {"approve", "reject"} or not isinstance(digest, str):
        raise _refuse("Choose approve or reject and bind the displayed preview")
    if set(arguments) - {"decision", "preview_digest", "publication"}:
        raise _refuse("Unexpected approval decision fields")
    if "publication" not in arguments:
        if obligation_id.startswith("publication:"):
            raise _refuse("The decision must include the publication preview")
        return _acknowledge(service, actor, obligation_id, decision, digest), None

    full = _snapshot(service, actor)
    if publications is None:
        raise _refuse("The decision must bind the displayed publication and revision")
    ob, selection = _read_publication_selection(publications, actor, full, arguments["publication"], decision)
    if obligation_id != ob.obligation_id:
        raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Review the current publication before deciding")
    receipt = _acknowledge(service, actor, obligation_id, decision, digest, ob)
    decide_publication = publications.approve if decision == "approve" else publications.reject
    return receipt, decide_publication(selection, actor)


def _decision_response(result: tuple[d.CommandReceipt, PublicationJob | None]) -> Response:
    receipt, job = result
    data = {"acknowledgement": receipt, "publication": job} if job is not None else receipt
    return http_server.json_response(data, receipt.http_status)


def _mount_approval_actions(
    app: FastAPI, service: KernelService, publications: PublicationOutbox | None,
    approve_obligation: Callable[[d.Obligation, d.AccessContext, Mapping], object] | None,
) -> None:
    """Register owner decisions on individual and batched previews."""

    @app.post("/api/approvals/publications", include_in_schema=False)
    async def approve(request: Request) -> Response:
        actor = _access(request)
        _require_owner(actor)
        body = await http_server.read_arguments(request)
        selections = body.get("selections")
        if publications is None or not isinstance(selections, list) or not selections:
            raise _refuse("Select publication previews for approval")

        jobs = await run_in_threadpool(_record_batch, service, publications, actor, selections)
        return http_server.json_response(jobs)

    @app.post("/api/approvals/{obligation_id:path}/decision", include_in_schema=False)
    async def approval_decision(request: Request, obligation_id: str) -> Response:
        actor = _access(request)
        _require_owner(actor)
        arguments = await http_server.read_arguments(request)
        return _decision_response(await run_in_threadpool(
            _record_decision, service, publications, actor, obligation_id, arguments,
        ))

    @app.post("/api/approvals/obligations/{obligation_id:path}", include_in_schema=False)
    async def approve_kernel(request: Request, obligation_id: str) -> Response:
        actor = _access(request)
        _require_owner(actor)
        arguments = await http_server.read_arguments(request)
        if approve_obligation is None:
            return _decision_response(await run_in_threadpool(
                _record_decision, service, publications, actor, obligation_id, {**arguments, "decision": "approve"},
            ))
        full = await run_in_threadpool(_snapshot, service, actor)
        ob = next((
            row for row in full.obligations if row.obligation_id == obligation_id
            and row.acceptance == d.AcceptanceMode.HUMAN_APPROVAL and row.state not in TERMINAL_OBLIGATIONS
        ), None)
        if ob is None:
            raise _refuse("This obligation is unavailable for dashboard approval")
        if arguments.get("preview_digest") != d.content_digest(ob.envelope):
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Review the current obligation before approving")
        return http_server.json_response(await run_in_threadpool(approve_obligation, ob, actor, arguments))


def _mount_knowledge(app: FastAPI, service: KernelService) -> None:
    """Register authenticated knowledge, lineage and telemetry projections."""
    from looplab.adapters.compute.accelerators import GPUTelemetry
    from looplab.runtime.lineage import annotate_graph, dag_layout, project_lineage
    import os

    try:
        sampler = GPUTelemetry(ttl_s=float(os.getenv("LOOPLAB_GPU_TELEMETRY_TTL_S", "30")))
    except ValueError:
        sampler = GPUTelemetry()

    @app.get("/api/telemetry", include_in_schema=False)
    def telemetry(request: Request) -> Response:
        actor = _access(request)
        full = _snapshot(service, actor)
        attempts_by_id = {row.attempt_id: row for row in full.attempts}
        exps_by_id = {row.experiment_id: row for row in full.experiments}
        reserved = set()
        occupied = set()
        assigned_by_id: dict[str, dict[str, str]] = {}
        unknown = False
        for stage in full.stages:
            if stage.termination_confirmed and not stage.release_pending:
                continue
            if stage.state not in {
                d.StageState.GRANTED, d.StageState.STARTING, d.StageState.RUNNING,
                d.StageState.EXITED, d.StageState.UNKNOWN,
            } and not stage.release_pending:
                continue
            if stage.spec is None or not stage.spec.resources.accelerator_count:
                continue
            ids = {
                identity for identity in stage.reserved_resource_ids
                if not identity.startswith(("cpu:", "ram:"))
            }
            if not ids:
                unknown = True
                continue
            reserved.update(ids)
            att = attempts_by_id.get(stage.attempt_id)
            exp = exps_by_id.get(att.experiment_id) if att is not None else None
            assignment = {
                "study_id": att.study_id if att is not None else "",
                "attempt_id": stage.attempt_id,
                "arm": exp.arm_name if exp is not None else stage.attempt_id,
                "stage_id": stage.stage_id,
                "state": stage.state.value,
            }
            for dev_id in ids:
                assigned_by_id[dev_id] = assignment
            if stage.state in {d.StageState.RUNNING, d.StageState.UNKNOWN, d.StageState.EXITED}:
                occupied.update(ids)
        compute = service.compute
        local_enabled = bool(getattr(compute, "local_enabled", True))
        local_models_by_idx: dict[int, str] = {}
        local_res_fn = getattr(compute, "local_resources", None)
        if local_enabled and callable(local_res_fn):
            try:
                for row in local_res_fn(d.PoolRef("local")):
                    if isinstance(row, Mapping) and row.get("kind") == "accelerator":
                        g_idx = row.get("gpu_index")
                        g_mod = row.get("model")
                        if type(g_idx) is int and isinstance(g_mod, str) and g_mod:
                            local_models_by_idx[g_idx] = g_mod
            except (OSError, ValueError, ProtocolError):
                pass

        if local_enabled:
            local_reserved = {rid for rid in reserved if rid.count(":") <= 1 or rid.startswith("local:")}
            local_occupied = {rid for rid in occupied if rid.count(":") <= 1 or rid.startswith("local:")}
            result = dict(
                sampler.snapshot(reserved=local_reserved, occupied=local_occupied, unknown_occupancy=unknown),
            )
        else:
            result = {"status": "NO_GPU", "devices": []}

        def _match_assigned(host_id: str, dev_key: str, idx_val: object) -> dict[str, str] | None:
            if dev_key in assigned_by_id:
                return assigned_by_id[dev_key]
            if host_id == "local":
                if idx_val is not None:
                    for cand_key in (
                        f"nvidia:{idx_val}", f"gpu:{idx_val}", f"amd:{idx_val}", f"local:nvidia:{idx_val}",
                    ):
                        if cand_key in assigned_by_id:
                            return assigned_by_id[cand_key]
                for rk, rv in assigned_by_id.items():
                    if idx_val is not None and (rk.count(":") <= 1 or rk.startswith("local:")) and rk.endswith(
                        f":{idx_val}",
                    ):
                        return rv
                return None
            pref = f"{host_id}:"
            if not dev_key.startswith(pref) and f"{pref}{dev_key}" in assigned_by_id:
                return assigned_by_id[f"{pref}{dev_key}"]
            if idx_val is not None:
                for cand_key in (f"{pref}nvidia:{idx_val}", f"{pref}gpu:{idx_val}", f"{pref}amd:{idx_val}"):
                    if cand_key in assigned_by_id:
                        return assigned_by_id[cand_key]
            for rk, rv in assigned_by_id.items():
                if rk.startswith(pref) and idx_val is not None and rk.endswith(f":{idx_val}"):
                    return rv
            return None

        def _normalize_device_row(raw_dev: Mapping[str, object], *, host_id: str) -> dict[str, object]:
            d_copy: dict[str, object] = dict(raw_dev)
            d_copy.setdefault("host_id", host_id)
            idx_val = d_copy.get("index", d_copy.get("gpu_index"))
            if idx_val is not None and "index" not in d_copy:
                d_copy["index"] = idx_val
            raw_id = str(d_copy.get("id") or (f"nvidia:{idx_val}" if idx_val is not None else "gpu:?"))
            if host_id != "local" and not raw_id.startswith(f"{host_id}:"):
                raw_id = f"{host_id}:{raw_id}"
            d_copy["id"] = raw_id
            util_val = (
                d_copy.get("sm_util_pct")
                if d_copy.get("sm_util_pct") is not None
                else d_copy.get("util_gpu_pct", d_copy.get("utilization_gpu_pct", d_copy.get("utilization_pct")))
            )
            if util_val is not None:
                d_copy.setdefault("sm_util_pct", util_val)
                d_copy.setdefault("util_gpu_pct", util_val)
            used_val = (
                d_copy.get("vram_used_mib")
                if d_copy.get("vram_used_mib") is not None
                else d_copy.get("mem_used_mib", d_copy.get("memory_used_mib"))
            )
            if used_val is not None:
                d_copy.setdefault("vram_used_mib", used_val)
                d_copy.setdefault("mem_used_mib", used_val)
            tot_val = (
                d_copy.get("vram_total_mib")
                if d_copy.get("vram_total_mib") is not None
                else d_copy.get("mem_total_mib", d_copy.get("memory_total_mib", d_copy.get("memory_mib")))
            )
            if tot_val is not None:
                d_copy.setdefault("vram_total_mib", tot_val)
                d_copy.setdefault("mem_total_mib", tot_val)
            if not d_copy.get("model") and not d_copy.get("name"):
                if host_id == "local" and type(idx_val) is int and idx_val in local_models_by_idx:
                    d_copy["model"] = local_models_by_idx[idx_val]
            matched = _match_assigned(host_id, raw_id, idx_val)
            if matched is not None:
                d_copy["assigned"] = matched
                d_copy["reserved"] = True
                if matched.get("state") in {"RUNNING", "UNKNOWN", "EXITED"}:
                    d_copy["occupied"] = True
                    d_copy.setdefault("state", "OCCUPIED")
                else:
                    d_copy.setdefault("state", "RESERVED")
            return d_copy

        enriched_devs: list[object] = []
        raw_devs = result.get("devices")
        if isinstance(raw_devs, (list, tuple)):
            for dev in raw_devs:
                if not isinstance(dev, Mapping):
                    enriched_devs.append(dev)
                    continue
                enriched_devs.append(_normalize_device_row(dev, host_id="local"))

        hosts_summary: dict[str, dict[str, object]] = {
            "local": {
                "host_id": "local",
                "local_enabled": local_enabled,
                "status": "online" if local_enabled else "disabled",
            },
        }
        list_cached_fn = getattr(compute, "list_workers_cached", None)
        list_fn = getattr(compute, "list_workers", None)
        remote_infos: list[Mapping[str, object]] = []
        if callable(list_cached_fn):
            remote_infos = list(list_cached_fn())
        elif callable(list_fn):
            remote_infos = list(list_fn(refresh=False))
        for w_info in remote_infos:
            if not isinstance(w_info, Mapping):
                continue
            w_host = str(w_info.get("host_id") or "").strip()
            if not w_host:
                continue
            hosts_summary[w_host] = {
                "host_id": w_host,
                "status": w_info.get("status", "unknown"),
                "accelerators": w_info.get("accelerators", 0),
                "active_stages": w_info.get("active_stages", 0),
                "disks": w_info.get("disks", {}),
                "pressure": w_info.get("pressure", {}),
            }
            w_gpus = w_info.get("gpu_telemetry")
            if isinstance(w_gpus, (list, tuple)):
                for r_dev in w_gpus:
                    if isinstance(r_dev, Mapping):
                        enriched_devs.append(_normalize_device_row(r_dev, host_id=w_host))

        result["devices"] = enriched_devs
        result["local_enabled"] = local_enabled
        result["hosts"] = hosts_summary
        if enriched_devs and result.get("status") in {None, "NO_GPU", "UNKNOWN"}:
            result["status"] = "LIVE"
        return http_server.json_response(result)

    @app.get("/api/knowledge", include_in_schema=False)
    def knowledge(request: Request, kind: str = "Problem", domain: str | None = None, after: int = 0,
                  scope: str | None = None, proven: bool = False, study_id: str | None = None,
                  affected_by: str | None = None, defect_stage: str | None = None,
                  q: str | None = None) -> Response:
        actor = _access(request)
        full = _snapshot(service, actor, study_id or None)
        domain, scope = domain or None, scope or None
        search_q = (q or "").strip()
        kind = {"Hypotheses": "Hypothesis", "Lessons": "Lesson", "lineage": "Lineage"}.get(kind, kind)
        if kind not in {"Problem", "Concept", "Kill-List", "Hypothesis", "Lesson", "Lineage", "Attempt", "Study"}:
            raise _refuse("Unsupported knowledge type")
        if kind == "Lineage":
            try:
                graph = project_lineage(full, study_id=study_id or None, domain=domain)
                result = dag_layout(annotate_graph(graph, affected_by or None, defect_stage or None))
            except ValueError as exc:
                raise _refuse(str(exc)) from None
            result["knowledge_available"] = True
            result["items"] = result["nodes"]
            result["next_cursor"] = None
            return http_server.json_response(result)
        if after < 0:
            raise _refuse("Use a nonnegative cursor")
        if search_q and kind != "Kill-List" and service.knowledge is not None:
            search_fn = getattr(service.knowledge, "search", None)
            if callable(search_fn):
                cursor = d.Cursor(after) if after else None
                page = search_fn(
                    d.RetrievalQuery(
                        actor.namespace_id,
                        search_q,
                        domain_ids=(domain,) if domain else (),
                        limit=100,
                        cursor=cursor,
                    ),
                    actor,
                )
                full_by_id = {
                    str(ent["entity_id"]): ent
                    for ent in service.knowledge.query(
                        d.GraphQuery(
                            actor.namespace_id,
                            type_ids=(kind,),
                            domain_ids=(domain,) if domain else (),
                            limit=100,
                        ),
                        actor,
                    ).entities
                    if isinstance(ent, Mapping) and ent.get("entity_id")
                }
                filtered = []
                for it in page.items:
                    if isinstance(it, Mapping) and it.get("type_id") != kind:
                        continue
                    if isinstance(it, Mapping):
                        eid = str(it.get("entity_id") or "")
                        if eid in full_by_id and isinstance(full_by_id[eid], Mapping):
                            it = {**dict(full_by_id[eid]), **dict(it)}
                    filtered.append(it)
                return http_server.json_response({"items": filtered, "next_cursor": page.next_cursor})
        if kind == "Kill-List":
            rows = [row for row in full.guards if row.guard_kind in {"KILL_LIST_BAN", "EXACT_REPEAT_BLOCK"}
                    and (domain is None or row.domain_id == domain)
                    and (scope is None or row.scope_key == scope)]
        elif service.knowledge is not None:
            query = service.knowledge.query
            if kind == "Problem" and proven:
                query = getattr(service.knowledge, "proven_problems", query)
            cursor = d.Cursor(after) if after else None
            rows = []
            closed = {"CLOSED", "RESOLVED", "RETRACTED", "REFUTED"}
            while len(rows) < 100:
                page = query(d.GraphQuery(
                    actor.namespace_id, type_ids=(kind,), domain_ids=(domain,) if domain else (),
                    limit=100 - len(rows), cursor=cursor,
                ), actor)
                items = page.entities or page.items
                if kind == "Hypothesis":
                    for row in items:
                        payload = row.get("payload")
                        if row.get("state", "OPEN") in closed:
                            continue
                        if isinstance(payload, Mapping) and payload.get("state", "OPEN") in closed:
                            continue
                        rows.append(row)
                else:
                    rows.extend(items)
                previous = cursor
                cursor = page.next_cursor
                if cursor is None:
                    break
                if cursor.seq <= (previous.seq if previous else 0):
                    raise _refuse("Knowledge cursor did not advance")
                if kind != "Hypothesis":
                    break
            return http_server.json_response({"items": rows, "next_cursor": cursor})
        elif kind == "Problem":
            rows = _problems(full, domain)
            if proven:
                rows = [row for row in rows if row.state in {d.ProblemState.PROVEN, d.ProblemState.PARTIALLY_MITIGATED}]
        else:
            rows = []
        return http_server.json_response({"items": rows[after:after + 100],
                                         "next_cursor": d.Cursor(after + 100) if len(rows) > after + 100 else None})


def _problems(snapshot: d.AuthoritySnapshot, domain: str | None) -> list:
    ids = {row.problem_id for row in snapshot.occurrences if row.domain_id == domain}
    return [row for row in snapshot.problems if domain is None or row.problem_id in ids]
