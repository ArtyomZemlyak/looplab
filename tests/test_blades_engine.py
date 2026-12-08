"""Port 8, dispatcher, and Director behavior against the frozen kernel."""

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sqlite3
from threading import Event
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import yaml

from looplab.blades import (
    BladeDispatcher, DispatchReport, ReplayCase, RSILifecycle, RSIState, SQLiteBladeRegistry, discover_blades,
    format_pipeline, parse_manifest, pipeline_view, set_enforcement, telemetry_30d,
)
from looplab.blades.registry import ACCELERATOR_GATE, CRON, EVERY_NODES, EVERY_SECONDS, MANUAL, Cron, Runner
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

OWNER = d.OwnerGrant(d.AccessContext("operator", "test", role="owner"))
WORKER = d.OwnerGrant(replace(OWNER.access, role="worker"))
CODE = sha256(b"owner-registered adapter").hexdigest()
CORPUS = d.FixtureRef(d.ArtifactRef(sha256(b"fixture corpus").hexdigest()))
POLICY = d.PolicySnapshot(d.ProtocolRevision("study", 1, "measure", "admission"))
UTC = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
TESTS = {
    "positive": [{"input": {"bad": True}, "expected": "fail"}],
    "negative": [{"input": {"bad": False}, "expected": "pass"}],
}


def _document(name: str, **changes: object) -> dict[str, object]:
    return {
        "api_version": "looplab.blade/v1", "id": name, "version": "1.0.0", "kind": "validator",
        "on": {"events": ["study.started"]}, "blocks": [], "enforcement": "async",
        "origin": {"type": "incident", "ref": "issue:fixture"}, "selftest": TESTS,
        "implementation": {"adapter": "python-pure", "entry": "example:run", "digest": CODE},
        **changes,
    }


def _bundle(name: str, **changes: object) -> d.VerifiedBundle:
    manifest = parse_manifest(yaml.safe_dump(_document(name, **changes)))
    return d.VerifiedBundle(manifest, d.ArtifactRef(manifest.manifest_digest))


def _event(
    event_id: str, event_type: str = "study.started", *, payload: d.JSONMap | None = None,
    depth: int = 0, policy: d.PolicySnapshot = POLICY, namespace: str = "test",
) -> d.AuthorityEvent:
    return d.AuthorityEvent(
        event_id, namespace, event_type, "operator", payload or {}, policy.revision.study_id,
        policy.revision.protocol_rev, created_at_utc=UTC, hop_depth=depth,
    )


def _validator(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    return d.AcceptanceReceipt(not envelope.context.get("bad", False), "validator-evidence")


def _add(
    registry: SQLiteBladeRegistry, name: str, runner: Runner = _validator, *, policy: d.PolicySnapshot = POLICY,
    actor: d.OwnerGrant = OWNER, enforcement: str = "async", **changes: object,
) -> d.BladeSelection:
    revision = registry.install(_bundle(name, enforcement=enforcement, **changes), actor)
    registry.bind_runner(revision, runner, actor)
    if changes.get("authority_tier") == "authority":
        assert registry.selftest(revision, CORPUS).passed
    registry.activate(revision.selection, policy, actor)
    return revision.selection


@pytest.fixture
def registry() -> Iterator[SQLiteBladeRegistry]:
    with SQLiteBladeRegistry() as result:
        yield result


def test_dynamic_install_is_persistent_pinned_and_owner_scoped(tmp_path: Path) -> None:
    path = tmp_path / "blades.sqlite"
    bundle = _bundle("forecast.health", kind="forecast-rule")
    with SQLiteBladeRegistry(path) as registry:
        with pytest.raises(ProtocolError) as error:
            registry.install(bundle, WORKER)
        assert error.value.code == ErrorCode.FORBIDDEN_CAPABILITY
        with pytest.raises(ProtocolError, match="kind is unavailable"):
            registry.install(bundle, OWNER)
        registry.register_kind("forecast-rule", "schemas/forecast.json", OWNER)
        installed = registry.install(bundle, OWNER)
        assert registry.install(bundle, OWNER) == installed
        registry.activate(installed.selection, POLICY, OWNER)
        new = registry.install(_bundle("forecast.health", kind="forecast-rule", version="2.0.0"), OWNER)
        with pytest.raises(ProtocolError, match="new protocol"):
            registry.activate(new.selection, POLICY, OWNER)
        later = replace(POLICY, revision=replace(POLICY.revision, protocol_rev=2))
        registry.activate(new.selection, later, OWNER)
        with pytest.raises(ProtocolError, match="older protocol"):
            registry.activate(installed.selection, POLICY, OWNER)
        with pytest.raises(ProtocolError) as conflict:
            registry.install(_bundle("forecast.health", kind="forecast-rule", budget_usd=1), OWNER)
        assert conflict.value.code == ErrorCode.PROTOCOL_REV_CONFLICT

    with SQLiteBladeRegistry(path) as reopened:
        assert reopened.resolve(installed.selection) == bundle.manifest
        trigger = d.Trigger("study.started", "test", "study")
        assert reopened.match(trigger, POLICY)[0].version == "1.0.0"
        assert reopened.match(trigger, later)[0].version == "2.0.0"
        assert not reopened.match(replace(trigger, namespace_id="another"), POLICY)
        with pytest.raises(ProtocolError, match="another namespace"):
            reopened.match(replace(trigger, namespace_id="another"),
                           replace(POLICY, selections=(installed.selection,)))


def test_registry_closes_connection_when_schema_initialization_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenConnection(sqlite3.Connection):
        def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
            raise sqlite3.OperationalError("schema setup failed")

    connection = sqlite3.connect(":memory:", factory=BrokenConnection)
    try:
        monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: connection)
        with pytest.raises(sqlite3.OperationalError, match="schema setup failed"):
            SQLiteBladeRegistry()
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")
    finally:
        connection.close()


