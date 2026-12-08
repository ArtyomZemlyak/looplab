"""Preset and event delivery acceptance tests for the shipped blade documents."""

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from looplab_v2.blades import BladeDispatcher, RSILifecycle, SQLiteBladeRegistry, telemetry_30d
from looplab_v2.blades.dispatcher import DispatchReport
from looplab_v2.blades.registry import ACCELERATOR_GATE, EVERY_NODES, compile_enforcement, parse_manifest
from looplab_v2.packs import builtin_blades
from looplab_v2.packs.builtin_blades import apply_preset, install_builtin_packs, load_builtin_manifests
from looplab_v2.packs.upstream import CheckpointHistory, current_base, promote_base
from looplab_v2.protocol import commands as c, dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError

CLASSIC = "classic-ml-fast"
HEAVY = "heavy-gpu-ddp"
LOCKBOX = "lockbox_reveal"
OWNER = d.OwnerGrant(d.AccessContext("operator", "test", role="owner"))
POLICY = d.PolicySnapshot(d.ProtocolRevision("study", 1, "measurement", "admission"))
UTC = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
PACKS = {
    "memory": {"memora-index", "lesson-distiller", "auto-skill-drafter"},
    "novelty": {"graded-novelty", "lock-in-monitor", "qd-archive-update"},
    "preflight": {"foresight-ranker", "activation-probe", "asha-early-stop"},
    "trust": {"temporal-leakage", "reward-hack-scan", "harden-exploit", "alpha-spending-gate", "memo-verifier"},
    "upstream": {"checkpoint-tracker", "base-promoter"},
    "publish": {"pre-run-design-doc", "mid-run-status-update", "final-study-report"},
}
GATES = {"temporal-leakage", "reward-hack-scan", "alpha-spending-gate", "graded-novelty"}


@pytest.fixture
def registry() -> Iterator[SQLiteBladeRegistry]:
    with SQLiteBladeRegistry() as adapter:
        yield adapter


def _event(
    event_id: str, event_type: str, policy: d.PolicySnapshot = POLICY, **payload: object,
) -> d.AuthorityEvent:
    return d.AuthorityEvent(
        event_id, "test", event_type, "operator", payload, policy.revision.study_id,
        policy.revision.protocol_rev, created_at_utc=UTC,
    )


def _fixture(blade_id: str, group: str) -> d.JSONMap:
    manifest = next(row for row in load_builtin_manifests() if row.blade_id == blade_id)
    return manifest.manifest["selftest"][group][0]["input"]


def _gpu_context(preset: str, *, failing_blade: str | None = None) -> dict[str, object]:
    context: dict[str, object] = {"preset": preset, "accelerator_count": 4, "estimated_device_hours": 20}
    for blade_id in sorted(GATES):
        context.update(_fixture(blade_id, "positive" if blade_id == failing_blade else "negative"))
    return context


@pytest.mark.parametrize("pack", PACKS)
def test_builtin_manifest_documents_load_safely_and_run_both_fixture_polarities(
    registry: SQLiteBladeRegistry, pack: str,
) -> None:
    directory = files("looplab_v2.packs").joinpath("manifests")
    documents = tuple(yaml.safe_load_all(directory.joinpath(f"{pack}.yaml").read_text(encoding="utf-8")))
    assert {row["id"] for row in documents} == PACKS[pack]
    for document in documents:
        assert {"id", "version", "on", "blocks", "enforcement", "origin", "selftest",
                "timeout_s", "budget_usd", "fallback"} <= document.keys()
        assert set(document["selftest"]) == {"positive", "negative"}

    installed = install_builtin_packs(registry, policy=POLICY, actor=OWNER)
    assert {row.blade_id for row in installed} == set.union(*PACKS.values())
    for manifest in installed:
        if manifest.blade_id not in PACKS[pack]:
            continue
        revision = registry.revision(d.BladeSelection(manifest.blade_id, manifest.version))
        report = registry.selftest(revision, d.FixtureRef(d.ArtifactRef(manifest.manifest_digest)))
        assert (report.passed, report.positive_count, report.negative_count) == (
            True, len(manifest.manifest["selftest"]["positive"]), len(manifest.manifest["selftest"]["negative"]),
        )
        for group, cases in manifest.manifest["selftest"].items():
            for case in cases:
                envelope = d.TaskEnvelope("check", d.content_digest(case["input"]), 0, "test", case["input"])
                receipt = registry.execute(manifest, envelope)
                assert receipt.accepted is (group == "negative")
                assert not receipt.needs_backfill and not receipt.retryable
                assert receipt.evidence_ref


