"""Read projections and authenticated controls for the three-screen UI."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from graphlib import TopologicalSorter
from string import hexdigits
from typing import Protocol

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, Response

from looplab_v2.adapters.delivery.outbox_publisher import ApprovalSelection, PublicationOutbox, PublicationStatus
from looplab_v2.clients import http_server
from looplab_v2.core.meter import build_meter
from looplab_v2.core.ports import BladeRegistry
from looplab_v2.core.service import KernelService
from looplab_v2.core.state_machine import TERMINAL_ATTEMPTS, TERMINAL_OBLIGATIONS, TERMINAL_STUDIES
from looplab_v2.protocol import dto as d
from looplab_v2.protocol.commands import StatusCommand
from looplab_v2.protocol.errors import ErrorCode, ProtocolError
from looplab_v2.web.static_ui import HTML

_SHELVES = ("Blocking Gates", "Advisory", "Parallel Background & Cron")
_ENFORCEMENT = {"off", "async", "advisory", "blocking"}
_APIS = {"/", "/overview", "/pipeline", "/approvals"}


class Director(Protocol):
    def view(self, access: d.AccessContext, study_id: str | None) -> Mapping: ...
    def set(self, access: d.AccessContext, study_id: str | None, blade_id: str, enforcement: str) -> object: ...


class RegistryDirector:
    """Adapt the built-in blade registry to the dashboard's active policy."""

    def __init__(self, service: KernelService, registry: BladeRegistry):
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
        from looplab_v2.blades.pipeline_view import pipeline_view

        policy = self._policy(access, study_id)
        if policy is None:
            return _empty_pipeline()
        return pipeline_view(self.registry, policy, namespace_id=access.namespace_id)

    def set(self, access: d.AccessContext, study_id: str | None, blade_id: str, enforcement: str) -> object:
        from looplab_v2.blades.pipeline_view import set_enforcement

        policy = self._policy(access, study_id)
        if policy is None:
            raise _refuse("Select a study to configure its pipeline")
        return set_enforcement(self.registry, policy, blade_id, enforcement, d.OwnerGrant(access))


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
            elif isinstance(value, str) and value.startswith("artifact:"):
                digest = value.removeprefix("artifact:")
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
    controls: dict[str, str] = {}
    for attempt in rows.values():
        controls.setdefault(attempt.experiment_id, attempt.attempt_id)
    parents = {
        row.attempt_id: {
            parent for parent in (row.parent_attempt_id, controls.get(getattr(
                experiments.get(row.experiment_id), "control_exp_id", None,
            ))) if parent in rows and parent != row.attempt_id
        } for row in rows.values()
    }
    inputs = _input_artifacts(snapshot.stages)
    sorter = TopologicalSorter({attempt_id: sorted(sources) for attempt_id, sources in parents.items()})
    depths, ancestry, grouped = {}, {}, {}
    # Frozen parents and controls are admitted before their children. Consume the graph
    # iteratively so a long chain does not depend on Python's recursion limit.
    sorter.prepare()
    while ready := sorter.get_ready():
        for attempt_id in ready:
            dependencies = parents[attempt_id]
            depths[attempt_id] = 1 + max((depths[parent] for parent in dependencies), default=-1)
            row = rows[attempt_id]
            roots = inputs.get(attempt_id, set()) | {ref for parent in dependencies for ref in ancestry[parent]}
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
            "collapsed": collapse and finished and len(members) >= 3
            and not any(member.attempt_id in champion for member in members),
            "attempts": [{"id": row.attempt_id, "study_id": row.study_id, "badges": _badges(row),
                          "arm": experiments[row.experiment_id].arm_name if row.experiment_id in experiments
                          else row.experiment_id} for row in members],
        })
    return {
        "bands": [{"depth": band, "groups": groups} for band, groups in sorted(bands.items())],
        "edges": [{"from": parent, "to": target} for target, sources in parents.items() for parent in sorted(sources)],
    }