def test_discovery_reads_metadata_without_loading_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib.metadata import EntryPoint

    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(_document("local.blade")).replace("'on':", "on:"), encoding="utf-8")
    (tmp_path / "example.py").write_text("raise RuntimeError('imported a discovery target')", encoding="utf-8")

    def get_entries(*, group: str) -> tuple[EntryPoint, ...]:
        assert group == "looplab.blades"
        return (EntryPoint("wheel", "module_that_does_not_exist:run", group),)

    monkeypatch.setattr("looplab.blades.registry.metadata.entry_points", get_entries)
    rows = discover_blades((tmp_path,))
    assert [(row.name, row.entry) for row in rows] == [
        ("local.blade@1.0.0", "example:run"), ("wheel", "module_that_does_not_exist:run"),
    ]
    assert rows[0].manifest.blade_id == "local.blade"


@pytest.mark.parametrize("changes", [
    {"on": {"every_s": 14}}, {"on": {"every_nodes": True}}, {"on": {"cron": "63 * * * *"}},
    {"on": {"cron": "*/0 * * * *"}}, {"on": {"cron": "0 0 * FOO SUN"}},
    {"on": {"cron": "0 0 * NOV FRI-MON"}}, {"on": {"cron": "0 0 * *"}},
    {"on": {"manual": "yes"}}, {"on": {"events": [MANUAL]}}, {"enforcement": "unrecognized"},
    {"enforcement": "blocking"}, {"fallback": {"action": []}}, {"timeout_s": float("inf")},
    {"selftest": {"positive": []}}, {"depends_on": [{"blade": "verify", "require": "any"}]},
    {"enforcement": """blocking_if("__import__('os')")""", "blocks": [ACCELERATOR_GATE]},
    {"enforcement": """blocking_if("domain[0] == 's'")""", "blocks": [ACCELERATOR_GATE]},
])
def test_bad_manifest_refused_before_execution(changes: dict[str, object]) -> None:
    with pytest.raises(ProtocolError) as error:
        _bundle("broken", **changes)
    assert error.value.code == ErrorCode.INVALID_REQUEST


def test_yaml_is_safe_and_duplicate_keys_are_refused() -> None:
    with pytest.raises(ProtocolError, match="Invalid blade YAML"):
        parse_manifest("!!python/object/apply:builtins.str [forbidden]")
    with pytest.raises(ProtocolError, match="Duplicate"):
        parse_manifest("id: sample\nid: duplicate")
    with pytest.raises(ProtocolError, match="anchors or aliases"):
        parse_manifest("recursive: &a [*a]")
    with pytest.raises(ProtocolError, match="Invalid blade YAML"):
        parse_manifest("\ud800")


def test_install_rejects_dependency_event_and_cross_graph_cycles(registry: SQLiteBladeRegistry) -> None:
    registry.install(_bundle("dependency.a", depends_on=["dependency.b"]), OWNER)
    with pytest.raises(ProtocolError, match="dependency cycle"):
        registry.install(_bundle("dependency.b", depends_on=["dependency.a"]), OWNER)
    with pytest.raises(ProtocolError, match="event cycle"):
        registry.install(_bundle("emits.self", emits=["study.started"]), OWNER)
    registry.install(_bundle("emits.a", on={"events": ["first"]}, emits=["second"]), OWNER)
    with pytest.raises(ProtocolError, match="event cycle"):
        registry.install(_bundle("emits.b", on={"events": ["second"]}, emits=["first"]), OWNER)
    with pytest.raises(ProtocolError, match="event cycle"):
        registry.install(_bundle("emits.c", on={"events": ["second"]}, depends_on=["emits.a"], emits=["first"]), OWNER)
    registry.install(_bundle("cross.a", on={"events": ["cross.in"]}, emits=["cross.out"],
                             depends_on=["cross.b"]), OWNER)
    with pytest.raises(ProtocolError, match="event cycle"):
        registry.install(_bundle("cross.b", on={"events": ["cross.out"]}), OWNER)
    registry.install(_bundle("emits.b", on={"events": ["second"]}, emits=["third"]), OWNER)


