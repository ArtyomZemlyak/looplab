"""Offline R1–R8 acceptance traces over the public commands and concrete ports."""

from __future__ import annotations

import ast
import asyncio
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import pbkdf2_hmac, sha256
from io import StringIO
import json
from os import environ
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from time import perf_counter
from types import SimpleNamespace
from typing import Any
import warnings

import pytest
from starlette.exceptions import StarletteDeprecationWarning

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", category=StarletteDeprecationWarning,
                            message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")
    from fastapi.testclient import TestClient

from looplab_v2.adapters.agents.exec_backend import BackendRegistry, ExecBackend
from looplab_v2.adapters.agents.worker_pool import WorkerPool
from looplab_v2.adapters.artifacts.local_cas import ArtifactIntegrityError, LocalCASArtifactStore
from looplab_v2.adapters.artifacts.parquet_store import ParquetStore
from looplab_v2.adapters.authority.sqlite_store import SQLiteAuthorityStore
from looplab_v2.adapters.compute.accelerators import AcceleratorVendor, SimulatedAcceleratorProvider
from looplab_v2.adapters.compute.allocator import GangResourceAllocator
from looplab_v2.adapters.isolation.profiles import ProfileIsolationProvider
from looplab_v2.adapters.knowledge import MarkdownWikiKnowledgeSync, SQLiteKnowledgeStore
from looplab_v2.blades import SQLiteBladeRegistry
from looplab_v2.blades.dispatcher import BladeDelivery, BladeDispatcher
from looplab_v2.blades.registry import ACCELERATOR_GATE
from looplab_v2.blades.rsi_lifecycle import RSILifecycle, RSIState, telemetry_30d
from looplab_v2.clients import cli, http_server
from looplab_v2.clients.sdk import LoopLabClient, OWNER_HEADER, Reply
from looplab_v2.clients.stdlib_mcp import MCPServer
from looplab_v2.compat_v1.shadow_compare import Arm, ArmObservation, ComputeRecord, Gate0Case, run_gate0
from looplab_v2.core import policy, state_machine
from looplab_v2.packs.builtin_blades import apply_preset, install_builtin_packs
from looplab_v2.packs.memory.lessons import DirectionAssessment, ImplementationStatus, classify_lesson
from looplab_v2.packs.novelty.graded_novelty import NoveltyIndex, NoveltyLabel, NoveltyRecord, grade_novelty
from looplab_v2.packs.trust.alpha_spending import (
    AlphaSpendingLedger, LOCKBOX_ALPHA, SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT, SealedScore,
)
from looplab_v2.packs.trust.harden import ScoringFixture, ScoringObservation, harden
from looplab_v2.packs.trust.judgebench import JudgeFixture, benchmark
from looplab_v2.packs.trust.verifier_routing import VerificationStatus, route_after_verification
from looplab_v2.port_test.contracts import CONTRACTS
from looplab_v2.port_test.runner import BUILTIN_ADAPTER_FACTORIES, run_adapter_tests
from looplab_v2.protocol import commands as c, dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError
from looplab_v2.protocol.schema_gen import mcp_tools, openapi_schema
from looplab_v2.runtime.stage_dag import StageDAG
from looplab_v2.runtime.workspace import materialize_workspace
from looplab_v2.web.app import create_app as create_web_app

from tests_v2.test_blades_engine import (
    CORPUS, OWNER as BLADE_OWNER, POLICY, UTC, _add, _bundle, _event, _replay, _validator,
)
from tests_v2.test_core_kernel import (
    CONTRACT, PROTOCOL, _claim, _experiment, _obligation, _observe, _place, _settle, _snapshot, _start,
)
from tests_v2.test_kernel_purity import CORE, PROTOCOL as PROTOCOL_SOURCES, ROOT, _forbidden_imports
from tests_v2.test_knowledge_graph import (
    ALICE, allow_sync, entity, grant, ingest, page_ids,
)


async def _assert_cpu_preflight(
    registry: SQLiteBladeRegistry, event: d.AuthorityEvent, current: d.PolicySnapshot, preset: str,
) -> None:
    """Verify CPU preflight stays off the blocking path and settles background work."""
    dispatcher = BladeDispatcher(registry)
    try:
        report = await dispatcher.dispatch(event, current, transition=ACCELERATOR_GATE,
                                           context={"preset": preset, "accelerator_count": 0})
        assert report.allowed and report.blocking_ms == 0 and not report.blocking
        assert report.background
    finally:
        await dispatcher.drain()


def test_r1_swiss_army_knife_toy_car_vs_spaceship(lab: SimpleNamespace) -> None:
    assert CORE and PROTOCOL_SOURCES
    for path in (*CORE, *PROTOCOL_SOURCES):
        package = ".".join(path.parent.relative_to(ROOT).parts)
        assert not _forbidden_imports(path.read_text(encoding="utf-8"), package), path.name
    assert {"codex", "claude", "kimi", "pi", "dsh", "antigravity"} <= set(ExecBackend().capabilities().providers)
    assert policy.PRESETS["classic-ml-fast"].prefetch_depth == 0
    assert policy.PRESETS["heavy-gpu-ddp"].prefetch_depth >= 2

    with SQLiteBladeRegistry() as builtin_registry:
        classic = install_builtin_packs(builtin_registry)
        heavy = apply_preset(builtin_registry, "heavy-gpu-ddp")
        assert not any(row.enforcement == "blocking" for row in classic)
        assert {row.blade_id for row in heavy if row.enforcement == "blocking"} >= {
            "graded-novelty", "temporal-leakage", "reward-hack-scan", "alpha-spending-gate",
        }

    with SQLiteBladeRegistry() as registry:
        lab.service.blades = registry
        for preset, count in (("classic-ml-fast", 0), ("heavy-gpu-ddp", 2)):
            assert lab.service.start(c.StartCommand(
                create_spec=c.CreateStudySpec(preset, "ranking"), domain="recsys", protocol=PROTOCOL, preset=preset,
            ), lab.owner).error is None
            revision = lab.service.status(c.StatusCommand(preset, "full"), lab.owner).revisions[0]
            current = d.PolicySnapshot(revision)
            if count == 0:
                gate = _add(registry, "pre-gpu", policy=current, actor=d.OwnerGrant(lab.owner),
                            authority_tier="authority", enforcement="blocking", blocks=[ACCELERATOR_GATE],
                            on={"events": ["attempt.snapshot_frozen"]})
            else:
                registry.activate(gate, current, d.OwnerGrant(lab.owner))
            stage = d.StageSpec("train", "fit", ("bash", "train.sh"),
                                resources=d.ResourceSpec(accelerator_count=count))
            result = _experiment(lab, preset, study=preset, stages=(stage,))
            if count:
                assert result.error.code == ErrorCode.ADMISSION_REFUSED
                claim = lab.service.next(c.NextCommand(preset, ("blade_verdict",), claim=True), lab.worker)
                obligation, = _snapshot(lab, preset).obligations
                assert not any(row.study_id == preset and row.kind == "place_stage"
                               for row in lab.authority.outbox.values())
                assert lab.service.ack(c.AckCommand(
                    obligation.obligation_id, claim.response["claim"].claim_rev, "ok",
                    obligation.envelope, {"verified": True},
                ), lab.worker).error is None
                assert _experiment(lab, preset, study=preset, stages=(stage,)).error is None
            else:
                assert result.error is None
                assert not _snapshot(lab, preset).obligations
                event = d.AuthorityEvent("pre-run", lab.owner.namespace_id, "attempt.snapshot_frozen",
                                         lab.owner.principal_id, study_id=preset, protocol_rev=1)

                asyncio.run(_assert_cpu_preflight(registry, event, current, preset))