def create_app(
    service: KernelService, *, auth: http_server.HeaderAuth | None = None, director: Director | None = None,
    publications: PublicationOutbox | None = None,
    attempt_detail: Callable[[d.Attempt, d.AccessContext], Mapping] | None = None,
    approve_obligation: Callable[[d.Obligation, d.AccessContext, Mapping], object] | None = None,
) -> FastAPI:
    app = http_server.create_app(service, auth=auth)
    if director is None and callable(getattr(service.blades, "active", None)):
        director = RegistryDirector(service, service.blades)

    def access(request: Request) -> d.AccessContext:
        return app.state.auth(request)

    def snapshot(actor: d.AccessContext, study: str | None = None) -> d.AuthoritySnapshot:
        return service.status(StatusCommand(study, "full"), actor)

    def _index(request: Request) -> Response:
        return HTMLResponse(HTML, headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        })

    for path in sorted(_APIS):
        app.add_api_route(path, _index, methods=["GET"], include_in_schema=False)

    @app.get("/api/overview", include_in_schema=False)
    def overview(request: Request, study_id: str | None = None, collapse: bool = True) -> Response:
        actor = access(request)
        full = snapshot(actor, study_id)
        meter = build_meter(full, study_id)
        return http_server.json_response({"meter": meter, "studies": full.studies,
                                         "graph": graph_projection(full, meter, collapse=collapse),
                                         "cursor": full.cursor})

    @app.get("/api/attempts/{attempt_id:path}", include_in_schema=False)
    def attempt(request: Request, attempt_id: str) -> Response:
        actor = access(request)
        full = snapshot(actor)
        row = next((item for item in full.attempts if item.attempt_id == attempt_id), None)
        if row is None:
            raise _refuse("Attempt is unavailable")
        experiment = next((item for item in full.experiments if item.experiment_id == row.experiment_id), None)
        response = {
            "attempt": row, "experiment": experiment, "badges": _badges(row),
            "stages": [stage for stage in full.stages if stage.attempt_id == attempt_id],
            "parent": row.parent_attempt_id,
            "diff": None, "logs": [], "cohorts": [],
        }
        if attempt_detail is not None:
            detail = attempt_detail(row, actor)
            response.update({key: detail[key] for key in ("diff", "logs", "cohorts") if key in detail})
        return http_server.json_response(response)

    @app.get("/api/pipeline", include_in_schema=False)
    def pipeline(request: Request, study_id: str | None = None) -> Response:
        actor = access(request)
        snapshot(actor, study_id)
        payload = director.view(actor, study_id) if director is not None else _empty_pipeline()
        return http_server.json_response({**payload, "can_configure": director is not None and actor.role == "owner"})

    @app.put("/api/pipeline/{blade_id:path}", include_in_schema=False)
    async def set_pipeline(request: Request, blade_id: str, study_id: str | None = None) -> Response:
        actor = access(request)
        _require_owner(actor)
        arguments = await http_server.read_arguments(request)
        mode = arguments.get("enforcement")
        if set(arguments) != {"enforcement"} or not isinstance(mode, str) or mode not in _ENFORCEMENT:
            raise _refuse("Choose off, async, advisory, or blocking")
        if director is None:
            raise _refuse("No Director is configured")
        await run_in_threadpool(snapshot, actor, study_id)
        return http_server.json_response(await run_in_threadpool(director.set, actor, study_id, blade_id, mode))

    @app.get("/api/approvals", include_in_schema=False)
    def approvals(request: Request, study_id: str | None = None) -> Response:
        actor = access(request)
        _require_owner(actor)
        full = snapshot(actor, study_id)
        obligations = [{"obligation": ob, "preview_digest": d.content_digest(ob.envelope)}
                       for ob in full.obligations if ob.acceptance == d.AcceptanceMode.HUMAN_APPROVAL
                       and ob.state not in TERMINAL_OBLIGATIONS]
        drafts = [] if publications is None else [
            {"job": job, "preview_digest": job.draft.digest}
            for job in publications.jobs(actor.namespace_id, status=PublicationStatus.AWAITING_APPROVAL)
            if study_id is None or job.draft.study_id == study_id
        ]
        return http_server.json_response({"obligations": obligations, "publications": drafts,
                                         "can_acknowledge": approve_obligation is not None})

    @app.post("/api/approvals/publications", include_in_schema=False)
    async def approve(request: Request) -> Response:
        actor = access(request)
        _require_owner(actor)
        body = await http_server.read_arguments(request)
        selections = body.get("selections")
        if publications is None or not isinstance(selections, list) or not selections:
            raise _refuse("Select publication previews for approval")
        parsed = []
        for row in selections:
            if (not isinstance(row, dict) or set(row) != {"action_id", "revision", "preview_digest"}
                or not isinstance(row["action_id"], str) or type(row["revision"]) is not int
                or not isinstance(row["preview_digest"], str)):
                raise _refuse("Each approval must bind the displayed preview and revision")
            parsed.append(ApprovalSelection(d.ActionKey(row["action_id"]), row["revision"], row["preview_digest"]))
        return http_server.json_response(await run_in_threadpool(publications.approve_many, parsed, actor))

    @app.post("/api/approvals/obligations/{obligation_id:path}", include_in_schema=False)
    async def approve_kernel(request: Request, obligation_id: str) -> Response:
        actor = access(request)
        _require_owner(actor)
        arguments = await http_server.read_arguments(request)
        full = await run_in_threadpool(snapshot, actor)
        ob = next((row for row in full.obligations if row.obligation_id == obligation_id
                   and row.acceptance == d.AcceptanceMode.HUMAN_APPROVAL and row.state not in TERMINAL_OBLIGATIONS), None)
        if ob is None or approve_obligation is None:
            raise _refuse("This obligation is unavailable for dashboard approval")
        if arguments.get("preview_digest") != d.content_digest(ob.envelope):
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Review the current obligation before approving")
        return http_server.json_response(await run_in_threadpool(approve_obligation, ob, actor, arguments))

    @app.get("/api/knowledge", include_in_schema=False)
    def knowledge(request: Request, kind: str = "Problem", domain: str | None = None, after: int = 0) -> Response:
        actor = access(request)
        full = snapshot(actor)
        domain = domain or None
        if kind not in {"Problem", "Concept", "Kill-List"}:
            raise _refuse("Choose Problem, Concept, or Kill-List")
        if after < 0:
            raise _refuse("Use a nonnegative cursor")
        if kind == "Kill-List":
            rows = [row for row in full.guards if row.guard_kind in {"KILL_LIST_BAN", "EXACT_REPEAT_BLOCK"}
                    and (domain is None or row.domain_id == domain)]
        elif service.knowledge is not None:
            page = service.knowledge.query(d.GraphQuery(
                actor.namespace_id, type_ids=(kind,), domain_ids=(domain,) if domain else (),
                limit=100, cursor=d.Cursor(after) if after else None,
            ), actor)
            rows = page.entities or page.items
            return http_server.json_response({"items": rows, "next_cursor": page.next_cursor})
        elif kind == "Problem":
            rows = _problems(full, domain)
        else:
            rows = []
        return http_server.json_response({"items": rows[after:after + 100],
                                         "next_cursor": d.Cursor(after + 100) if len(rows) > after + 100 else None})

    return app


def _problems(snapshot: d.AuthoritySnapshot, domain: str | None) -> list:
    ids = {row.problem_id for row in snapshot.occurrences if row.domain_id == domain}
    return [row for row in snapshot.problems if domain is None or row.problem_id in ids]