def test_kernel_classic_admits_without_gate_and_heavy_requires_ack(
    lab: SimpleNamespace, registry: SQLiteBladeRegistry,
) -> None:
    lab.service.blades = registry
    contract = d.EvalContract("eval", "scorer-closure", "release", "score")
    protocol = c.ProtocolSpec(eval_contracts=(contract,))
    for preset in ("classic-ml-fast", "heavy-gpu-ddp"):
        start = lab.service.start(c.StartCommand(create_spec=c.CreateStudySpec(preset, "task"),
                                                domain="recsys", protocol=protocol, preset=preset), lab.owner)
        assert start.error is None
        snapshot = lab.service.status(c.StatusCommand(preset, "full"), lab.owner)
        policy = d.PolicySnapshot(snapshot.revisions[0])
        if preset == "classic-ml-fast":
            gate = _add(registry, "gpu.guard", policy=policy, actor=d.OwnerGrant(lab.owner),
                        authority_tier="authority", blocks=[ACCELERATOR_GATE], enforcement="blocking",
                        on={"events": ["attempt.snapshot_frozen"]})
        else:
            registry.activate(gate, policy, d.OwnerGrant(lab.owner))
        resources = d.ResourceSpec(accelerator_count=1 if preset == "heavy-gpu-ddp" else 0)
        stage = d.StageSpec("train", "fit", argv=("train",), resources=resources)
        experiment = c.ExperimentPayload("exp-" + preset, "attempt-" + preset, "arm", "eval",
                                         "source", "config", (stage,))
        result = lab.service.submit(c.SubmitExperiment(preset, experiment), lab.owner)
        if preset == "classic-ml-fast":
            assert result.error is None
            assert not lab.service.status(c.StatusCommand(preset, "full"), lab.owner).obligations
            continue
        assert result.error.code == ErrorCode.ADMISSION_REFUSED
        assert not any(row.study_id == preset and row.kind == "place_stage" for row in lab.authority.outbox.values())
        claimed = lab.service.next(c.NextCommand(preset, ("blade_verdict",), claim=True), lab.worker)
        claim = claimed.response["claim"]
        gate_obligation = lab.service.status(c.StatusCommand(preset, "full"), lab.owner).obligations[0]
        accepted = lab.service.ack(c.AckCommand(gate_obligation.obligation_id, claim.claim_rev, "ok",
                                               gate_obligation.envelope, {"verified": True}), lab.worker)
        assert accepted.error is None
        assert lab.service.submit(c.SubmitExperiment(preset, experiment), lab.owner).error is None
        assert any(row.study_id == preset and row.kind == "place_stage" for row in lab.authority.outbox.values())