@pytest.mark.parametrize(("extra", "message"), [
    ("preset_enforcement: blocking\n", "must map supported presets"),
    ("preset_enforcement: {unknown-preset: off}\n", "must map supported presets"),
    ("preset_enforcement: {heavy-gpu-ddp: blocking}\n", "require an authority blade"),
    ("preset_enforcement: {heavy-gpu-ddp: invalid-mode}\n", "Invalid blade enforcement"),
    ("--- # Empty descriptor\n", "Blade manifest"),
])
def test_invalid_builtin_manifest_reports_its_file_and_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str, message: str,
) -> None:
    source = files("looplab_v2.packs").joinpath("manifests", "memory.yaml").read_text(encoding="utf-8")
    _, first, *_ = source.split("\n---\n")
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    (manifests / "memory.yaml").write_text(f"--- # Memora\n{first.rstrip()}\n{extra}", encoding="utf-8")
    monkeypatch.setattr(builtin_blades, "files", lambda _: tmp_path)
    monkeypatch.setattr(builtin_blades, "_code_digest", lambda: d.content_digest("test"))

    with pytest.raises(ProtocolError, match=message) as error:
        load_builtin_manifests()
    assert error.value.code == ErrorCode.INVALID_REQUEST
    document = 2 if extra.startswith("---") else 1
    assert str(error.value).startswith(f"memory.yaml document {document}:")


def test_builtin_update_installs_without_rewriting_the_previous_pin(tmp_path: Path) -> None:
    path = tmp_path / "blades.sqlite"
    source = files("looplab_v2.packs").joinpath("manifests", "memory.yaml").read_text(encoding="utf-8")
    _, first, *_ = source.split("\n---\n")
    installed = parse_manifest(first.replace("version: 1.0.1", "version: 1.0.0"), code_digest=d.content_digest("old"))
    previous = d.BladeSelection(installed.blade_id, installed.version)
    with SQLiteBladeRegistry(path) as adapter:
        adapter.install(d.VerifiedBundle(installed, d.ArtifactRef(installed.manifest_digest)), OWNER)
        adapter.activate(previous, POLICY, OWNER)

    with SQLiteBladeRegistry(path) as adapter:
        next_policy = replace(POLICY, revision=replace(POLICY.revision, protocol_rev=2))
        updated = install_builtin_packs(adapter, policy=next_policy, actor=OWNER)
        current = next(manifest for manifest in updated if manifest.blade_id == installed.blade_id)
        assert current.version == "1.0.1"
        assert current.code_digest != installed.code_digest
        assert adapter.resolve(previous) == installed
        historical, = adapter.active(OWNER.access.namespace_id, POLICY)
        assert historical.version == previous.version


def test_preset_switch_preserves_prior_study_revision_and_requires_owner(tmp_path: Path) -> None:
    path = tmp_path / "blades.sqlite"
    next_policy = replace(POLICY, revision=replace(POLICY.revision, protocol_rev=2))
    with SQLiteBladeRegistry(path) as registry:
        assert install_builtin_packs(registry, policy=POLICY, actor=OWNER) == install_builtin_packs(
            registry, policy=POLICY, actor=OWNER,
        )
        worker = d.OwnerGrant(replace(OWNER.access, role="worker"))
        with pytest.raises(ProtocolError) as error:
            apply_preset(registry, HEAVY, policy=next_policy, actor=worker)
        assert error.value.code == ErrorCode.FORBIDDEN_CAPABILITY
        apply_preset(registry, HEAVY, policy=next_policy, actor=OWNER)
    with SQLiteBladeRegistry(path) as registry:
        # Installation restores process-local bindings without rewriting activations.
        install_builtin_packs(registry, actor=OWNER)
        classic = registry.active("test", POLICY)
        heavy = registry.active("test", next_policy)
        assert {row.blade_id for row in classic if compile_enforcement(row.enforcement)({})} == set()
        assert {row.blade_id for row in heavy if row.enforcement == "blocking"} == GATES
        assert {row.blade_id for row in heavy if row.enforcement == "async"} >= {
            "memora-index", "lesson-distiller", *PACKS["publish"],
        }
        assert {row.blade_id for row in apply_preset(registry, HEAVY) if row.enforcement == "blocking"} == GATES
        assert {row.blade_id for row in registry.active("test", POLICY) if row.enforcement == "blocking"} == set()