def _transport_parity(
    lab: SimpleNamespace, http: TestClient, verb: str, arguments: d.JSONMap,
) -> dict[str, Any]:
    client = LoopLabClient(lab.service, lab.owner)
    output = StringIO()
    assert cli.main([verb, "--json", "--request", json.dumps(arguments)], client=client, stdout=output) == 0
    tool = "next" if verb == "wait" else verb
    mcp = MCPServer(client).handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    })["result"]
    response = http.post("/v1/" + tool, json=arguments)
    sdk = client.invoke(verb, arguments)
    assert response.status_code == sdk.status == 200 and not mcp["isError"], response.json()
    assert response.content == d.canonical_json(sdk.body) == output.getvalue().encode()
    assert response.content == mcp["content"][0]["text"].encode()
    return response.json()


def _assert_paired_comparison_kill_list(lab: SimpleNamespace) -> None:
    """Verify three paired losses activate a guard in the study's domain and scope."""
    for index in range(3):
        stages = _experiment(lab, f"variant-{index}", control="exp-control", intervention="drop feature",
                             config=f"config:{index}").response["stages"]
        _settle(lab, stages[0], 0.5)
        observation = next(row for row in _snapshot(lab).obligations if row.kind == "paired_comparison"
                           and row.state == d.ObligationState.PENDING)
        claimed = lab.service.next(c.NextCommand("study", ("paired_comparison",), claim=True), lab.worker)
        ack = lab.service.ack(c.AckCommand(observation.obligation_id, claimed.response["claim"].claim_rev,
                                           "ok", observation.envelope), lab.worker)
        assert ack.error is None
        guard, = _snapshot(lab).guards
        assert guard.strikes == index + 1 and guard.active == (index == 2)
    blocked = _experiment(lab, "blocked", intervention="drop feature", config="unseen")
    assert blocked.error.guard_id == guard.guard_id
    for domain, scope in (("search", "default"), ("recsys", "different")):
        assert policy.KillList.matching((guard,), "ns", domain, scope, guard.fingerprint) is None


def test_r2_state_machine_4_plus_2_meter_prefetch_kill_list(lab: SimpleNamespace) -> None:
    verbs = {"start", "submit", "ack", "finish", "next", "status"}
    schema = openapi_schema()
    assert {tool["name"] for tool in mcp_tools()} == set(c.COMMANDS) == verbs
    assert {path.rsplit("/", 1)[1] for path in schema["paths"] if path.startswith("/v1/")} >= verbs
    public = d.canonical_json((schema, mcp_tools())).lower()
    assert b"epoch" not in public and b"expected_generation" not in public
    app = http_server.create_app(lab.service, auth=http_server.HeaderAuth(owners={"fixture-owner": lab.owner}))
    with TestClient(app, headers={OWNER_HEADER: "fixture-owner"}) as http:
        def parity(verb: str, args: d.JSONMap) -> dict[str, Any]:
            return _transport_parity(lab, http, verb, args)

        assert parity("start", {"create_spec": {"study_id": "study", "task_key": "ranking"},
                                "domain": "recsys", "preset": "heavy-gpu-ddp",
                                "protocol": d.to_wire(replace(PROTOCOL, usd_cap=15, device_hours_cap=4)),
                                "idempotency_key": "start"})["response"]["study"][
            "state"] == "OPEN"
        payload = c.ExperimentPayload("exp-control", "control", "arm", CONTRACT.eval_contract_id, "source", "config",
                                      (d.StageSpec("score", "score", evaluator_ref="contract:eval"),))
        registered = parity("submit", d.to_wire(c.SubmitExperiment(
            "study", payload, idempotency_key="control", protocol_rev=1, driver_term=1,
        )))
        assert registered["response"]["attempt"]["state"] == "READY"
        stage, = _snapshot(lab).stages
        placement, launch = _place(lab, stage)
        assert _observe(lab, placement, launch, d.StageState.RUNNING).error is None
        pending = [row for row in _snapshot(lab).obligations if row.kind == "prepare_card"]
        assert len(pending) == 2 and {row.envelope.context["slot"] for row in pending} == {0, 1}
        active = parity("status", {"study_id": "study"})
        assert active["queue"]["prefetch_depth"] == active["queue"]["prefetch_queued"] == 2
        assert active["resources"]["active_slots"] == 1
        for index in range(2):
            claimed = parity("next", {"study_id": "study", "kinds": ["prepare_card"], "claim": True,
                                       "idempotency_key": f"claim-{index}"})["response"]["claim"]
            obligation = next(row for row in pending if row.obligation_id == claimed["obligation_id"])
            acked = parity("ack", {"obligation_id": obligation.obligation_id, "claim_rev": claimed["claim_rev"],
                                  "status": "ok", "envelope": d.to_wire(obligation.envelope),
                                  "payload": {"verified": True}, "idempotency_key": f"ack-{index}"})
            assert acked["response"]["obligation"]["state"] == "SATISFIED"
            card = c.CardPayload(f"prepared-{index}", f"hypothesis-{index}", prepared=True)
            prepared = lab.service.submit(c.SubmitCard("study", card), lab.owner)
            assert prepared.response["card"].state == d.CardState.PREPARED
        assert parity("status", {"study_id": "study"})["queue"]["prepared_cards"] == 2
        artifact = lab.artifacts.put(d.BlobPut(), [b"control predictions"], lab.runner).ref
        proof = d.ReleaseProof(stage.invocation_key, placement.fence, "fixture:tree-exited", tree_terminated=True)
        evidence = d.StageEvidence(d.MeasurementValidity.VALID_PROTECTED, {"score": 0.8}, (artifact,), "control:score")
        assert _observe(lab, placement, launch, d.StageState.SUCCEEDED, proof=proof, evidence=evidence).error is None

        _assert_paired_comparison_kill_list(lab)

        meter = parity("status", {"study_id": "study"})
        assert len(d.canonical_json(meter)) <= 2048
        assert {"science", "guards", "resources", "resumable"} <= meter.keys()
        assert meter["resources"]["usd_cap"] == 15 and meter["resources"]["gpu_h_cap"] == 4
        assert "alpha_remaining" in meter["science"]
        assert meter["science"]["best"]["id"] == "control"
        assert meter["guards"]["kill_list_active"] == 1
        completed = parity("finish", {"study_id": "study", "intent": "complete", "idempotency_key": "finish",
                                      "summary": "Acceptance complete", "fact_refs": [],
                                      "protocol_rev": 1, "driver_term": 1})
        assert completed["response"]["study"]["state"] == "COMPLETED"
        assert parity("wait", {"targets": ["study"], "timeout_s": 0})["timed_out"] is False
    assert d.StudyState.COMPLETED != d.StudyState.ABORTED
    assert len({d.AttemptState.FAILED, d.AttemptState.CRASHED, d.AttemptState.SUPERSEDED,
                d.AttemptState.CANCELLED, d.AttemptState.SUCCEEDED}) == 5