def test_pre_run_classic_waits_zero_and_heavy_waits_for_current_verdict(registry: SQLiteBladeRegistry) -> None:
    release = Event()

    def validator(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        if envelope.protocol_rev != 0:
            release.wait(2)
        return _validator(envelope)

    _add(registry, "gate", validator, authority_tier="authority", blocks=[ACCELERATOR_GATE],
         enforcement='blocking_if("accelerator_count >= 1 and estimated_device_hours >= 2")')

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        context = {"preset": "classic-ml-fast", "accelerator_count": 1, "estimated_device_hours": 3}
        try:
            classic = await dispatcher.dispatch(_event("classic"), POLICY, context=context, transition=ACCELERATOR_GATE)
            assert classic.allowed and classic.blocking_ms == 0.0 and not classic.blocking
            assert len(classic.background) == 1 and not classic.background[0].done()
            heavy_context = {**context, "preset": "heavy-gpu-ddp", "bad": True}
            heavy = asyncio.create_task(dispatcher.dispatch(_event("heavy"), POLICY, context=heavy_context,
                                                           transition=ACCELERATOR_GATE))
            await asyncio.sleep(0)
            assert not heavy.done()
            release.set()
            blocked = await heavy
            assert blocked.blocking_ms > 0 and not blocked.allowed
            assert blocked.blocking[0].state == d.ObligationState.FAILED
            assert (await asyncio.gather(*classic.background))[0].state == d.ObligationState.SATISFIED
            below_threshold = await dispatcher.dispatch(
                _event("small"), POLICY, context={**heavy_context, "estimated_device_hours": 1},
                transition=ACCELERATOR_GATE,
            )
            assert below_threshold.allowed and below_threshold.blocking_ms == 0.0
            await dispatcher.drain()
        finally:
            release.set()

    asyncio.run(drive())


def test_event_lineage_and_hop_limit_stop_a_long_acyclic_chain(registry: SQLiteBladeRegistry) -> None:
    def make_runner(next_event: str) -> Runner:
        def run(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
            return d.AcceptanceReceipt(True, "chain-proof", payload={"events": [{"type": next_event}]})
        return run

    for index in range(10):
        _add(registry, f"chain.{index}", make_runner(f"chain.event{index + 1}"),
             on={"events": [f"chain.event{index}"]}, emits=[f"chain.event{index + 1}"])

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        report = await dispatcher.dispatch(_event("root", "chain.event0"), POLICY)
        assert report.allowed and report.blocking_ms == 0
        deliveries = await dispatcher.drain()
        assert len(deliveries) == 9
        parent = "root"
        for depth, item in enumerate(deliveries, 1):
            assert item.event_id == parent and item.correlation_id == "root"
            if depth <= 8:
                child, = item.emitted
                assert (child.hop_depth, child.causation_id, child.correlation_id) == (depth, parent, "root")
                assert child.authority_class == "extension"
                parent = child.event_id
            else:
                assert not item.emitted
        rejected = await dispatcher.dispatch(_event("deep", "chain.event0", depth=9), POLICY)
        assert not rejected.allowed and rejected.dropped == "hop_depth"

    asyncio.run(drive())


def test_undeclared_emissions_cannot_escape_delivery(registry: SQLiteBladeRegistry) -> None:
    def unexpected(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        return d.AcceptanceReceipt(True, "evidence", payload={"events": [{"type": "never-declared"}]})

    _add(registry, "unexpected", unexpected)

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        report = await dispatcher.dispatch(_event("event"), POLICY)
        failed = await report.background[0]
        assert failed.state == d.ObligationState.NEEDS_BACKFILL
        assert not failed.emitted
        assert "undeclared" in failed.receipt.reason

    asyncio.run(drive())


def test_circuit_opens_after_three_infrastructure_timeouts_and_applies_fallback(
    registry: SQLiteBladeRegistry,
) -> None:
    calls = []

    def unstable(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        if envelope.protocol_rev:
            calls.append(envelope.context["event_id"])
            raise TimeoutError
        return _validator(envelope)

    selection = _add(
        registry, "stable-name", unstable, authority_tier="authority", blocks=[ACCELERATOR_GATE],
        enforcement="blocking", fallback={"action": "hold_transition", "reason": "verified check unavailable"},
    )

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        results = []
        for number in range(4):
            report = await dispatcher.dispatch(_event(f"event-{number}"), POLICY, transition=ACCELERATOR_GATE)
            assert not report.allowed
            delivery, = report.blocking
            assert delivery.fallback == "hold_transition"
            assert delivery.receipt.payload["fallback_reason"] == "verified check unavailable"
            results.append(delivery)
        assert [row.state for row in results] == [
            d.ObligationState.RETRY_WAIT, d.ObligationState.RETRY_WAIT,
            d.ObligationState.NEEDS_BACKFILL, d.ObligationState.NEEDS_BACKFILL,
        ]
        assert calls == ["event-0", "event-1", "event-2"]
        assert results[-1].receipt.reason == "Blade circuit is open"
        dispatcher.reset_circuit(selection)
        await dispatcher.dispatch(_event("reset"), POLICY, transition=ACCELERATOR_GATE)
        assert calls[-1] == "reset"

    asyncio.run(drive())


def test_background_coalescing_rate_limit_and_dependency_fences(registry: SQLiteBladeRegistry) -> None:
    release = Event()
    calls = []

    def prerequisite(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        calls.append(envelope.context["event_id"])
        release.wait(2)
        return d.AcceptanceReceipt(True, "prepared-evidence")

    _add(registry, "prerequisite", prerequisite, delivery={"coalesce_by": ["subject_id", "input_digest"],
         "rate_limit": {"burst": 1, "per_s": 1}})

    def needs_prior(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        assert envelope.context["dependency_evidence"] == {"prerequisite": "prepared-evidence"}
        return d.AcceptanceReceipt(True, "dependent-evidence")

    _add(registry, "dependent", needs_prior, depends_on=["prerequisite"])

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry, clock=lambda: 0.0)
        try:
            payload = {"subject_id": "input", "input_digest": "frozen"}
            first = await dispatcher.dispatch(_event("first", payload=payload), POLICY)
            duplicate = await dispatcher.dispatch(_event("duplicate", payload=payload), POLICY)
            assert first.background[0] is duplicate.background[0]
            release.set()
            assert all(row.receipt.accepted for row in await asyncio.gather(*first.background, *duplicate.background))
            assert calls == ["first"]
            other = await dispatcher.dispatch(_event("other", payload={**payload, "input_digest": "changed"}), POLICY)
            prerequisite_result, dependent = await asyncio.gather(*other.background)
            assert prerequisite_result.state == d.ObligationState.RETRY_WAIT
            assert dependent.state == d.ObligationState.NEEDS_BACKFILL
            assert not dependent.receipt.accepted
        finally:
            release.set()

    asyncio.run(drive())


def test_event_replay_uses_the_same_delivery_across_coalescing_contexts(registry: SQLiteBladeRegistry) -> None:
    _add(registry, "coalescing", delivery={"coalesce_by": ["partition"]})

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        event = _event("replay", payload={"input_digest": "frozen"})
        first = await dispatcher.dispatch(event, POLICY, context={"partition": "first"})
        replay = await dispatcher.dispatch(event, POLICY, context={"partition": "different"})
        assert replay.background[0] is first.background[0]
        delivery = await first.background[0]
        settled = await dispatcher.dispatch(event, POLICY, context={"partition": "different"})
        assert await settled.background[0] is delivery

    asyncio.run(drive())


def test_rate_limit_does_not_refill_when_clock_recovers_from_rollback(registry: SQLiteBladeRegistry) -> None:
    _add(registry, "limited", delivery={"rate_limit": {"burst": 1, "per_s": 1}})
    clock = 10.0
    dispatcher = BladeDispatcher(registry, clock=lambda: clock)

    async def drive() -> None:
        nonlocal clock
        for index, (value, expected) in enumerate((
            (10.0, d.ObligationState.SATISFIED),
            (8.0, d.ObligationState.RETRY_WAIT),
            (10.0, d.ObligationState.RETRY_WAIT),
            (11.0, d.ObligationState.SATISFIED),
        )):
            clock = value
            report = await dispatcher.dispatch(_event(f"reading-{index}"), POLICY)
            assert (await report.background[0]).state == expected

    asyncio.run(drive())


def test_circuit_reset_ignores_timeout_from_an_earlier_attempt(registry: SQLiteBladeRegistry) -> None:
    started, release = Event(), Event()

    def runner(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        event_id = envelope.context["event_id"]
        if event_id == "old":
            started.set()
            release.wait(5)
        if event_id != "success":
            raise TimeoutError
        return _validator(envelope)

    selection = _add(registry, "recovering", runner)

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        old = await dispatcher.dispatch(_event("old"), POLICY)
        try:
            assert await asyncio.to_thread(started.wait, 2)
            dispatcher.reset_circuit(selection)
        finally:
            release.set()
        assert (await old.background[0]).state == d.ObligationState.RETRY_WAIT
        for event_id in ("new-one", "new-two"):
            report = await dispatcher.dispatch(_event(event_id), POLICY)
            assert (await report.background[0]).state == d.ObligationState.RETRY_WAIT
        success = await dispatcher.dispatch(_event("success"), POLICY)
        assert (await success.background[0]).state == d.ObligationState.SATISFIED

    asyncio.run(drive())


def test_publish_on_start_cadence_timer_manual_and_completion(registry: SQLiteBladeRegistry) -> None:
    seen = []

    def publication(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        seen.append((envelope.context["event_type"], envelope.context.get("windows_elapsed")))
        return d.AcceptanceReceipt(True, "draft")

    selection = _add(registry, "publication", publication, kind="publisher", on={
        "events": ["study.started", "study.completed"], "every_nodes": 5,
        "every_s": 15, "cron": "1 12 * * 2", "manual": True,
    })

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry, utcnow=lambda: UTC)
        early = await dispatcher.dispatch(_event("start"), POLICY)
        assert early.allowed and early.blocking_ms == 0.0
        await dispatcher.drain()
        assert seen == [("study.started", None)]
        assert not await dispatcher.tick(POLICY, namespace_id="test", now=UTC, study_started_at=UTC, settled_nodes=4)
        later = UTC + timedelta(minutes=1)
        reports = await dispatcher.tick(POLICY, namespace_id="test", now=later, study_started_at=UTC, settled_nodes=12)
        assert len(reports) == 3 and all(report.blocking_ms == 0 for report in reports)
        assert not await dispatcher.tick(POLICY, namespace_id="test", now=later, study_started_at=UTC, settled_nodes=12)
        await dispatcher.drain()
        assert set(seen[1:]) == {(CRON, None), (EVERY_SECONDS, 4), (EVERY_NODES, 2)}
        await dispatcher.manual(selection, POLICY, namespace_id="test", action_id="draft-now")
        failed = await dispatcher.dispatch(_event("abort", "run_finished", payload={"outcome": "ABORTED"}), POLICY)
        assert not failed.background
        await dispatcher.dispatch(_event("finish", "run_finished", payload={"outcome": "COMPLETED"}), POLICY)
        await dispatcher.drain()
        assert set(seen[-2:]) == {(MANUAL, None), ("study.completed", None)}

    asyncio.run(drive())


def test_director_shelves_and_toggle_share_the_registry(registry: SQLiteBladeRegistry) -> None:
    gate = _add(registry, "gate", authority_tier="authority", blocks=[ACCELERATOR_GATE], enforcement="blocking")
    _add(registry, "advisor", enforcement="advisory")
    _add(registry, "reporter", kind="publisher")
    lifecycle = RSILifecycle(registry, utcnow=lambda: UTC)
    lifecycle.record_outcome(gate, OWNER, evidence_ref="gate-result", expected_pass=False, accepted=False)

    view = pipeline_view(registry, POLICY, namespace_id="test", now=UTC)
    shelves = {row["name"]: row["blades"] for row in view["shelves"]}
    assert [rows[0]["id@version"] for rows in shelves.values()] == [
        "gate@1.0.0", "advisor@1.0.0", "reporter@1.0.0",
    ]
    assert shelves["Blocking Gates"][0]["telemetry_30d"]["caught"] == 1
    assert shelves["Blocking Gates"][0]["set_enforcement"]["command"] == "ll pipeline set gate"
    assert json.loads(json.dumps(view)) == view
    cli = StringIO()
    print(format_pipeline(view), file=cli)
    for label in (*shelves.keys(), "FALSE ALARMS", "P95 MS", "issue:fixture", ACCELERATOR_GATE):
        assert label in cli.getvalue()
    with pytest.raises(ProtocolError) as error:
        set_enforcement(registry, POLICY, "gate", "off", WORKER)
    assert error.value.code == ErrorCode.FORBIDDEN_CAPABILITY
    assert set_enforcement(registry, POLICY, "gate", "off", OWNER).enforcement == "off"
    assert "gate" not in {row.blade_id for row in registry.match(d.Trigger("study.started", "test", "study"), POLICY)}
    assert set_enforcement(registry, POLICY, "gate", "advisory", OWNER).enforcement == "advisory"
    view = pipeline_view(registry, POLICY, namespace_id="test", now=UTC)
    assert [row["id"] for row in view["shelves"][1]["blades"]] == ["advisor", "gate"]


def _replay(label: str) -> tuple[ReplayCase, ...]:
    return tuple(ReplayCase(
        _event(f"{label}-{index}", payload={"bad": bad, "fixture": label}), not bad,
    ) for index, bad in enumerate((True, False)))


@pytest.mark.parametrize("false_alarms", [False, True])
def test_rsi_lifecycle_shadow_heldback_canary_and_retirement(
    registry: SQLiteBladeRegistry, false_alarms: bool,
) -> None:
    now = [UTC]
    lifecycle = RSILifecycle(registry, utcnow=lambda: now[0], clock=lambda: 0.0)
    revision = registry.install(_bundle(
        "rsi", origin={"type": "rsi_proposal", "ref": "problem:temporal"}, authority_tier="authority",
        blocks=[ACCELERATOR_GATE], enforcement="blocking",
    ), OWNER)
    selection = revision.selection
    registry.bind_runner(revision, _validator, OWNER)
    assert revision.lifecycle == RSIState.PROPOSED
    with pytest.raises(ProtocolError, match="lifecycle"):
        registry.activate(selection, POLICY, OWNER)
    assert lifecycle.selftest(selection, CORPUS, OWNER).passed
    assert registry.revision(selection).lifecycle == RSIState.SELFTESTED
    historical = _replay("history")
    assert lifecycle.shadow(selection, historical, OWNER).passed
    assert registry.revision(selection).lifecycle == RSIState.SHADOW
    registry.activate(selection, POLICY, OWNER, enforcement="async")
    with pytest.raises(ProtocolError, match="held back"):
        lifecycle.advise(selection, historical, OWNER)
    assert lifecycle.advise(selection, _replay("holdout"), OWNER).passed
    registry.activate(selection, POLICY, OWNER, enforcement="advisory")
    with pytest.raises(ProtocolError, match="authorization"):
        set_enforcement(registry, POLICY, "rsi", "blocking", OWNER)
    with pytest.raises(ProtocolError) as error:
        lifecycle.promote_blocking(selection, _replay("canary"), WORKER)
    assert error.value.code == ErrorCode.FORBIDDEN_CAPABILITY
    assert lifecycle.promote_blocking(selection, _replay("canary"), OWNER).passed
    assert registry.revision(selection).lifecycle == RSIState.BLOCKING
    set_enforcement(registry, POLICY, "rsi", "blocking", OWNER)
    assert telemetry_30d(registry, selection, UTC).caught == 3

    now[0] += timedelta(days=31)
    for index in range(5):
        lifecycle.record_outcome(selection, OWNER, evidence_ref=f"adjudicated-{index}",
                                 expected_pass=True, accepted=not false_alarms)
    proposal, = lifecycle.retirement_proposals(OWNER)
    expected_alarms = 5 if false_alarms else 0
    assert proposal.selection == selection and proposal.telemetry.false_alarms == expected_alarms
    assert proposal.telemetry.caught == 0
    assert ("False alarm" if false_alarms else "No confirmed catches") in proposal.reason
    lifecycle.record_outcome(selection, OWNER, evidence_ref="adjudicated-0",
                             expected_pass=True, accepted=not false_alarms)
    stats = telemetry_30d(registry, selection, now[0])
    assert stats.false_alarms == expected_alarms and stats.labeled == 5
    assert registry.revision(selection).lifecycle == RSIState.BLOCKING
    assert lifecycle.retire(selection, OWNER).lifecycle == RSIState.RETIRED
    assert not registry.match(d.Trigger("study.started", "test", "study"), POLICY)
    assert telemetry_30d(registry, selection, now[0]) == stats


def test_selftest_actual_positive_and_negative_evidence_controls_authority() -> None:
    cases = {"bad.json": {"bad": True}, "safe.json": {"bad": False}}
    with SQLiteBladeRegistry(fixture_loader=lambda ref: cases if ref == CORPUS else {}) as registry:
        bundle = _bundle("bad-validator", authority_tier="authority", enforcement="blocking", blocks=[ACCELERATOR_GATE],
                         selftest={"positive": [{"fixture": "bad.json", "expected": "fail"}],
                                   "negative": [{"fixture": "safe.json", "expected": "pass"}]})
        revision = registry.install(bundle, OWNER)
        registry.bind_runner(revision, lambda envelope: d.AcceptanceReceipt(True, "claims-everything-passes"), OWNER)
        report = registry.selftest(revision, CORPUS)
        assert (report.passed, report.positive_count, report.negative_count) == (False, 1, 1)
        with pytest.raises(ProtocolError, match="passing selftests"):
            registry.activate(revision.selection, POLICY, OWNER)


def test_real_deadline_holds_worker_slot_and_applies_recorded_fallback(registry: SQLiteBladeRegistry) -> None:
    release = Event()
    started = Event()

    def hung(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        if envelope.protocol_rev:
            started.set()
            release.wait(5)
        return _validator(envelope)

    _add(registry, "hung", hung, timeout_s=.08, authority_tier="authority", blocks=[ACCELERATOR_GATE],
         enforcement="blocking", fallback="degrade_advisory", delivery={"concurrency": 1})

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)
        try:
            verdict = await dispatcher.dispatch(_event("hung"), POLICY, transition=ACCELERATOR_GATE)
            assert started.is_set() and verdict.allowed
            timed_out, = verdict.blocking
            assert timed_out.state == d.ObligationState.RETRY_WAIT
            assert timed_out.receipt.reason == "Blade execution timed out"
            assert timed_out.fallback == "degrade_advisory"
            extra = await dispatcher.dispatch(_event("extra"), POLICY, transition=ACCELERATOR_GATE)
            assert extra.blocking[0].receipt.reason == "Blade worker capacity reached"
        finally:
            release.set()

    asyncio.run(drive())


def test_ll_pipeline_table_json_and_owner_toggle(lab: SimpleNamespace, registry: SQLiteBladeRegistry) -> None:
    import httpx

    from looplab.clients.cli import main
    from looplab.clients.http_server import HeaderAuth
    from looplab.clients.sdk import OWNER_HEADER, LoopLabClient, Reply
    from looplab.web.app import create_app

    lab.service.blades = registry
    study = lab.service.start(
        c.StartCommand(create_spec=c.CreateStudySpec("study", "task"), domain="domain"), lab.owner,
    )
    assert study.error is None
    policy = d.PolicySnapshot(lab.service.status(c.StatusCommand("study", "full"), lab.owner).revisions[0])
    _add(registry, "guard", policy=policy, actor=d.OwnerGrant(lab.owner),
         authority_tier="authority", blocks=[ACCELERATOR_GATE], enforcement="blocking")
    _add(registry, "advisor", policy=policy, actor=d.OwnerGrant(lab.owner), enforcement="advisory")
    _add(registry, "background", policy=policy, actor=d.OwnerGrant(lab.owner))
    app = create_app(lab.service, auth=HeaderAuth(owners={"test-owner-token": lab.owner}))

    class LocalHTTP:
        def request(self, method: str, path: str, arguments: d.JSONMap | None = None) -> Reply:
            async def invoke() -> Reply:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                             headers={OWNER_HEADER: "test-owner-token"}) as http:
                    reply = await http.request(method, path, json=arguments)
                return Reply(reply.status_code, reply.json())

            return asyncio.run(invoke())

    client = LoopLabClient()
    client.http = LocalHTTP()

    def cli(*args: str) -> str:
        output = StringIO()
        assert main(["pipeline", *args], client=client, stdout=output) == 0
        return output.getvalue()

    assert "guard@1.0.0" in cli()
    payload = json.loads(cli("--json"))
    assert [row["name"] for row in payload["shelves"]] == [
        "Blocking Gates", "Advisory", "Parallel Background & Cron",
    ]
    assert json.loads(cli("set", "guard", "off"))["enforcement"] == "off"
    assert not json.loads(cli("--json"))["shelves"][0]["blades"]


def test_gate_has_capacity_before_unrelated_background_work(registry: SQLiteBladeRegistry) -> None:
    _add(registry, "a-background")
    _add(registry, "z-gate", authority_tier="authority", blocks=[ACCELERATOR_GATE], enforcement="blocking")

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry, max_pending=1)
        report = await dispatcher.dispatch(_event("gate"), POLICY, transition=ACCELERATOR_GATE)
        assert report.allowed and report.blocking[0].receipt.accepted
        background = await report.background[0]
        assert background.state == d.ObligationState.NEEDS_BACKFILL
        assert background.receipt.reason == "Dispatcher capacity reached"

    asyncio.run(drive())


def test_timer_window_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "timers.sqlite"

    async def tick(registry: SQLiteBladeRegistry) -> tuple[DispatchReport, ...]:
        dispatcher = BladeDispatcher(registry)
        reports = await dispatcher.tick(
            POLICY, namespace_id="test", now=UTC, study_started_at=UTC, settled_nodes=5,
        )
        await dispatcher.drain()
        return reports

    with SQLiteBladeRegistry(path) as first:
        _add(first, "reports", on={"every_nodes": 5})
        assert len(asyncio.run(tick(first))) == 1
    with SQLiteBladeRegistry(path) as reopened:
        assert not asyncio.run(tick(reopened))


def test_timer_window_retries_after_an_unacknowledged_delivery(tmp_path: Path) -> None:
    path = tmp_path / "timers.sqlite"
    calls = []

    def runner(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        if envelope.protocol_rev == 0:
            return _validator(envelope)
        calls.append(envelope.obligation_id)
        if len(calls) == 1:
            return d.AcceptanceReceipt(False, retryable=True, reason="Temporary queue outage")
        return d.AcceptanceReceipt(True, "durable")

    async def tick(registry):
        dispatcher = BladeDispatcher(registry)
        reports = await dispatcher.tick(
            POLICY, namespace_id="test", now=UTC, study_started_at=UTC, settled_nodes=5,
        )
        return await reports[0].background[0]

    with SQLiteBladeRegistry(path) as first:
        selection = _add(first, "reports", runner, on={"every_nodes": 5})
        assert asyncio.run(tick(first)).state == d.ObligationState.RETRY_WAIT
    with SQLiteBladeRegistry(path) as reopened:
        manifest = reopened.resolve(selection)
        reopened.bind_runner(d.BladeRevision(selection, manifest.manifest_digest, manifest.code_digest), runner, OWNER)
        assert asyncio.run(tick(reopened)).state == d.ObligationState.SATISFIED
        assert reopened.timer_watermark("test", POLICY, selection, EVERY_NODES) == 1
    assert len(calls) == 2 and calls[0] == calls[1]


def test_timer_windows_follow_utc_across_dst_fold_and_clock_rollback(registry: SQLiteBladeRegistry) -> None:
    eastern = ZoneInfo("America/New_York")
    started = datetime(2026, 11, 1, 1, 59, 50, tzinfo=eastern)
    due = datetime(2026, 11, 1, 1, 0, 5, tzinfo=eastern, fold=1)
    expression = "0 6 * NOV SUN"
    cron = Cron.parse(expression)
    assert cron.matches(due)
    assert not cron.matches(due.replace(fold=0))
    _add(registry, "dst", on={"cron": expression, "every_s": 15})

    async def drive() -> None:
        dispatcher = BladeDispatcher(registry)

        async def tick(now: datetime) -> int:
            reports = await dispatcher.tick(POLICY, namespace_id="test", now=now, study_started_at=started)
            await dispatcher.drain()
            return len(reports)

        assert not await tick(due.replace(fold=0))
        assert await tick(due.replace(second=4)) == 1
        assert await tick(due) == 1
        assert not await tick(due.replace(second=4))
        assert not await tick(due.astimezone(timezone.utc))
        assert await tick(due.replace(second=20)) == 1

    asyncio.run(drive())