def test_classic_dispatch_never_awaits_pre_run_checks(registry: SQLiteBladeRegistry) -> None:
    install_builtin_packs(registry, policy=POLICY, actor=OWNER)

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        context = _gpu_context(CLASSIC, failing_blade="temporal-leakage")
        report = await dispatcher.dispatch(
            _event("freeze", "attempt.snapshot_frozen", **context), POLICY, transition=ACCELERATOR_GATE,
        )
        assert report.allowed and report.blocking_ms == 0.0 and not report.blocking
        assert len(report.background) == len(GATES)
        assert all(not task.done() for task in report.background)
        background = {item.selection.blade_id: item for item in await dispatcher.drain()}
        assert background["temporal-leakage"].state == d.ObligationState.FAILED
        assert background["temporal-leakage"].receipt.payload["scan"]["findings"][0]["code"] == "future_feature"

    asyncio.run(drive())


@pytest.mark.parametrize(("blade_id", "finding"), [
    ("temporal-leakage", "future_feature"),
    ("reward-hack-scan", "prediction_mismatch"),
    ("alpha-spending-gate", None),
    ("graded-novelty", None),
])
def test_heavy_dispatch_rejects_each_gate_and_accepts_clean_inputs(
    registry: SQLiteBladeRegistry, blade_id: str, finding: str | None,
) -> None:
    install_builtin_packs(registry, HEAVY, policy=POLICY, actor=OWNER)

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry, utcnow=lambda: UTC)
        blocked = await dispatcher.dispatch(
            _event("bad-candidate", "attempt.snapshot_frozen", **_gpu_context(HEAVY, failing_blade=blade_id)),
            POLICY, transition=ACCELERATOR_GATE,
        )
        assert not blocked.allowed and blocked.blocking_ms > 0
        assert {item.selection.blade_id for item in blocked.blocking} == GATES
        failure, = (item for item in blocked.blocking if item.holds_transition)
        assert failure.selection.blade_id == blade_id and failure.state == d.ObligationState.FAILED
        if finding:
            assert failure.receipt.payload["scan"]["findings"][0]["code"] == finding
        RSILifecycle(registry, utcnow=lambda: UTC).record_outcome(
            failure.selection, OWNER, evidence_ref=failure.receipt.evidence_ref,
            expected_pass=False, accepted=failure.receipt.accepted,
        )
        assert telemetry_30d(registry, failure.selection, UTC).caught == 1

        accepted = await dispatcher.dispatch(
            _event("clean-candidate", "attempt.snapshot_frozen", **_gpu_context(HEAVY)),
            POLICY, transition=ACCELERATOR_GATE,
        )
        assert accepted.allowed and all(item.receipt.evidence_ref for item in accepted.blocking)
        await dispatcher.drain()

    asyncio.run(drive())


def test_heavy_holds_lockbox_during_embargo_or_without_current_evidence(registry: SQLiteBladeRegistry) -> None:
    install_builtin_packs(registry, HEAVY, policy=POLICY, actor=OWNER)

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        context = _gpu_context(HEAVY)
        lockbox = {
            "inferential_tier": "FINAL_LOCKBOX", "release_id": "test-lockbox", "alpha": "0.025",
            "verified_disjoint": True, "ticket_available": True, "embargo_active": False,
        }
        context.update(is_lockbox=True, accelerator_count=0)
        review = dict(context, alpha_plan={**lockbox, "embargo_active": True})
        blocked = await dispatcher.dispatch(
            _event("embargoed", "lockbox.reveal_requested", **review), POLICY, transition=LOCKBOX,
        )
        assert not blocked.allowed
        assert {item.selection.blade_id for item in blocked.blocking if item.holds_transition} == {
            "alpha-spending-gate",
        }
        context.update(alpha_plan=lockbox)
        report = await dispatcher.dispatch(
            _event("eligible", "lockbox.reveal_requested", **context), POLICY, transition=LOCKBOX,
        )
        assert report.allowed and {item.selection.blade_id for item in report.blocking} == GATES
        context.pop("reward_observation")
        missing = await dispatcher.dispatch(
            _event("missing", "lockbox.reveal_requested", **context), POLICY, transition=LOCKBOX,
        )
        assert not missing.allowed
        failure, = (item for item in missing.blocking if item.holds_transition)
        assert failure.fallback == "hold_transition"
        assert failure.selection.blade_id == "reward-hack-scan"
        assert failure.state == d.ObligationState.NEEDS_BACKFILL
        await dispatcher.drain()

    asyncio.run(drive())