def test_r2_scheduler_places_cpu_single_device_two_gangs_full_gang_and_tpu(tmp_path: Path) -> None:
    pool = d.PoolRef("acceptance")
    colocated = SimulatedAcceleratorProvider(count=4, group_sizes=(2, 2), slurm_partition="batch")
    with closing(GangResourceAllocator(colocated, database=tmp_path / "leases.sqlite",
                                       store_incarnation=lambda: "fixture")) as allocator:
        def reserve(request: d.ResourceSpec, key: str) -> d.ReservationReceipt:
            plan = allocator.plan(request, allocator.inventory(pool))
            assert isinstance(plan, d.AllocationPlan)
            return allocator.reserve(plan, d.ActionKey(key))

        def release(reservation: d.ReservationReceipt, key: str) -> None:
            fence = d.ExecutionFence("fixture", 1)
            allocator.bind_execution(reservation.ref, key, fence)
            proof = d.ReleaseProof(key, fence, "fixture:no-launch", never_spawned=True)
            assert allocator.release(reservation.ref, proof).released

        cpu = reserve(d.ResourceSpec(cpu_cores=2), "cpu")
        assert not allocator.leased_devices(cpu.ref)
        release(cpu, "cpu")
        for width, jobs in ((1, 4), (2, 2)):
            ids = [f"gpu-{width}-{index}" for index in range(jobs)]
            request = d.ResourceSpec(accelerator_count=width, gang=width, slurm_partition="batch")
            reservations = [reserve(request, key) for key in ids]
            leased = [device["id"] for row in reservations for device in allocator.leased_devices(row.ref)]
            assert len(leased) == len(set(leased)) == 4
            assert isinstance(allocator.plan(request, allocator.inventory(pool)), d.NoPlacement)
            for reservation, key in zip(reservations, ids, strict=True):
                release(reservation, key)
        full = reserve(d.ResourceSpec(topology="2+2 DDP"), "full")
        assert Counter(row["group"] for row in allocator.leased_devices(full.ref)) == {"group-0": 2, "group-1": 2}
        release(full, "full")

    tpu = SimulatedAcceleratorProvider(AcceleratorVendor.GOOGLE_TPU, count=2, tpu_slice="slice-fixture")
    with closing(GangResourceAllocator(tpu)) as allocator:
        request = d.ResourceSpec(accelerator_vendor="tpu", accelerator_count=2, tpu_slice="slice-fixture")
        placement = allocator.plan(request, allocator.inventory(pool))
        assert isinstance(placement, d.AllocationPlan)
        reservation = allocator.reserve(placement, d.ActionKey("tpu"))
        assert [row["tpu_slice"] for row in allocator.leased_devices(reservation.ref)] == ["slice-fixture"] * 2
        missing_slice = allocator.plan(replace(request, tpu_slice="missing"), allocator.inventory(pool))
        assert isinstance(missing_slice, d.NoPlacement)


def test_r3_dual_contour_operator_never_blocked_vs_isolated(
    lab: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _start(lab)
    driver = lab.service.start(c.StartCommand(study_id="study", takeover=True), lab.driver).response["driver"]
    old_attempt = _experiment(lab, "pinned").response["attempt"]
    obligation = _obligation(lab)
    claim = _claim(lab)
    current = lab.service.submit(c.SubmitAmend("study", c.AmendPayload(
        "adjust study", replace(PROTOCOL, usd_cap=1), guidance=d.AgentGuidanceDial.STRICT,
    ), driver_term=1), lab.owner)
    assert current.error is None
    snapshot = _snapshot(lab)
    assert snapshot.studies[0].protocol_rev == 2 and snapshot.studies[0].driver_term == driver.driver_term
    assert snapshot.studies[0].guidance_dial == d.AgentGuidanceDial.STRICT
    assert snapshot.attempts[0].protocol_rev == old_attempt.protocol_rev == 1
    assert lab.service.ack(c.AckCommand(obligation.obligation_id, claim.claim_rev, "ok", obligation.envelope,
                                       {"verified": True}), lab.worker).error is None
    with pytest.raises(ProtocolError) as forbidden:
        lab.service.submit(c.SubmitAmend("study", c.AmendPayload("worker change")), lab.worker)
    assert forbidden.value.http_status == 403

    lab.service.isolation = ProfileIsolationProvider()
    isolated = c.StartCommand(create_spec=c.CreateStudySpec("locked", "task"), domain="recsys", mode="isolated",
                               protocol=replace(PROTOCOL, isolation_minimum=d.IsolationContour.L2_BLIND_VAULT))
    refused = lab.service.start(isolated, lab.owner)
    assert refused.http_status == 412 and refused.error.code == ErrorCode.ISOLATION_UNENFORCEABLE
    assert not lab.authority.snapshot(d.AuthorityQuery(lab.owner.namespace_id, "locked"), lab.owner).studies

    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=source, check=True)
    (source / "train.sh").write_text("printf 'training\\n'\n", encoding="utf-8")
    monkeypatch.delenv("LOOPLAB_ISOLATION_FACTORY", raising=False)
    output = StringIO()
    run = tmp_path / "isolated"
    assert cli.main(["run", "--study-id", "study", "--isolated", "--cmd", "bash train.sh", "--json",
                     "--workspace", str(source), "--run-dir", str(run)],
                    client=LoopLabClient(lab.service, lab.owner), stdout=output) == 1
    assert json.loads(output.getvalue())["code"] == ErrorCode.ISOLATION_UNENFORCEABLE
    assert not run.exists()

    def git_bytes() -> dict[Path, bytes]:
        git = source / ".git"
        return {file.relative_to(git): sha256(file.read_bytes()).digest()
                for file in git.rglob("*") if file.is_file()}

    before = git_bytes()
    workspace = materialize_workspace(source, "attempt", root=tmp_path / "worktrees")
    assert (workspace.path / "train.sh").read_bytes() == (source / "train.sh").read_bytes()
    assert git_bytes() == before


