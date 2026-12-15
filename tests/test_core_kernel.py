"""Golden command traces and deterministic failure paths for the M0 kernel."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Literal

import pytest

from looplab.core import leases, meter, policy, state_machine as sm
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode as E, ProtocolError
from looplab.protocol.schema_gen import command_schema, json_schema, mcp_tools, openapi_schema

CONTRACT = d.EvalContract("eval", "scorer-closure", "release", "score")
PROTOCOL = c.ProtocolSpec(eval_contracts=(CONTRACT,))


def _start(
    lab: SimpleNamespace, *, study: str = "study", protocol: c.ProtocolSpec = PROTOCOL,
    mode: Literal["interactive", "isolated"] = "interactive",
) -> d.Study:
    receipt = lab.service.start(c.StartCommand(create_spec=c.CreateStudySpec(study, "task"),
                                              domain="recsys", protocol=protocol, mode=mode), lab.owner)
    assert receipt.error is None, receipt.error
    return receipt.response["study"]


def _snapshot(lab: SimpleNamespace, study: str = "study") -> d.AuthoritySnapshot:
    return lab.service.status(c.StatusCommand(study, "full"), lab.owner)


def _experiment(
    lab: SimpleNamespace, attempt_id: str, *, study: str = "study", experiment_id: str | None = None,
    control: str | None = None, config: str = "config", intervention: str = "",
    stages: tuple[d.StageSpec, ...] | None = None, card: str | None = None,
    cost: float = 0, key: str | None = None,
) -> d.CommandReceipt:
    if stages is None:
        stages = (d.StageSpec("score", "score", evaluator_ref="contract:eval"),)
    payload = c.ExperimentPayload(experiment_id or f"exp-{attempt_id}", attempt_id, "arm", "eval",
                                  "source", config, stages, card_id=card, control_exp_id=control,
                                  intervention=intervention, estimated_usd=cost)
    return lab.service.submit(c.SubmitExperiment(study, payload, idempotency_key=key), lab.owner)


def _place(lab: SimpleNamespace, stage: d.StageRun) -> tuple[d.ExecutionGrant, d.LaunchReceipt]:
    key = d.ActionKey(stage.invocation_key)
    pool = d.PoolRef("local")
    allocation = lab.allocator.plan(stage.spec.resources, lab.allocator.inventory(pool))
    reservation = lab.allocator.reserve(allocation, key)
    fence = leases.issue_execution_fence(lab.authority.health())
    revision = _snapshot(lab).revisions[0]
    request = d.IsolationRequest(revision.isolation_minimum, revision.required_capabilities, stage.spec.resources)
    boundary = lab.isolation.prepare(d.BoundaryPlan(request, stage.invocation_key, fence), key)
    attestation = lab.isolation.attest(boundary.ref, boundary.nonce)
    receipt = lab.service.grant_stage(d.StagePlacement(stage.invocation_key, reservation, boundary, attestation,
                                                       lab.authority.incarnation, "grant"), lab.runner)
    assert receipt.error is None, receipt.error
    grant = receipt.response["grant"]
    assert lab.compute.launches.get(stage.invocation_key) is None
    assert any(item.kind == "launch_stage" and item.payload["grant"] == grant for item in lab.authority.outbox.values())
    launch = lab.compute.launch(grant)
    started = lab.service.observe_stage(d.StageUpdate(d.ExecutionObservation(
        stage.invocation_key, grant.fence, launch.state, launch.ref,
    ), "starting"), lab.runner)
    assert started.error is None, started.error
    return grant, launch


def _observe(
    lab: SimpleNamespace, grant: d.ExecutionGrant, launch: d.LaunchReceipt, state: d.StageState, *,
    proof: d.ReleaseProof | None = None, evidence: d.StageEvidence | None = None,
) -> d.CommandReceipt:
    if evidence is None:
        evidence = d.StageEvidence()
    receipt = lab.service.observe_stage(d.StageUpdate(d.ExecutionObservation(
        grant.invocation_key, grant.fence, state, launch.ref,
        exit_code=0 if state == d.StageState.SUCCEEDED else None,
        output_manifest_ref="scored-output" if state == d.StageState.SUCCEEDED else None,
        release_proof=proof,
    ), f"observe-{state}-{proof is not None}", evidence), lab.runner)
    return receipt


def _settle(lab: SimpleNamespace, stage: d.StageRun, value: float) -> d.Attempt:
    grant, launch = _place(lab, stage)
    observed = _observe(lab, grant, launch, d.StageState.RUNNING)
    assert observed.error is None, observed.error
    proof = d.ReleaseProof(grant.invocation_key, grant.fence, "fake-process-tree-exit", tree_terminated=True)
    artifact = lab.artifacts.put(d.BlobPut(), [b"predictions"], lab.runner).ref
    evidence = d.StageEvidence(
        d.MeasurementValidity.VALID_PROTECTED, {"score": value}, (artifact,), f"fact:{stage.attempt_id}",
    )
    settled = _observe(lab, grant, launch, d.StageState.SUCCEEDED, proof=proof, evidence=evidence)
    assert settled.error is None, settled.error
    return settled.response["attempt"]


def _obligation(
    lab: SimpleNamespace, *, name: str = "required", kind: str = "verify",
    priority: d.PriorityClass = d.PriorityClass.MUST,
) -> d.Obligation:
    envelope = d.TaskEnvelope(name, "frozen", 1, "output-schema")
    obligation = d.Obligation(name, "ns", "study", kind, envelope, priority)
    lab.authority.add_obligation(obligation)
    return obligation


def _claim(
    lab: SimpleNamespace, *, actor: d.AccessContext | None = None, kind: str = "verify", key: str | None = None,
) -> d.ClaimToken:
    result = lab.service.next(c.NextCommand("study", (kind,), claim=True, idempotency_key=key), actor or lab.worker)
    assert result.error is None, result.error
    return result.response["claim"]


def test_spi_annotations_resolve() -> None:
    from typing import get_type_hints
    from looplab.core import ports

    for interface in (ports.AuthorityView, ports.AuthorityStore, ports.KnowledgeStore, ports.KnowledgeSync,
                      ports.ArtifactStore, ports.ResourceAllocator, ports.ComputeBackend, ports.IsolationProvider,
                      ports.AgentBackend, ports.WaveExecutor, ports.EventSink, ports.Publisher,
                      ports.BladeRegistry, ports.Blade):
        for name, method in vars(interface).items():
            if not name.startswith("_"):
                assert "return" in get_type_hints(method)


def test_same_command_shapes_for_every_transport() -> None:
    schemas = json_schema()["oneOf"]
    tools = mcp_tools()
    paths = openapi_schema()["paths"]
    assert len(schemas) == len(tools) == len(paths) == 6
    for union, tool in zip(schemas, tools, strict=True):
        verb = tool["name"]
        request = union["properties"]["arguments"]
        generated = paths[f"/v1/{verb}"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        assert generated == request
        assert tool["inputSchema"] == {"type": "object", **request}
    assert [row["properties"]["kind"]["const"] for row in command_schema("submit")["oneOf"]] == [
        "card", "artifact", "experiment", "eval", "amend", "adopt", "problem", "lesson", "verdict",
        "protected_disclosure",
    ]
    assert isinstance(c.parse_command("next", {"targets": ["attempt"]}), c.WaitCommand)
    assert isinstance(c.parse_command("wait", {"targets": ["attempt"]}), c.WaitCommand)
    assert isinstance(c.parse_command("next", {"claim": True}), c.NextCommand)


@pytest.mark.parametrize(("verb", "arguments"), [
    ("start", {}),
    ("start", {"study_id": "s", "create_spec": {"study_id": "s", "task_key": "t"}, "domain": "d"}),
    ("start", {"create_spec": {"study_id": "s", "task_key": "t"}}),
    ("submit", {"study_id": "s", "kind": "card", "payload": {"reason": "other variant"}}),
    ("submit", {"study_id": "s", "kind": "problem", "payload": {"problem_id": "p", "state": "unknown"}}),
    ("submit", {"study_id": "s", "kind": "lesson", "payload": {
        "lesson_id": "l", "direction_assessment": "REFUTED", "implementation_status": "VALID_IMPL",
        "applicability_scope": {}, "evidence_refs": ["ref"],
    }}),
    ("next", {"targets": ["a"], "claim": True}),
    ("next", {"claim": 1}),
    ("next", {"timeout_s": float("inf")}),
    ("wait", {"targets": []}),
    ("status", {"actor": {"role": "owner"}}),
])
def test_bad_command_shapes_refuse(verb: str, arguments: d.JSONMap) -> None:
    with pytest.raises(ProtocolError) as error:
        c.parse_command(verb, arguments)
    assert error.value.code == E.INVALID_REQUEST


def test_immutable_wire_payloads_detach_from_inputs() -> None:
    payload = {"results": [{"id": "test"}]}
    record = d.AcceptanceReceipt(True, "proof", payload=payload)
    payload["results"][0]["id"] = "mutated"
    with pytest.raises(TypeError):
        record.payload["results"][0]["id"] = "failed write"
    assert d.to_wire(record)["payload"] == {"results": [{"id": "test"}]}


@pytest.mark.parametrize("expr", [
    "open('test')", "__import__('os')", "domain.lower()", "domain[0]", "domain.__class__",
    "lambda: 1", "[x for x in []]", "import os", "unknown", "1 + 1", "a =", "1 < accelerator_count < 4",
    "1 is 1", "[domain]", "1e9999", "False and (lambda: 1)", "domain == None",
])
def test_blocking_if_rejects_unapproved_syntax(expr: str) -> None:
    with pytest.raises(ProtocolError) as error:
        policy.compile_blocking_if(expr)
    assert error.value.code == E.INVALID_REQUEST


def test_blocking_if_uses_only_allowed_scalars_and_closed_context() -> None:
    expr = 'estimated_device_hours >= 2.0 and isolation_tier not in ["L0", "L1"] or is_lockbox'
    test = policy.compile_blocking_if(expr)
    data = {"estimated_device_hours": 3.2, "isolation_tier": "L2-Host", "is_lockbox": False}
    assert test(data) is True
    assert test({**data, "isolation_tier": "L0"}) is False
    assert policy.is_blocking('blocking_if("accelerator_count >= 2")', {"accelerator_count": 4})
    assert not policy.is_blocking("async", {})
    for malformed in ({"estimated_device_hours": 0.1}, {**data, "isolation_tier": object()}):
        with pytest.raises(ProtocolError):
            test(malformed)


def test_start_receipt_replay_and_commit_failure_are_atomic(lab: SimpleNamespace) -> None:
    args = {"create_spec": {"study_id": "study", "task_key": "task"}, "domain": "recsys", "idempotency_key": "start"}
    lab.authority.fail_commit = True
    with pytest.raises(RuntimeError, match="Injected"):
        lab.service.dispatch("start", args, lab.owner)
    assert not lab.authority.journal and not lab.authority.receipts and not lab.authority.rows
    lab.authority.fail_commit = False
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: lab.service.dispatch("start", args, lab.owner), range(2)))
    assert results[0] == results[1]
    assert results[0].response["study"].protocol_rev == 1
    assert len(lab.authority.journal) == len(lab.authority.receipts) == 1
    with pytest.raises(ProtocolError) as mismatch:
        lab.service.dispatch("start", {**args, "domain": "images"}, lab.owner)
    assert mismatch.value.code == E.IDEMPOTENCY_PAYLOAD_MISMATCH


def test_owner_amends_while_driver_and_worker_are_active(lab: SimpleNamespace) -> None:
    _start(lab)
    continued = lab.service.start(c.StartCommand(study_id="study", takeover=True), lab.driver)
    term = continued.response["driver"].driver_term
    prepared = lab.service.submit(c.SubmitCard("study", c.CardPayload("c1", "h1", prepared=True),
                                               protocol_rev=1, driver_term=term), lab.driver)
    assert prepared.response["card"].state == d.CardState.PREPARED
    ob = _obligation(lab)
    claim = _claim(lab)
    attempt = _experiment(lab, "before")
    assert attempt.response["attempt"].protocol_rev == 1
    amended = lab.service.submit(c.SubmitAmend("study", c.AmendPayload("increase budget", replace(PROTOCOL, usd_cap=1)),
                                               driver_term=1), lab.owner)
    assert amended.error is None
    snapshot = _snapshot(lab)
    assert snapshot.studies[0].protocol_rev == 2 and snapshot.studies[0].driver_term == term
    assert snapshot.cards[0].state == d.CardState.STALE
    assert snapshot.attempts[0].protocol_rev == 1
    assert snapshot.revisions[0].measurement_digest == snapshot.revisions[1].measurement_digest
    assert snapshot.revisions[0].admission_digest != snapshot.revisions[1].admission_digest
    ack = lab.service.ack(
        c.AckCommand(ob.obligation_id, claim.claim_rev, "ok", ob.envelope, {"verified": True}), lab.worker,
    )
    assert ack.response["obligation"].state == d.ObligationState.SATISFIED
    refused = lab.service.submit(c.SubmitAmend("study", c.AmendPayload("spoofed edit")), lab.owner)
    assert refused.error is None
    with pytest.raises(ProtocolError) as failure:
        lab.service.submit(c.SubmitAmend("study", c.AmendPayload("spoofed edit")), lab.driver)
    assert failure.value.code == E.FORBIDDEN_CAPABILITY
    stale = lab.service.submit(c.SubmitCard("study", c.CardPayload("c2", "h2"), protocol_rev=1,
                                           driver_term=term), lab.driver)
    assert stale.error.code == E.PROTOCOL_REV_CONFLICT


def test_driver_handoff_fences_previous_session(lab: SimpleNamespace) -> None:
    _start(lab)
    old = lab.service.start(c.StartCommand(study_id="study", takeover=True), lab.driver).response["driver"]
    other = replace(lab.driver, session_id="replacement")
    new = lab.service.start(c.StartCommand(study_id="study", takeover=True), other).response["driver"]
    assert new.driver_term == old.driver_term + 1
    receipt = lab.service.submit(c.SubmitCard("study", c.CardPayload("c1", "h1"),
                                             driver_term=old.driver_term), lab.driver)
    assert receipt.error.code == E.STALE_DRIVER_TERM


def test_claim_reclaims_from_authority_clock_and_ack_binds_envelope(lab: SimpleNamespace) -> None:
    _start(lab)
    ob = _obligation(lab)
    before = len(lab.authority.journal)
    peek = lab.service.next(c.NextCommand("study"), lab.worker)
    assert peek["obligation"] == ob and len(lab.authority.journal) == before
    token1 = _claim(lab, key="claim-replayed")
    assert _claim(lab, key="claim-replayed") == token1
    assert lab.service.next(c.NextCommand("study", claim=True), lab.worker)["obligation"] is None
    lab.authority.now += timedelta(seconds=leases.CLAIM_TTL_S)
    assert lab.service.next(c.NextCommand("study"), lab.worker)["obligation"].obligation_id == ob.obligation_id
    second_worker = replace(lab.worker, session_id="second")
    token2 = _claim(lab, actor=second_worker)
    assert token2.claim_rev == token1.claim_rev + 1
    stale = lab.service.ack(c.AckCommand(ob.obligation_id, token1.claim_rev, "ok", ob.envelope), lab.worker)
    assert stale.error.code == E.STALE_CLAIM_REV
    forged = lab.service.ack(c.AckCommand(ob.obligation_id, token2.claim_rev, "ok",
                                         replace(ob.envelope, input_digest="forged")), second_worker)
    assert forged.error.code == E.PROTOCOL_REV_CONFLICT
    approved = lab.service.ack(c.AckCommand(ob.obligation_id, token2.claim_rev, "ok", ob.envelope,
                                           {"verified": True}), second_worker)
    assert approved.response["obligation"].state == d.ObligationState.SATISFIED


def test_finish_drains_must_obligations_and_wait_wakes_after_commit(
    lab: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _start(lab, protocol=replace(PROTOCOL, publishers=("summary",)))
    ob = _obligation(lab)
    token = _claim(lab)
    first = lab.service.finish(c.FinishCommand("study", "complete", "Results", ()), lab.owner)
    assert first.response["study"].state == d.StudyState.DRAINING
    assert first.response["blockers"] == (ob.obligation_id,)
    waiting = Event()
    original_wait = lab.service._wait_change

    def signalled_wait(cursor: d.Cursor, remaining: float, access: d.AccessContext) -> None:
        waiting.set()
        original_wait(cursor, remaining, access)

    monkeypatch.setattr(lab.service, "_wait_change", signalled_wait)
    with ThreadPoolExecutor(1) as pool:
        after = pool.submit(lab.service.wait, c.WaitCommand(("study",), timeout_s=5), lab.owner)
        assert waiting.wait(5)
        lab.service.ack(
            c.AckCommand(ob.obligation_id, token.claim_rev, "ok", ob.envelope, {"verified": True}), lab.worker,
        )
        result = after.result(5)
    assert result["settled"] == ["study"]
    assert result["meter"]["state"] == "COMPLETED"
    assert _snapshot(lab).obligations[-1].kind == "publish"
    assert [row.event_type for row in lab.authority.journal if row.event_type.startswith("run_")] == [
        "run_finish", "run_finished",
    ]


def test_publication_barrier_needs_owner_and_completion_can_abort(lab: SimpleNamespace) -> None:
    _start(lab, protocol=replace(PROTOCOL, publishers=("summary",), publication_barrier=True))
    first = lab.service.finish(c.FinishCommand("study", "complete", "Results", ()), lab.owner)
    assert first.response["study"].state == d.StudyState.DRAINING
    assert lab.service.next(c.NextCommand("study", ("publish",), claim=True), lab.worker)["obligation"] is None
    aborted = lab.service.finish(c.FinishCommand("study", "abort", "Cancelled", ()), lab.owner)
    assert aborted.response["study"].state == d.StudyState.ABORTED
    assert lab.authority.journal[-1].payload["outcome"] == "ABORTED"


def test_abort_retains_unknown_execution_until_release_proof(lab: SimpleNamespace) -> None:
    _start(lab)
    stage, = _experiment(lab, "a").response["stages"]
    grant, launch = _place(lab, stage)
    unknown = _observe(lab, grant, launch, d.StageState.UNKNOWN)
    assert unknown.response["attempt"].execution_outcome == d.ExecutionOutcome.UNKNOWN
    abort = lab.service.finish(c.FinishCommand("study", "abort", "operator stopped", ()), lab.owner)
    assert abort.response["study"].state == d.StudyState.ABORTING
    assert any(item.kind == "cancel_stage" for item in lab.authority.outbox.values())
    premature = _observe(lab, grant, launch, d.StageState.CRASHED)
    assert premature.error.code == E.EXECUTION_UNKNOWN
    assert not any(item.kind == "release_stage" for item in lab.authority.outbox.values())
    proof = d.ReleaseProof(stage.invocation_key, grant.fence, "process-tree-exit", tree_terminated=True)
    result = _observe(lab, grant, launch, d.StageState.CRASHED, proof=proof)
    assert result.response["attempt"].execution_outcome == d.ExecutionOutcome.CRASHED
    assert _snapshot(lab).studies[0].state == d.StudyState.ABORTED
    assert any(item.kind == "release_stage" for item in lab.authority.outbox.values())


def test_restore_fences_prior_grant_and_claim(lab: SimpleNamespace) -> None:
    _start(lab)
    ob = _obligation(lab)
    token = _claim(lab)
    stage, = _experiment(lab, "a").response["stages"]
    grant, launch = _place(lab, stage)
    lab.authority.incarnation = "store-restored"
    lab.authority.reconciliation_required = True
    restored = leases.mark_restored(_snapshot(lab).stages, lab.authority.incarnation)
    assert restored[0].state == d.StageState.UNKNOWN and restored[0].reservation_ref == grant.reservation
    assert _observe(lab, grant, launch, d.StageState.RUNNING).error.code == E.EXECUTION_UNKNOWN
    assert _experiment(lab, "retry").error.code == E.EXECUTION_UNKNOWN
    stale = lab.service.ack(c.AckCommand(ob.obligation_id, token.claim_rev, "ok", ob.envelope), lab.worker)
    assert stale.error.code == E.STALE_CLAIM_REV
    with pytest.raises(ProtocolError) as error:
        leases.issue_execution_fence(lab.authority.health())
    assert error.value.code == E.EXECUTION_UNKNOWN


def test_isolation_is_independent_and_fails_closed(lab: SimpleNamespace) -> None:
    spec = replace(PROTOCOL, isolation_minimum=d.IsolationContour.L2_HOST,
                   required_capabilities=("scorer_integrity", "credential_isolation"))
    refused = lab.service.start(c.StartCommand(create_spec=c.CreateStudySpec("study", "task"),
                                              domain="recsys", protocol=spec, mode="isolated"), lab.owner)
    assert refused.error.code == E.ISOLATION_UNENFORCEABLE
    lab.isolation.supported = d.IsolationCapabilities((d.IsolationContour.L2_HOST,), spec.required_capabilities)
    _start(lab, protocol=spec, mode="isolated")
    stage, = _experiment(lab, "a").response["stages"]
    grant, _ = _place(lab, stage)
    snapshot = _snapshot(lab)
    assert snapshot.attempts[0].provenance_level == d.ExecutionProvenance.ISOLATED_ATTESTED
    assert snapshot.attempts[0].isolation_attestation.scorer_integrity
    assert snapshot.revisions[0].scientific_policy == d.ScientificPolicy.EXPLORATORY
    assert snapshot.studies[0].guidance_dial == d.AgentGuidanceDial.FREEHAND
    assert grant.fence.store_incarnation_id == lab.authority.incarnation


def test_blade_gate_and_cost_are_transactional(lab: SimpleNamespace) -> None:
    _start(lab, protocol=replace(PROTOCOL, usd_cap=2.0))
    manifest = d.FrozenManifest("preflight", "1", "validator", "manifest", "code",
                                'blocking_if("estimated_usd >= 1.0")', ("accelerator_lease_grant",))
    lab.blades.install(d.VerifiedBundle(manifest, d.ArtifactRef("bundle")), d.OwnerGrant(lab.owner))
    refused = _experiment(lab, "a", cost=1.25, key="held")
    assert refused.error.code == E.ADMISSION_REFUSED and refused.error.guard_id.startswith("gate:")
    assert not _snapshot(lab).attempts
    assert _experiment(lab, "a", cost=1.25, key="held") == refused
    token = _claim(lab, kind="blade_verdict")
    ob = _snapshot(lab).obligations[0]
    passed = lab.service.ack(c.AckCommand(ob.obligation_id, token.claim_rev, "ok", ob.envelope,
                                         {"verified": True}), lab.worker)
    assert passed.error is None
    assert _experiment(lab, "a", cost=1.25, key="new-admission").error is None
    refused = _experiment(lab, "b", cost=1)
    assert refused.error.guard_id == "usd_cap"


@pytest.mark.parametrize(("timeout_s", "cost", "message"), [
    (10**400, 0, "Stage cache policy or deadline is invalid"),
    (10, -1, "Estimated costs must be finite nonnegative numbers"),
    (10, 10**400, "Estimated costs must be finite nonnegative numbers"),
])
def test_invalid_pipeline_numbers_refuse_before_admission(
    lab: SimpleNamespace, timeout_s: float, cost: float, message: str,
) -> None:
    _start(lab)
    scoring = d.StageSpec("score", "score", timeout_s=timeout_s, evaluator_ref="contract:eval")

    receipt = _experiment(lab, "invalid", stages=(scoring,), cost=cost)

    assert receipt.error.code == E.INVALID_REQUEST
    assert receipt.error.message == message
    snapshot = _snapshot(lab)
    assert not snapshot.attempts and not snapshot.experiments and not snapshot.stages
    assert all(item.kind != "place_stage" for item in lab.authority.outbox.values())


def test_unrepresentable_metric_refuses_without_settling_stage(lab: SimpleNamespace) -> None:
    _start(lab)
    stage, = _experiment(lab, "invalid-metric").response["stages"]
    grant, launched = _place(lab, stage)
    proof = d.ReleaseProof(grant.invocation_key, grant.fence, "fake-process-tree-exit", tree_terminated=True)
    evidence = d.StageEvidence(
        d.MeasurementValidity.VALID_PROTECTED, {"score": 10**400}, evidence_ref="fact:invalid-metric",
    )
    before = _snapshot(lab)

    receipt = _observe(lab, grant, launched, d.StageState.SUCCEEDED, proof=proof, evidence=evidence)

    assert receipt.error.code == E.INVALID_REQUEST
    assert receipt.error.message == "Metrics must be finite numbers"
    after = _snapshot(lab)
    assert (after.stages, after.attempts, after.fact_refs) == (before.stages, before.attempts, before.fact_refs)
    assert all(item.kind != "release_stage" for item in lab.authority.outbox.values())


def test_attempt_dag_adoption_and_eval_only_path(lab: SimpleNamespace) -> None:
    _start(lab)
    artifact = lab.artifacts.put(d.BlobPut(), [b"raw"], lab.owner).ref
    registered = lab.service.submit(c.SubmitArtifact("study", c.ArtifactPayload(artifact)), lab.owner)
    assert registered.error is None
    adopted = lab.service.submit(c.SubmitAdopt("study", c.AdoptPayload(
        "raw-arm", "raw", "a", "eval", "src", "cfg", (artifact,), {"score": 999},
    )), lab.owner)
    assert adopted.response["attempt"].provenance_level == d.ExecutionProvenance.UNMANAGED_ADOPTED
    assert adopted.response["attempt"].measurement_validity == d.MeasurementValidity.UNVERIFIED_SELF_REPORTED
    assert "best" not in lab.service.status(c.StatusCommand("study"), lab.owner)["science"]
    scoring = d.StageSpec("eval", "score", evaluator_ref="contract:eval")
    fit = d.StageSpec("train", "fit", argv=("train",))
    refused = lab.service.submit(c.SubmitEval("study", c.EvalPayload("run", "raw", "eval", (fit, scoring))), lab.owner)
    assert refused.error.code == E.INVALID_REQUEST
    evaluation = lab.service.submit(c.SubmitEval("study", c.EvalPayload("run", "raw", "eval", (scoring,))), lab.owner)
    assert evaluation.response["attempt"].source_digest == "src"
    assert evaluation.response["attempt"].attempt_no == 2
    assert [row.stage_id for row in evaluation.response["stages"]] == ["eval"]
    assert _experiment(lab, "cycle", stages=(replace(fit, needs=("eval",)), replace(scoring, needs=("train",)))).error
    with pytest.raises(ProtocolError):
        sm.transition_stage(evaluation.response["stages"][0], d.StageState.REUSED)
    cached, = evaluation.response["stages"]
    cached = replace(cached, reused_from_attempt="raw", output_manifest_ref="proof")
    assert sm.transition_stage(cached, d.StageState.REUSED, producer_verified=True).state == d.StageState.REUSED


def test_paired_results_record_three_evidence_bound_scope_strikes(lab: SimpleNamespace) -> None:
    _start(lab)
    control, = _experiment(lab, "control").response["stages"]
    _settle(lab, control, 0.75)
    for i in range(3):
        stage, = _experiment(lab, f"treatment-{i}", control="exp-control", intervention="drop feature",
                              config=f"config:{i}").response["stages"]
        _settle(lab, stage, 0.5)
        token = _claim(lab, kind="paired_comparison")
        ob = next(row for row in _snapshot(lab).obligations if row.obligation_id == token.obligation_id)
        receipt = lab.service.ack(c.AckCommand(ob.obligation_id, token.claim_rev, "ok", ob.envelope), lab.worker)
        assert receipt.error is None
        guard, = _snapshot(lab).guards
        assert guard.strikes == i + 1 and guard.active == (i == 2)
    result = _experiment(lab, "barred", intervention="drop feature", config="new")
    assert result.error.guard_id == guard.guard_id
    assert policy.KillList.matching((guard,), "ns", "recsys", "other", guard.fingerprint) is None
    assert policy.KillList.matching((guard,), "ns", "search", "default", guard.fingerprint) is None
    assert policy.KillList.strike(
        (guard,), "ns", "recsys", "default", guard.fingerprint, guard.evidence_refs[-1],
    ) == guard
    status = lab.service.status(c.StatusCommand("study"), lab.owner)
    assert status["science"]["best"]["id"] == "control"
    assert status["guards"]["kill_list_active"] == 1


def test_problem_resolution_requires_evidence_and_scoped_occurrence_remains_independent() -> None:
    p = d.Problem("ns", "P1", "All predeclared regression cases pass")
    occurrence = d.ProblemOccurrence("case", "ns", "P1", "study", "recsys")
    with pytest.raises(ProtocolError):
        sm.transition_problem(p, d.ProblemState.PROVEN)
    p = sm.transition_problem(p, d.ProblemState.PROVEN, evidence_ref="reproduction")
    p = sm.transition_problem(p, d.ProblemState.PARTIALLY_MITIGATED, evidence_ref="partial result")
    with pytest.raises(ProtocolError):
        sm.transition_problem(p, d.ProblemState.RESOLVED, evidence_ref="report")
    p = sm.transition_problem(p, d.ProblemState.RESOLVED, evidence_ref="report", criteria_met=True)
    assert occurrence.state == d.ProblemState.SUSPECTED
    assert sm.transition_problem(p, d.ProblemState.REOPENED, evidence_ref="regression").state == d.ProblemState.REOPENED


def test_study_problem_and_lesson_commands_project_from_durable_journal(tmp_path: Path) -> None:
    from looplab import create_kernel
    from looplab.adapters.authority.sqlite_store import SQLiteAuthorityStore
    from looplab.adapters.knowledge.sqlite_kg import SQLiteKnowledgeStore

    authority_path = tmp_path / "authority.sqlite"
    authority = SQLiteAuthorityStore(authority_path, volatile_demo=True)
    kernel = create_kernel(authority)
    owner = d.AccessContext("owner", "ns", "owner-session", "owner")
    grant = d.AuthorityEvent("grant", "ns", "acl.granted", "owner", {"acl_grant": {
        "acl_policy_id": "default", "principal_pattern": "owner", "permission": "read",
    }})
    authority.transact(d.LockScope("ns", ("namespace",)), lambda *_: d.CommitPlan(events=(grant,)))
    started = kernel.dispatch("start", {
        "create_spec": {"study_id": "study", "task_key": "task"}, "domain": "recsys", "preset": "heavy-gpu-ddp",
    }, owner)
    assert started.error is None, started.error

    def problem(**payload: object) -> d.CommandReceipt:
        return kernel.dispatch("submit", {"study_id": "study", "kind": "problem", "payload": {
            "problem_id": "leakage", **payload,
        }}, owner)

    assert problem(state="PROVEN", evidence_ref="test").error.code == E.INVALID_REQUEST
    assert problem(resolution_criteria="Protected replay finds no overlap").error is None
    assert kernel.dispatch("status", {"study_id": "study"}, owner)["guards"]["open_problems"] == ["leakage"]
    assert problem(state="PROVEN", evidence_ref=" ").error.code == E.INVALID_REQUEST
    changed = problem(state="PROVEN", evidence_ref="test", resolution_criteria="Changed criteria")
    assert changed.error.code == E.INVALID_REQUEST
    assert problem(state="PROVEN", evidence_ref="test").response["problem"].state == d.ProblemState.PROVEN
    assert problem(state="RESOLVED", evidence_ref="report", criteria_met=True).error.code == E.INVALID_REQUEST
    assert problem(state="PARTIALLY_MITIGATED", evidence_ref="partial").error is None
    assert problem(state="RESOLVED", evidence_ref="report").error.code == E.INVALID_REQUEST
    assert problem(state="RESOLVED", evidence_ref="report", criteria_met=True).error is None

    lesson_request = {"study_id": "study", "kind": "lesson", "idempotency_key": "lesson-key", "payload": {
        "lesson_id": "implementation-fault", "direction_assessment": "UNTESTED_DUE_TO_IMPL",
        "implementation_status": "REFUTED_DESIGN_INSTANCE", "applicability_scope": {"scope_key": "default"},
        "evidence_refs": ["report"],
    }}
    conflicting = {**lesson_request, "idempotency_key": "invalid-lesson", "payload": {
        **lesson_request["payload"], "direction_assessment": "REFUTED",
    }}
    assert kernel.dispatch("submit", conflicting, owner).error.code == E.INVALID_REQUEST
    receipt = kernel.dispatch("submit", lesson_request, owner)
    assert receipt.error is None
    restarted = create_kernel(SQLiteAuthorityStore(authority_path, volatile_demo=True))
    assert restarted.dispatch("submit", lesson_request, owner) == receipt
    snapshot = restarted.status(c.StatusCommand("study", "full"), owner)
    assert snapshot.problems[0].evidence_refs == ("test", "partial", "report")
    assert snapshot.occurrences[0].state == d.ProblemState.SUSPECTED
    assert snapshot.guards == ()

    events = authority.events(None, 100, owner).items
    assert [row.event_type for row in events] == [
        "acl.granted", "study.started", "problem.recorded", "problem.transitioned", "problem.transitioned",
        "problem.transitioned", "lesson.recorded",
    ]
    watermark = d.ProjectionWatermark("ns", events[-1].seq)
    with SQLiteKnowledgeStore() as knowledge:
        query = d.GraphQuery("ns", domain_ids=("recsys",))
        proven_watermark = d.ProjectionWatermark("ns", events[3].seq)
        knowledge.apply(d.ProjectionBatch("ns", events[:4], proven_watermark), d.ProjectionWatermark("ns"))
        proven, = knowledge.proven_problems(query, owner).items
        assert proven["entity_id"] == "leakage"
        knowledge.apply(d.ProjectionBatch("ns", events[4:], watermark), proven_watermark)
        assert not knowledge.proven_problems(query, owner).items
        graph = knowledge.query(query, owner)
        records = {row["entity_id"]: row["payload"] for row in graph.items}
        assert records["study"]["namespace_id"] == "ns"
        assert records["study"]["preset_id"] == "heavy-gpu-ddp"
        assert records["leakage"]["state"] == "RESOLVED"
        assert records["implementation-fault"]["direction_assessment"] == "UNTESTED_DUE_TO_IMPL"
        assert records["implementation-fault"]["implementation_status"] == "REFUTED_DESIGN_INSTANCE"


def test_meter_reports_slots_prefetch_control_delta_and_resume_hints(lab: SimpleNamespace) -> None:
    study = _start(lab, protocol=replace(PROTOCOL, prefetch_depth=3, device_hours_cap=20))
    _settle(lab, _experiment(lab, "control").response["stages"][0], 0.6)
    _settle(lab, _experiment(lab, "best", control="exp-control").response["stages"][0], 0.8)
    snapshot = _snapshot(lab)
    current = snapshot.revisions[0]
    extra = d.EvalContract("empty", "closure", "release", "metric")
    snapshot = replace(snapshot, revisions=(replace(current, eval_contracts=(extra, *current.eval_contracts)),))
    running = replace(snapshot.attempts[0], attempt_id="running", state=d.AttemptState.RUNNING,
                      estimated_device_hours=8, device_hours_spent=2)
    fit = d.StageRun("running", "fit", 1, "fit", "fit-run", state=d.StageState.SUCCEEDED, output_manifest_ref="fit-out")
    evaluate = d.StageRun("running", "eval", 1, "score", "eval-run", state=d.StageState.READY, checkpoint_ref="check")
    other = d.StageRun("running", "post", 1, "postprocess", "post-run", state=d.StageState.UNKNOWN)
    preparation = [row for row in snapshot.obligations if row.kind == "prepare_card"]
    assert len(preparation) == 3
    prepared_obligation = replace(preparation[0], state=d.ObligationState.SATISFIED)
    snapshot = replace(
        snapshot, attempts=(*snapshot.attempts, running), stages=(*snapshot.stages, fit, evaluate, other),
        cards=(d.Card("card", study.study_id, "h", state=d.CardState.PREPARED),),
        obligations=tuple(prepared_obligation if row == preparation[0] else row for row in snapshot.obligations),
        science_meter={"alpha_remaining": 0.014, "lockbox": "sealed"},
        guards=(
            d.Guard("g1", "ns", "recsys", "default", "KILL_LIST_BAN", "fp"),
            d.Guard("g2", "ns", "recsys", "other", "KILL_LIST_BAN", "fp"),
            d.Guard("g3", "ns", "recsys", "other", "KILL_LIST_BAN", "fp2"),
        ),
    )
    lab.authority.rows["ns"] = snapshot
    result = lab.service.dispatch("status", {"study_id": "study", "scope_key": "other"}, lab.owner)
    assert result["resources"]["active_slots"] == 1
    assert result["resources"]["gpu_h_cap"] == 20
    assert result["resources"]["gpu_h_reserved"] == 6
    assert result["queue"]["prefetch_depth"] == 3
    assert result["queue"]["prefetch_queued"] == 3
    assert result["guards"]["kill_list_active"] == 2
    assert result["science"]["best"]["delta_vs_ctrl"] == pytest.approx(0.2)
    assert result["science"]["alpha_remaining"] == 0.014
    assert result["science"]["lockbox"] == "sealed"
    assert result["resumable"] == [{"attempt": "running", "next": "eval", "stages_cached": ["fit"],
                                    "checkpoint_ref": "check"}]
    assert len(d.canonical_json(result)) <= 2048


def test_meter_remains_deterministic_and_bounded_under_unicode_overflow() -> None:
    study = d.Study("🧪" * 1000, "ns", "测\0" * 1000, "task")
    attempts = tuple(d.Attempt(f"a-{i}", f"e-{i}", study.study_id, 1, 1, "source", "cfg")
                     for i in range(1300))
    ob = tuple(d.Obligation(f"o-{i}-" + "🧪" * 500, "ns", study.study_id, "検証", d.TaskEnvelope(
        f"o-{i}", "frozen", 1, "schema",
    )) for i in range(1100))
    snapshot = d.AuthoritySnapshot(studies=(study,), attempts=attempts, obligations=ob, namespace_id="ns",
                                   resource_meter={"pool": "\0" * 9000})
    raw = meter.meter_bytes(snapshot)
    assert len(raw) <= 2048
    value = json.loads(raw)
    assert value["science"]["attempts"] == 1300
    assert value["overflow"]["fields"] > 0 and value["overflow"]["items"] > 1000
    assert raw == meter.meter_bytes(replace(snapshot, obligations=tuple(reversed(ob))))


@pytest.mark.parametrize(("topology", "count"), [("2gpu", 2), ("2+2 DDP", 4)])
def test_inferred_topology_reserves_device_budget(lab, topology, count):
    request = d.ResourceSpec(topology=topology)
    assert request.accelerator_count == count
    assert d.content_digest(request) == d.content_digest(replace(request, accelerator_count=count))
    _start(lab, protocol=replace(PROTOCOL, device_hours_cap=count))
    fit = d.StageSpec("fit", "fit", ("true",), resources=request, timeout_s=3600)
    assert _experiment(lab, "one", stages=(fit,)).response["attempt"].estimated_device_hours == count
    assert _experiment(lab, "two", stages=(fit,)).error.code == E.ADMISSION_REFUSED


def test_settled_event_retains_admitted_revision(lab):
    _start(lab)
    stage, = _experiment(lab, "before").response["stages"]
    assert not lab.service.submit(c.SubmitAmend(
        "study", c.AmendPayload("increase budget", replace(PROTOCOL, usd_cap=1)),
    ), lab.owner).error
    _settle(lab, stage, .8)
    events = [row for row in lab.authority.journal
              if row.event_type in {"execution_intent", "stage_observed", "attempt.settled"}]
    assert events and {row.protocol_rev for row in events} == {1}