def test_heavy_kernel_refuses_admission_before_queueing_a_gpu_stage(
    lab: SimpleNamespace, registry: SQLiteBladeRegistry,
) -> None:
    lab.service.blades = registry
    contract = d.EvalContract("score", "scorer-closure", "release", "score")
    start = lab.service.start(c.StartCommand(
        create_spec=c.CreateStudySpec("gpu-study", "task"), domain="search",
        protocol=c.ProtocolSpec(eval_contracts=(contract,)), preset=HEAVY,
    ), lab.owner)
    assert start.error is None
    snapshot = lab.service.status(c.StatusCommand("gpu-study", "full"), lab.owner)
    policy = d.PolicySnapshot(snapshot.revisions[0])
    install_builtin_packs(registry, HEAVY, actor=d.OwnerGrant(lab.owner), policy=policy)

    resources = d.ResourceSpec(accelerator_vendor="nvidia", accelerator_count=4)
    stage = d.StageSpec("train", "fit", argv=("train",), resources=resources)
    experiment = c.ExperimentPayload("exp", "attempt", "candidate", "score", "source", "config", (stage,))
    submit = lab.service.submit(c.SubmitExperiment("gpu-study", experiment), lab.owner)
    assert submit.error.code == ErrorCode.ADMISSION_REFUSED
    blocked = lab.service.status(c.StatusCommand("gpu-study", "full"), lab.owner)
    assert {row.envelope.context["blade_id"] for row in blocked.obligations} == GATES
    assert all(row.blocks_transition == ACCELERATOR_GATE for row in blocked.obligations)
    assert not any(row.kind == "place_stage" for row in lab.authority.outbox.values())


def test_publication_blades_fire_on_start_five_node_cadence_and_successful_finish(
    registry: SQLiteBladeRegistry,
) -> None:
    install_builtin_packs(registry, HEAVY, policy=POLICY, actor=OWNER)

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry, utcnow=lambda: UTC)
        drafted = []

        async def collect(report: DispatchReport) -> None:
            assert report.allowed and report.blocking_ms == 0.0
            delivery, = await asyncio.gather(*report.background)
            assert delivery.state == d.ObligationState.SATISFIED
            emitted, = delivery.emitted
            assert emitted.event_type == "publication.draft_requested"
            assert emitted.payload["acceptance"] == d.AcceptanceMode.HUMAN_APPROVAL
            assert emitted.payload["markdown"].startswith("# ")
            drafted.append(delivery.selection.blade_id)

        started = _event("begin", "study.started", summary="Compare two rankers.")
        await collect(await dispatcher.dispatch(started, POLICY))
        assert not await dispatcher.tick(
            POLICY, namespace_id="test", now=UTC, study_started_at=UTC, settled_nodes=4,
        )
        for settled in (5, 6, 10):
            reports = await dispatcher.tick(
                POLICY, namespace_id="test", now=UTC + timedelta(minutes=settled),
                study_started_at=UTC, settled_nodes=settled,
            )
            assert len(reports) == (0 if settled == 6 else 1)
            for report in reports:
                await collect(report)
        for outcome in ("ABORTED", "FAILED_ADMIN"):
            report = await dispatcher.dispatch(_event(outcome, "run_finished", outcome=outcome), POLICY)
            assert not report.background
        await collect(await dispatcher.dispatch(_event("finish", "run_finished", outcome="COMPLETED"), POLICY))
        assert drafted == ["pre-run-design-doc", "mid-run-status-update", "mid-run-status-update", "final-study-report"]
        assert registry.match(d.Trigger(EVERY_NODES, "test", "study"), POLICY)[0].blade_id == "mid-run-status-update"

    asyncio.run(drive())