def test_r4_hexagonal_8_ports_and_contract_test_kit(tmp_path: Path) -> None:
    expected = {
        ("authority", "sqlite"), ("authority", "postgres"), ("knowledge", "sqlite"),
        ("knowledge_sync", "markdown"), ("artifacts", "local-cas"), ("compute", "local"),
        ("allocator", "gang"), ("isolation", "profiles"), ("agents", "exec"), ("waves", "pool"),
        ("delivery", "mlflow"), ("delivery", "outbox"), ("blades", "sqlite"),
    }
    assert expected <= BUILTIN_ADAPTER_FACTORIES.keys()
    components = set()
    for port, adapter in sorted(expected):
        report = run_adapter_tests(port, adapter)
        assert report.passed and {case.status for case in report.cases} == {"pass"}, report.summary
        components.update(case.component for case in report.cases)
    assert len(CONTRACTS) == 8
    assert components == {component.protocol.__name__ for family in CONTRACTS.values() for component in family}

    parquet = ParquetStore(LocalCASArtifactStore(tmp_path / "predictions"))
    rows = [{"query_id": name, "cluster_id": "cluster", "cohort": cohort, "weight": 1.0,
             "eligible": True, "metric_name": "score", "value": 0.8}
            for name, cohort in (("x", "head"), ("y", "tail"))]
    binding = {"expected_row_ids": ["x", "y"], "expected_cohorts": ["head", "tail"],
               "release_id": "fixture", "scorer_closure_sha256": sha256(b"scorer").hexdigest(),
               "attempt_id": "attempt", "access": d.AccessContext("owner", "research", role="owner")}
    sealed = parquet.write_per_query(rows, **binding)
    assert parquet.read_per_query(sealed, **binding)["query_id"].to_pylist() == ["x", "y"]
    with pytest.raises(ArtifactIntegrityError, match="alignment"):
        parquet.read_per_query(sealed, **{**binding, "expected_row_ids": ["y", "x"]})

    for path in (*CORE, *PROTOCOL_SOURCES):
        source = path.read_text(encoding="utf-8")
        assert "CUDA_VISIBLE_DEVICES" not in source, path.name
        assert not any(isinstance(node, ast.Call) and
                       ((isinstance(node.func, ast.Name) and node.func.id == "eval") or
                        (isinstance(node.func, ast.Attribute) and node.func.attr == "eval"))
                       for node in ast.walk(ast.parse(source))), path.name
    paths = [tmp_path / f"{name}.sqlite" for name in ("authority", "knowledge", "blades")]
    SQLiteAuthorityStore(paths[0], volatile_demo=True)
    with SQLiteKnowledgeStore(paths[1]), SQLiteBladeRegistry(paths[2]):
        for path in paths:
            with closing(sqlite3.connect(path)) as db:
                tables = db.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'table' AND sql IS NOT NULL")
                schemas = dict(tables)
                for name, schema in schemas.items():
                    # The accounting journal has a closed reserve/settle/release lifecycle.
                    if name != "budget_entries":
                        assert not re.search(r"CHECK\s*\(\s*(?:\w*kind\w*|type_id)\s+IN\s*\(", schema, re.I), name
                assert any("REFERENCES" in schema for schema in schemas.values())


def test_r5_cross_domain_kg_global_concept_and_first_class_problem(tmp_path: Path) -> None:
    with SQLiteKnowledgeStore(tmp_path / "knowledge.sqlite") as store:
        domains = ("recsys", "search", "embeddings")
        concept = "shared-validation"
        rows = [grant(), grant("reviewer", policy="private"), entity("Concept", concept, body="shared term")]
        for domain in domains:
            rows.extend(entity("Experiment", f"{domain}:{index}", domain_ids=[domain], concept_ids=[concept])
                        for index in range(342))
        rows.append(entity("Experiment", "private-arm", body="shared term private cue",
                           domain_ids=["search"], concept_ids=[concept], acl_policy_id="private"))
        ingest(store, *rows)
        statements = []
        store._db.set_trace_callback(statements.append)
        try:
            page = store.query_cross_domain_concept(concept, ALICE)
        finally:
            store._db.set_trace_callback(None)
        assert Counter(row["domain_ids"][0] for row in page.items) == dict.fromkeys(domains, 342)
        assert sum(stmt.lstrip().startswith(("SELECT", "WITH")) for stmt in statements) == 1
        assert page.next_cursor is None and "private-arm" not in page_ids(page)
        assert not store.search(d.RetrievalQuery("research", "private cue", limit=1), ALICE).items

        study = d.Study("ranking", "research", "recsys", "ranking")
        experiment = d.Experiment("arm", study.study_id, "treatment", CONTRACT, 1)
        attempt = d.Attempt("run", experiment.experiment_id, study.study_id, 1, 1, "source", "cfg",
                            implementation_assessment=d.ImplementationAssessment.DEFECTIVE_IMPL,
                            evidence_refs=("reproduced",))
        effects = classify_lesson(study, experiment, attempt, evidence_ref="reproduced")
        assert effects.lesson.direction_assessment == DirectionAssessment.UNTESTED_DUE_TO_IMPL
        assert effects.lesson.implementation_status == ImplementationStatus.REFUTED_DESIGN_INSTANCE
        assert effects.direction_strike is None and effects.problem.evidence_refs == ("reproduced",)

        problem = d.Problem("research", "fixture-regression", "Pass fresh checks", question_ids=("review",))
        ingest(store, ("problem.recorded", {"problem": problem}, study.study_id),
               entity("Question", "review", title="Why did the fixture regress?"))
        assert not store.proven_problems(d.GraphQuery("research"), ALICE).items
        with pytest.raises(ProtocolError):
            state_machine.transition_problem(problem, d.ProblemState.PROVEN)
        proven = state_machine.transition_problem(problem, d.ProblemState.PROVEN, evidence_ref="reproduced")
        ingest(store, ("problem.transitioned", {"problem": proven}, study.study_id))
        assert page_ids(store.proven_problems(d.GraphQuery("research"), ALICE)) == [problem.problem_id]
        linked = store.query(d.GraphQuery("research", problem.problem_id), ALICE)
        assert {(edge["source_id"], edge["target_id"]) for edge in linked.edges} == {
            (problem.problem_id, "review"), ("review", problem.problem_id),
        }
        partial = state_machine.transition_problem(proven, d.ProblemState.PARTIALLY_MITIGATED, evidence_ref="partial")
        resolved = state_machine.transition_problem(partial, d.ProblemState.RESOLVED, evidence_ref="fresh",
                                                    criteria_met=True)
        ingest(store, ("problem.transitioned", {"problem": partial}, study.study_id),
               ("problem.transitioned", {"problem": resolved, "criteria_met": True}, study.study_id))
        assert not store.proven_problems(d.GraphQuery("research"), ALICE).items
        saved = next(row for row in store.query(d.GraphQuery("research", problem.problem_id), ALICE).items
                     if row["type_id"] == "Problem")
        assert saved["payload"]["state"] == "RESOLVED"
        assert set(saved["payload"]["evidence_refs"]) == {"reproduced", "partial", "fresh"}

        allow_sync(store)
        wiki = tmp_path / "wiki"
        target = d.PublicationTarget("obsidian", "validation.md", "research")
        with MarkdownWikiKnowledgeSync(wiki, store, ALICE) as sync:
            pushed = sync.push(d.EditorialBatch((sync.export_intent(concept, target),)), d.ActionKey("export"))
            path = wiki / target.remote_id
            content = path.read_text(encoding="utf-8")
            assert "shared term" in content and pushed.revisions == (sync.readback(target),)
            path.write_text(content.replace("shared term", "revised term"), encoding="utf-8")
            assert sync.import_revision(sync.readback(target)) is None
            assert store.search(d.RetrievalQuery("research", "revised term"), ALICE).items[0]["entity_id"] == concept


