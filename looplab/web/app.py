"""Read projections and authenticated controls for the three-screen UI."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from graphlib import CycleError, TopologicalSorter
from math import isfinite
from string import hexdigits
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


def create_app(
    service: KernelService, *, auth: http_server.HeaderAuth | None = None, director: Director | None = None,
    publications: PublicationOutbox | None = None,
    attempt_detail: Callable[[d.Attempt, d.AccessContext], Mapping] | None = None,
    approve_obligation: Callable[[d.Obligation, d.AccessContext, Mapping], object] | None = None,
    run_blade: Callable[[d.AccessContext, str, str, str, d.JSONMap], object] | None = None,
) -> FastAPI:
    """Compose the authenticated dashboard and the protocol command routes."""
    app = http_server.create_app(service, auth=auth)
    # Keep any acceptance verifier supplied by the operator at the composition root.
    service._accept.setdefault(d.AcceptanceMode.HUMAN_APPROVAL, human_acceptance)

    if director is None and callable(getattr(service.blades, "active", None)):
        director = RegistryDirector(service, service.blades)

    _mount_screens(app)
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
            if (set(arguments) - {"study_id", "action_id", "inputs"}
                or not isinstance(study, str) or not study or not isinstance(action, str)
                or not isinstance(inputs, Mapping)):
                raise _refuse("Provide the study, action ID, and optional input object")
            deliveries = await run_in_threadpool(run_blade, actor, study, blade_id, action, inputs)
            return http_server.json_response({"deliveries": deliveries})
    _mount_approval_inbox(app, service, publications)
    _mount_approval_actions(app, service, publications, approve_obligation)
    _mount_knowledge(app, service)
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
        views.append({
            "stage_id": st.stage_id,
            "role": st.role,
            "state": st.state.value,
            "needs": list(st.spec.needs) if st.spec is not None else [],
            "level": levels.get(st.stage_id, 0),
            "duration_s": duration_s,
            "resource_summary": _format_resource_summary(st),
            "exit_code": st.exit_code,
            "evaluator_ref": st.spec.evaluator_ref if st.spec is not None else None,
            "error": str(err) if err else None,
        })
    return ordered, views


def _mount_overview(
    app: FastAPI, service: KernelService,
    attempt_detail: Callable[[d.Attempt, d.AccessContext], Mapping] | None,
) -> None:
    """Register the study overview and attempt inspector."""

    @app.get("/api/overview", include_in_schema=False)
    def overview(request: Request, study_id: str | None = None, collapse: bool = True,
                 scope: str = "default") -> Response:
        actor = _access(request)
        full = _snapshot(service, actor, study_id)
        meter = build_meter(full, study_id, scope_key=scope)
        cluster_snap = full if study_id is None else _snapshot(service, actor, None)
        selected_study = study_id or (meter.get("study") if isinstance(meter.get("study"), str) else None)
        return http_server.json_response({
            "meter": meter,
            "cluster_active_slots": _cluster_active_slots(cluster_snap),
            "studies": full.studies,
            "leaderboard": _build_leaderboard(full, selected_study),
            "graph": graph_projection(full, meter, collapse=collapse),
            "cursor": full.cursor,
        })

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
        reserved = set()
        occupied = set()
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
            ids = {identity for identity in stage.reserved_resource_ids if not identity.startswith("cpu:")}
            if not ids:
                unknown = True
                continue
            reserved.update(ids)
            if stage.state in {d.StageState.RUNNING, d.StageState.UNKNOWN, d.StageState.EXITED}:
                occupied.update(ids)
        result = sampler.snapshot(reserved=reserved, occupied=occupied, unknown_occupancy=unknown)
        return http_server.json_response(result)

    @app.get("/api/knowledge", include_in_schema=False)
    def knowledge(request: Request, kind: str = "Problem", domain: str | None = None, after: int = 0,
                  scope: str | None = None, proven: bool = False, study_id: str | None = None,
                  affected_by: str | None = None, defect_stage: str | None = None) -> Response:
        actor = _access(request)
        full = _snapshot(service, actor, study_id or None)
        domain, scope = domain or None, scope or None
        kind = {"Hypotheses": "Hypothesis", "Lessons": "Lesson", "lineage": "Lineage"}.get(kind, kind)
        if kind not in {"Problem", "Concept", "Kill-List", "Hypothesis", "Lesson", "Lineage"}:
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