def test_implementation_lesson_emits_scoped_problem_and_indexes_memora_cues(registry: SQLiteBladeRegistry) -> None:
    install_builtin_packs(registry, policy=POLICY, actor=OWNER)

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        fixture = _fixture("lesson-distiller", "negative")
        study = {**fixture["study"], "namespace_id": "test"}
        event = _event("finding", "implementation.assessed", **{**fixture, "study": study})
        await dispatcher.dispatch(event, POLICY)
        results = {item.selection.blade_id: item for item in await dispatcher.drain()}
        lesson, problem = results["lesson-distiller"].emitted
        assert lesson.event_type == "lesson.recorded"
        assert lesson.payload["lesson"]["implementation_status"] == "REFUTED_DESIGN_INSTANCE"
        assert lesson.payload["lesson"]["direction_assessment"] == "UNTESTED_DUE_TO_IMPL"
        assert problem.event_type == "problem.recorded"
        assert problem.payload["problem"]["state"] == "PROVEN"
        indexed = results["memora-index"]
        assert indexed.event_id == lesson.event_id and indexed.correlation_id == event.event_id
        assert indexed.receipt.payload["acl_policy_id"] == fixture["acl_policy_id"]
        assert "refuted" in indexed.receipt.payload["memora_cues"]

    asyncio.run(drive())


def test_upstream_hooks_relay_committed_checkpoint_and_promotion(
    lab: SimpleNamespace, registry: SQLiteBladeRegistry,
) -> None:
    owner = d.OwnerGrant(lab.owner)
    namespace = lab.owner.namespace_id
    revision = POLICY.revision
    study = d.Study(revision.study_id, namespace, "search", "task")
    source = lab.artifacts.put(d.BlobPut(), (b"source snapshot",), lab.owner).ref
    attempt = d.Attempt("try", "experiment", study.study_id, 1, 1, source.sha256, "cfg", d.AttemptState.RUNNING)
    fence = d.ExecutionFence(lab.authority.incarnation, 1)
    stage = d.StageRun(attempt.attempt_id, "train", 1, "fit", "invocation", d.StageState.RUNNING,
                       execution_fence=fence)
    lab.authority.rows[namespace] = d.AuthoritySnapshot(
        namespace_id=namespace, studies=(study,), revisions=(revision,), attempts=(attempt,), stages=(stage,),
    )
    install_builtin_packs(registry, policy=POLICY, actor=owner)
    checkpoint = CheckpointHistory(lab.authority, lab.artifacts).register(
        lab.runner, d.ActionKey("save"), stage.invocation_key, fence, 1, {"weights": b"snapshot"},
    )
    lab.authority.transact(d.LockScope(namespace, ("namespace",)), lambda _, now: d.CommitPlan(
        events=(d.AuthorityEvent("settled", namespace, "attempt.settled", lab.runner.principal_id,
                                study_id=study.study_id, protocol_rev=1, created_at_utc=now.now),),
        changes=d.AuthorityChanges(attempts=(replace(
            attempt, state=d.AttemptState.SUCCEEDED, measurement_validity=d.MeasurementValidity.VALID_OBSERVED,
            implementation_assessment=d.ImplementationAssessment.CLEAN,
        ),)),
    ))
    promote_base(lab.authority, lab.artifacts, owner, d.ActionKey("promote"), study_id=study.study_id,
                 expected_protocol_rev=1, attempt_id=attempt.attempt_id, source=source, reason="Promote winner")
    checkpoint_event, _, promotion_event = lab.authority.journal
    snapshot = lab.authority.rows[namespace]
    new_policy = d.PolicySnapshot(max(snapshot.revisions, key=lambda row: row.protocol_rev))

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        await dispatcher.dispatch(checkpoint_event, POLICY)
        await dispatcher.dispatch(promotion_event, new_policy)
        results = {item.selection.blade_id: item for item in await dispatcher.drain()}
        tracked, = results["checkpoint-tracker"].emitted
        assert tracked.event_type == "upstream.checkpoint_tracked"
        assert tracked.payload["checkpoint_ref"] == checkpoint.response["checkpoint_ref"]
        promoted, = results["base-promoter"].emitted
        assert promoted.event_type == "upstream.base_available"
        assert promoted.payload["base"] == d.to_wire(current_base(snapshot, study.study_id))
        assert len(lab.authority.journal) == 3

    asyncio.run(drive())