def test_r6_event_cron_blades_3_shelf_director_and_rsi(lab: SimpleNamespace) -> None:
    expression = 'blocking_if("accelerator_count >= 2 and estimated_usd > 0")'
    assert policy.is_blocking(expression, {"accelerator_count": 2, "estimated_usd": 1})
    assert not policy.is_blocking(expression, {"accelerator_count": 1, "estimated_usd": 1})
    for source in ("eval('1')", "__import__('json')"):
        with pytest.raises(ProtocolError) as rejected:
            policy.compile_blocking_if(source)
        assert rejected.value.code == ErrorCode.INVALID_REQUEST

    with SQLiteBladeRegistry() as registry:
        seen = []

        def publisher(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
            seen.append(envelope.context["event_type"])
            return d.AcceptanceReceipt(True, "fixture:draft")

        registry.register_kind("certification-publisher", "fixture:schema", BLADE_OWNER)
        _add(registry, "publication", publisher, kind="certification-publisher", on={
            "events": ["study.started", "study.completed"], "cron": "1 12 * * 2",
        })
        _add(registry, "analysis", enforcement="advisory")
        _add(registry, "cycle-input", on={"events": ["first"]}, emits=["second"])
        with pytest.raises(ProtocolError, match="event cycle"):
            registry.install(_bundle("cycle-output", on={"events": ["second"]}, emits=["first"]), BLADE_OWNER)

        async def dispatch() -> None:
            dispatcher = BladeDispatcher(registry, utcnow=lambda: UTC)
            pre = await dispatcher.dispatch(_event("begin"), POLICY)
            duplicate = await dispatcher.dispatch(_event("begin"), POLICY)
            assert pre.allowed and pre.blocking_ms == 0
            assert duplicate.background == pre.background or duplicate.background == ()
            await dispatcher.drain()
            assert seen == ["study.started"]
            await dispatcher.tick(POLICY, namespace_id="test", now=UTC + timedelta(minutes=1),
                                  study_started_at=UTC, settled_nodes=0)
            await dispatcher.drain()
            assert len(seen) == 2 and "cron" in seen[-1]
            await dispatcher.dispatch(_event("finished", "run_finished", payload={"outcome": "COMPLETED"}), POLICY)
            await dispatcher.drain()
            assert seen[-1] == "study.completed"
            dropped = await dispatcher.dispatch(_event("too-deep", depth=dispatcher.max_hop_depth + 1), POLICY)
            assert dropped.dropped == "hop_depth"
            await dispatcher.drain()
            assert len(seen) == 3

        asyncio.run(dispatch())
        review = RSILifecycle(registry, utcnow=lambda: UTC)
        revision = registry.install(_bundle(
            "learned-gate", origin={"type": "rsi_proposal", "ref": "problem:fixture"},
            authority_tier="authority", blocks=[ACCELERATOR_GATE], enforcement="blocking",
        ), BLADE_OWNER)
        registry.bind_runner(revision, _validator, BLADE_OWNER)
        selection = revision.selection
        assert review.selftest(selection, CORPUS, BLADE_OWNER).passed
        assert review.shadow(selection, _replay("history"), BLADE_OWNER).passed
        assert registry.revision(selection).lifecycle == RSIState.SHADOW
        registry.activate(selection, POLICY, BLADE_OWNER, enforcement="async")
        assert review.advise(selection, _replay("holdout"), BLADE_OWNER).passed
        assert registry.revision(selection).lifecycle == RSIState.ADVISORY
        assert review.promote_blocking(selection, _replay("canary"), BLADE_OWNER).passed
        assert registry.revision(selection).lifecycle == RSIState.BLOCKING
        assert telemetry_30d(registry, selection, UTC).caught == 3

        _assert_blade_pipeline(lab, registry)
        assert review.retire(selection, BLADE_OWNER).lifecycle == RSIState.RETIRED


def _assert_blade_pipeline(lab: SimpleNamespace, registry: SQLiteBladeRegistry) -> None:
    """Check shelf ordering and policy changes through the web-backed CLI."""
    _start(lab)
    lab.service.blades = registry
    pinned = d.PolicySnapshot(_snapshot(lab).revisions[0])
    owner = d.OwnerGrant(lab.owner)
    gate = _add(registry, "production-gate", actor=owner, policy=pinned, authority_tier="authority",
                blocks=[ACCELERATOR_GATE], enforcement="blocking")
    advisor = _add(registry, "production-advisor", actor=owner, policy=pinned, enforcement="advisory")
    background = _add(registry, "production-background", actor=owner, policy=pinned)
    names = ["Blocking Gates", "Advisory", "Parallel Background & Cron"]
    app = create_web_app(lab.service, auth=http_server.HeaderAuth(owners={"fixture": lab.owner}))
    with TestClient(app, headers={OWNER_HEADER: "fixture"}) as http:
        class LocalHTTP:
            def request(self, method: str, path: str, arguments: d.JSONMap | None = None) -> Reply:
                response = http.request(method, path, json=arguments)
                return Reply(response.status_code, response.json())

        client = LoopLabClient()
        client.http = LocalHTTP()
        output = StringIO()
        assert cli.main(["pipeline", "--study-id", "study", "--json"], client=client, stdout=output) == 0
        shelves = json.loads(output.getvalue())["shelves"]
        assert [shelf["name"] for shelf in shelves] == names
        assert [selection.blade_id for selection in (gate, advisor, background)] == [
            shelf["blades"][0]["id"] for shelf in shelves
        ]
        changed = StringIO()
        assert cli.main(["pipeline", "--study-id", "study", "set", gate.blade_id, "off", "--json"],
                        client=client, stdout=changed) == 0, changed.getvalue()
        assert json.loads(changed.getvalue())["enforcement"] == "off"


def _exercise_wave(tmp_path: Path) -> None:
    task = tmp_path / "agent.py"
    task.write_text("""import json, pathlib, sys, time
directory = pathlib.Path(sys.argv[1])
request = json.load(sys.stdin)
marker = directory / request['slot']
if request['retry'] and not marker.exists():
    marker.touch()
    print('HTTP 429', file=sys.stderr)
    sys.exit(75)
if request['hang']:
    marker.touch()
    time.sleep(20)
print(json.dumps(request))
""", encoding="utf-8")
    config = tmp_path / "backends.yaml"
    providers = ("external-a", "external-b")
    config.write_text(json.dumps({"backends": {
        name: {"command": [sys.executable, str(task), str(tmp_path)], "family": name, "models": ["fixture"]}
        for name in providers
    }}), encoding="utf-8")
    pool = WorkerPool(ExecBackend(BackendRegistry.from_yaml([config])),
                      provider_limits=dict.fromkeys(providers, 6), min_families=2, finish_on_quorum=False,
                      initial_backoff_s=0.01, available_memory=lambda: 2 * 1024**3)
    claim = d.ClaimToken("wave", 1, "fixture", datetime.now(timezone.utc) + timedelta(seconds=30),
                         "fixture-session", "research")
    invocations = []
    for provider in providers:
        for i in range(6):
            slot = f"{provider}-{i}"
            prompt = json.dumps({"slot": slot, "retry": i == 1, "hang": i == 5})
            envelope = d.TaskEnvelope(claim.obligation_id, d.content_digest(prompt), 1, "research", {"prompt": prompt})
            invocations.append(d.AgentInvocation(envelope, provider, "fixture", claim, 1.5))
    order = d.WaveOrder("heterogeneous", tuple(invocations), 8)
    wave = pool.dispatch(order, d.ActionKey("wave"))
    receipt = pool.wait(wave, timeout=8)
    assert receipt.state == "SUCCEEDED" and receipt.manifest_ref
    assert Counter(row.state for row in receipt.observations) == {"SUCCEEDED": 10, "TIMED_OUT": 2}
    manifest = pool.manifest(wave)
    assert Counter(row.family for row in manifest.members) == dict.fromkeys(providers, 6)
    assert {row.slot for row in manifest.members if row.attempts == 2} == {1, 7}
    assert all((tmp_path / f"{provider}-5").exists() for provider in providers)


def test_r7_unpacked_v1_packs_synergy_and_alpha_spending(tmp_path: Path) -> None:
    reference = NoveltyRecord("previous", "scope", "original", "same", {"depth": 2}, ("concept",))
    candidate = replace(reference, experiment_id="candidate", code_closure_digest="new-code")
    grade = grade_novelty(candidate, NoveltyIndex((reference,)))
    assert grade.label == NoveltyLabel.DIFFERENT_IMPLEMENTATION and not grade.duplicate
    assert route_after_verification(None) is VerificationStatus.NOT_RUN

    # A toy sign validation regression supplies data-only negative and positive fixtures.
    cases = (ScoringFixture("negative", {"label": -1}, False), ScoringFixture("positive", {"label": 1}, True))
    outcome = harden("research", "fixture-scorer", lambda _: ScoringObservation(True),
                     lambda row: ScoringObservation(row["label"] > 0), cases[:1], cases[1:])
    problem, = outcome.problems
    assert problem.state == d.ProblemState.PROVEN and problem.evidence_refs == (outcome.evidence_ref,)
    assert outcome.fix_report.passed
    assert (outcome.fix_report.positive_count, outcome.fix_report.negative_count) == (1, 1)
    with SQLiteKnowledgeStore() as store:
        suspected = replace(problem, state=d.ProblemState.SUSPECTED, evidence_refs=())
        ingest(store, grant(), ("problem.recorded", {"problem": suspected}, None),
               ("problem.transitioned", {"problem": problem}, None))
        assert page_ids(store.proven_problems(d.GraphQuery("research"), ALICE)) == [problem.problem_id]
    held_back = (JudgeFixture("holdout-negative", {"label": -3}, True),
                 JudgeFixture("holdout-positive", {"label": 4}, False))
    judged = benchmark(held_back, {"fixed": lambda row: row["label"] < 0})
    assert judged.scores["fixed"].precision == judged.scores["fixed"].recall == 1.0

    ledger = AlphaSpendingLedger(tmp_path / "alpha.sqlite", "ranking")
    partitions = [f"fold-{i}" for i in range(5)]
    for name, members in (("development", ["dev"]), ("confirmatory", partitions), ("lockbox", ["fresh"])):
        ledger.register_release(d.DatasetRelease(name, sha256(name.encode()).hexdigest(), f"split:{name}"),
                                name, members)
    schedule = tuple(map(Decimal, ("0.011", "0.004", "0.004", "0.003", "0.003")))
    assert schedule == SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT
    assert sum(schedule) == LOCKBOX_ALPHA == Decimal("0.025")
    for index, (partition, alpha) in enumerate(zip(partitions, schedule, strict=True)):
        wave = f"wave-{index}"
        assert ledger.open_wave(wave, "confirmatory", ["a", "b"], [partition]) == alpha
        embargoed, budget = ledger.wave_view(wave), ledger.published_budget()
        assert embargoed.state == "EMBARGOED" and not embargoed.slots and embargoed.alpha is None
        ledger.settle_slot(wave, "a", SealedScore(0.7, 0.001))
        assert ledger.wave_view(wave) == embargoed and ledger.published_budget() == budget
        with pytest.raises(ProtocolError) as blocked:
            ledger.score_lockbox("lockbox", "a", lambda: pytest.fail("reader ran during embargo"))
        assert blocked.value.code == ErrorCode.EMBARGO_ACTIVE
        ledger.settle_slot(wave, "b", None)
        assert ledger.wave_view(wave).state == "RELEASED"
    assert ledger.published_budget().confirmatory_spent == Decimal("0.025")
    lockbox = ledger.score_lockbox("lockbox", "a", lambda: SealedScore(0.8, 0.01))
    assert lockbox.alpha == "0.025" and lockbox.slots[0].rejected
    with pytest.raises(ProtocolError) as exhausted:
        ledger.score_lockbox("lockbox", "a", lambda: pytest.fail("one-shot reader ran twice"))
    assert exhausted.value.code == ErrorCode.LOCKBOX_EXHAUSTED
    _exercise_wave(tmp_path)


def test_r7_builtin_event_delivery_feeds_implementation_lessons_into_memora() -> None:
    namespace = ALICE.namespace_id
    revision = d.ProtocolRevision("lesson-study", 1, "measurement", "admission")
    pinned = d.PolicySnapshot(revision)
    owner = d.OwnerGrant(d.AccessContext("operator", namespace, role="owner"))
    study = d.Study(revision.study_id, namespace, "recsys", "ranking")
    experiment = d.Experiment("fixture-arm", study.study_id, "treatment", CONTRACT, 1)
    attempt = d.Attempt("fixture-attempt", experiment.experiment_id, study.study_id, 1, 1, "source", "cfg",
                        implementation_assessment=d.ImplementationAssessment.DEFECTIVE_IMPL,
                        evidence_refs=("fixture:evidence",))
    finding = d.AuthorityEvent("classified", namespace, "implementation.assessed", "judge", {
        "study": study, "experiment": experiment, "attempt": attempt, "evidence_ref": "fixture:evidence",
        "acl_policy_id": "default",
    }, study.study_id, 1)

    async def dispatch(registry: SQLiteBladeRegistry) -> dict[str, BladeDelivery]:
        dispatcher = BladeDispatcher(registry)
        reports = await dispatcher.dispatch(finding, pinned)
        assert reports.allowed and not reports.blocking
        return {delivery.selection.blade_id: delivery for delivery in await dispatcher.drain()}

    with SQLiteBladeRegistry() as registry:
        install_builtin_packs(registry, policy=pinned, actor=owner)
        deliveries = asyncio.run(dispatch(registry))
    lesson, problem = deliveries["lesson-distiller"].emitted
    assert lesson.event_type == "lesson.recorded"
    assert lesson.payload["lesson"]["implementation_status"] == "REFUTED_DESIGN_INSTANCE"
    assert lesson.payload["lesson"]["direction_assessment"] == "UNTESTED_DUE_TO_IMPL"
    assert problem.event_type == "problem.recorded" and problem.payload["problem"]["state"] == "PROVEN"
    indexed = deliveries["memora-index"]
    assert indexed.event_id == lesson.event_id and indexed.correlation_id == finding.event_id
    assert indexed.receipt.accepted and "refuted" in indexed.receipt.payload["memora_cues"]
    with SQLiteKnowledgeStore() as store:
        ingest(store, grant(), (lesson.event_type, lesson.payload, study.study_id))
        rows = store.query(d.GraphQuery(namespace, type_ids=("Lesson",)), ALICE).items
        assert [row["entity_id"] for row in rows] == [lesson.payload["lesson"]["lesson_id"]]
        assert rows[0]["payload"]["implementation_status"] == "REFUTED_DESIGN_INSTANCE"


def _write_stage_workload(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Build the Bash workload and its stage manifest for the resume scenario."""
    source = tmp_path / "source"
    source.mkdir()
    counter = tmp_path / "trained"
    scripts = {
        "prep": 'printf features > features',
        "train": """ll() { "$FIXTURE_PYTHON" -m looplab_v2.clients.cli "$@"; }
ll stage begin train
test "$(cat "$LOOPLAB_STAGE_DIR/inputs/features")" = features
printf "fit\\n" >> "$COUNTER"
printf weights > weights
ll stage checkpoint weights --step 1
printf '{"weights":"weights"}' > outputs.json
ll stage done train --outputs outputs.json
""",
        "eval": 'test "$(cat "$LOOPLAB_STAGE_DIR/inputs/weights")" = weights\nprintf \'{"score":0.8}\' > metrics.json',
        "raw": 'printf \'{"score":0.8}\' > "${LOOPLAB_METRICS_PATH:-metrics.json}"',
    }
    for name, script in scripts.items():
        (source / f"{name}.sh").write_text(f"set -eu\n{script}\n", encoding="utf-8")
    manifest = tmp_path / "stages.yaml"
    manifest.write_text("""
api_version: looplab.stages/v1
stages:
  - {id: prep, role: prepare, run: {argv: [bash, prep.sh]}, outputs: {features: features}}
  - id: train
    role: fit
    needs: [prep]
    run: {argv: [bash, train.sh]}
    inputs: {features: 'stage:prep/features'}
    outputs: {weights: weights}
  - id: eval
    role: score
    needs: [train]
    run: {argv: [bash, eval.sh]}
    inputs: {weights: 'stage:train/weights'}
    outputs: {metrics: metrics.json}
""", encoding="utf-8")
    return source, counter, manifest


def test_r8_freehand_bash_stage_dag_resume_and_adopt(
    lab: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, counter, manifest = _write_stage_workload(tmp_path)
    _start(lab)
    monkeypatch.chdir(source)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    client = LoopLabClient(lab.service, lab.owner)
    registered = StringIO()
    assert cli.main(["submit", "study", "--cmd", "bash train.sh", "--idempotency-key", "shell", "--json"],
                    client=client, stdout=registered) == 0, registered.getvalue()
    [stage] = json.loads(registered.getvalue())["response"]["stages"]
    assert stage["spec"]["argv"] == ["bash", "-c", "bash train.sh"]
    shell = (sys.executable, "-m", "looplab_v2.clients.cli")
    stages = (*shell, "stage", "run", "--stages", str(manifest), "--workspace", str(source),
              "--cache-dir", str(tmp_path / "cache"), "--env", f"COUNTER={counter}",
              "--env", f"FIXTURE_PYTHON={sys.executable}", "--env", f"PYTHONPATH={ROOT}")

    def command_json(args: Sequence[str]) -> dict[str, Any]:
        return json.loads(subprocess.check_output(args, timeout=20))

    first = command_json((*stages, "--run-dir", str(tmp_path / "first")))
    resumed = command_json((*stages, "--run-dir", str(tmp_path / "resumed"),
                            "--resume-of", "first", "--resume-from", "eval"))
    assert {row["state"] for row in first.values()} == {"SUCCEEDED"}
    assert resumed["prep"]["state"] == resumed["train"]["state"] == "REUSED"
    assert resumed["eval"]["state"] == "SUCCEEDED"
    assert resumed["train"]["output_manifest_ref"] == first["train"]["output_manifest_ref"]
    assert counter.read_text(encoding="utf-8").splitlines() == ["fit"]
    markers = tmp_path / "first/stages/train/markers/train"
    assert json.loads((markers / "begin.json").read_bytes())["stage_id"] == "train"
    assert json.loads((markers / "checkpoints/1.json").read_bytes())["manifest"]
    assert json.loads((markers / "done.json").read_bytes())["manifest"]
    assert json.loads((tmp_path / "resumed/stages/eval/work/metrics.json").read_bytes()) == {"score": 0.8}

    wrapped = command_json((*shell, "wrap", "--run-dir", str(tmp_path / "wrapped"),
                            "--", "bash", str(source / "raw.sh")))
    raw = tmp_path / "unmanaged"
    raw.mkdir()
    subprocess.run(["bash", str(source / "raw.sh")], cwd=raw, check=True, timeout=10)
    original = (raw / "metrics.json").read_bytes()
    adopted = command_json((*shell, "adopt", str(raw), "--store", str(tmp_path / "cas")))
    assert wrapped["metrics"] == adopted["metrics"] == {"score": 0.8}
    assert wrapped["provenance_level"] == "WRAPPED_OBSERVED"
    assert adopted["provenance_level"] == "UNMANAGED_ADOPTED"
    assert adopted["measurement_validity"] == "UNVERIFIED_SELF_REPORTED"
    assert (raw / "metrics.json").read_bytes() == original
    lab.service.artifacts = LocalCASArtifactStore(tmp_path / "state" / "artifacts")
    attempt_ids = []
    for _ in range(2):
        reconciled = StringIO()
        assert cli.main(["adopt", str(raw), "--study-id", "study"], client=client, stdout=reconciled) == 0, (
            reconciled.getvalue()
        )
        attempt = json.loads(reconciled.getvalue())["submission"]["response"]["attempt"]
        assert attempt["measurement_validity"] == "UNVERIFIED_SELF_REPORTED"
        attempt_ids.append(attempt["attempt_id"])
    assert len(set(attempt_ids)) == 1
    assert client.status(study_id="study")["science"]["attempts"] == 2  # Staged submission and adopted bash.
    assert (raw / "metrics.json").read_bytes() == original
    guide = subprocess.check_output((*shell, "guide"), text=True, timeout=10)
    assert 200 <= len(guide.split()) <= 400
    assert all(token in guide for token in ("bash", "ll wrap", "ll adopt", "ll finish", "ll stage checkpoint"))
    assert set(d.AgentGuidanceDial) == {"freehand", "advisory", "strict"}
    assert "strict" in subprocess.check_output((*shell, "guide", "--guidance", "strict"), text=True, timeout=10).lower()


def test_r8_gate0_measures_matched_cpu_work_and_lost_reply(
    tmp_path: Path, record_property: Callable[[str, object], None],
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    work = source / "work.sh"
    work.write_text("""set -eu
"$PYTHON" -c 'import hashlib, sys
print(hashlib.pbkdf2_hmac("sha256", b"fixture", b"input", int(sys.argv[1])).hex())' "$ITERATIONS" > fingerprint
printf fit >> "$COUNTER"
""", encoding="utf-8")

    def arm(managed: bool) -> Arm:
        def run(case: Gate0Case, root: Path) -> ArmObservation:
            # One substantive, identical CPU task in both healthy arms. The cheap
            # fault arm exercises a lost reply without adding load to the timing sample.
            iterations = "1000" if case.fault else "4500000"
            counter = root / "executions"
            env = {"COUNTER": str(counter), "PYTHON": sys.executable, "ITERATIONS": iterations}
            expected = pbkdf2_hmac("sha256", b"fixture", b"input", int(iterations)).hex()
            executions = []
            stage = d.StageSpec("fit", "fit", ("bash", "work.sh"), outputs={"proof": "fingerprint"})
            score = d.StageSpec("score", "score", ("bash", "-c", 'test -s "$LOOPLAB_STAGE_DIR/inputs/proof"'),
                                needs=("fit",), inputs={"proof": "stage:fit/proof"})
            started = perf_counter()
            repeats = 2 if case.fault else 1
            if managed:
                dag = StageDAG((stage, score), cache_dir=root / "cache")
                for i in range(repeats):
                    before = perf_counter()
                    path = root / f"attempt-{i}"
                    resume = {"resume_of": "attempt-0", "resume_from": "score"} if i else {}
                    results = dag.run(source, path, env=env, **resume)
                    assert results["score"].state == d.StageState.SUCCEEDED
                    result = results["fit"]
                    if result.state == d.StageState.SUCCEEDED:
                        executions.append(ComputeRecord("fit", str(i), perf_counter() - before))
                    else:
                        assert result.state == d.StageState.REUSED
                produced = (root / "attempt-0/stages/fit/work/fingerprint").read_text().strip()
            else:
                for i in range(repeats):
                    before = perf_counter()
                    subprocess.run(("bash", str(work)), cwd=root, env={**environ, **env}, check=True, timeout=20)
                    subprocess.run(("bash", "-c", "test -s fingerprint"), cwd=root, check=True, timeout=10)
                    executions.append(ComputeRecord("fit", str(i), perf_counter() - before))
                produced = (root / "fingerprint").read_text().strip()
            elapsed = perf_counter() - started
            assert produced == expected and counter.read_text() == "fit" * len(executions)
            # Model the raw caller treating a duplicated receipt as an independent
            # claim. The managed retry supplies the original producer identity.
            claims = ("verified", "independent-repeat") if len(executions) > 1 else ("verified",)
            return ArmObservation(elapsed, claims, tuple(executions))

        return run

    claims, work_keys = frozenset({"verified"}), frozenset({"fit"})
    cases = tuple(Gate0Case(f"healthy-{i}", claims, required_work=work_keys) for i in range(3)) + (
        Gate0Case("lost-reply", claims, "lost_reply_sequential_retry", work_keys),
    )
    report = run_gate0(cases, arm(False), arm(True), workspace=tmp_path)
    record_property("gate0_fixture_healthy_overhead_pct", report.healthy_overhead_pct)
    assert report.passed, (report.healthy_overhead_pct, report.failures)
    assert report.healthy_overhead_pct <= 10
    assert report.false_positives_prevented == report.duplicate_executions_prevented == 1
